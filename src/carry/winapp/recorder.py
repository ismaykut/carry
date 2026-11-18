"""Carry Meet's recorder on Windows: the microphone (me.wav) and the call's audio (others.wav).

Run by the app as its own process, so a sound driver or COM failure never takes the window
down: `python -m carry.winapp.recorder --folder <workspace>/meet-audio/<name>`. It writes both
sides as 16 kHz mono 16-bit WAV (what carry.whisper_model reads), keeps the meet-busy flag
fresh while it records, and reports JSON lines on stdout. A line `stop` on stdin, or stdin
closing (the app quit), ends the recording; the WAV headers are rewritten on every write, so
even a killed recorder leaves files Whisper can read.

The call's audio is WASAPI loopback of the default output device. Windows sends loopback
nothing while nothing plays, so each side is placed on the wall clock: a gap is filled with
silence and the two files stay in step for the transcript's timestamps.
"""
import argparse
import json
from pathlib import Path
import sys
import threading
import time
import wave

RATE = 16000
CAPTURE_RATES = (48000, 44100, 16000)  # the first one the device takes, resampled to RATE
BLOCK_SECONDS = 0.1
GAP_SECONDS = 0.5     # a side behind the clock by more than this gets silence up to it
BUSY_SECONDS = 3      # meet.BUSY_SECONDS is 10: three touches fit in it
SPEAKERS = ('me', 'others')
HEARD = 1e-4          # a sample above this is sound, not a silent buffer


def lowpass(rate, cutoff=7000.0, taps=63):
    """A windowed-sinc low-pass filter below the new Nyquist (8 kHz), so the resampled speech
    does not fold high frequencies back into it."""
    import numpy as np
    n = np.arange(taps) - (taps - 1) / 2
    h = np.sinc(2 * cutoff / rate * n) * np.hamming(taps)
    return h / h.sum()


class Resampler:
    """Any capture rate to 16 kHz, block by block, with no seam between blocks."""

    def __init__(self, rate, target=RATE):
        import numpy as np
        self.np = np
        self.step = rate / target
        self.taps = lowpass(rate) if rate > target else None
        self.history = np.zeros(0 if self.taps is None else len(self.taps) - 1, dtype=np.float64)
        self.buffer = np.zeros(0, dtype=np.float64)
        self.position = 0.0  # of the next output sample, in samples of the buffer

    def push(self, block):
        np = self.np
        block = np.asarray(block, dtype=np.float64)
        if self.taps is not None:
            joined = np.concatenate([self.history, block])
            self.history = joined[len(joined) - len(self.history):] if len(self.history) else self.history
            block = np.convolve(joined, self.taps, mode='valid') if len(joined) >= len(self.taps) else np.zeros(0)
        if self.step == 1:
            return block
        self.buffer = np.concatenate([self.buffer, block])
        last = len(self.buffer) - 1
        if last < self.position:
            return np.zeros(0)
        count = int((last - self.position) // self.step) + 1
        points = self.position + self.step * np.arange(count)
        out = np.interp(points, np.arange(len(self.buffer)), self.buffer)
        self.position += self.step * count
        drop = int(self.position)
        self.buffer = self.buffer[drop:]
        self.position -= drop
        return out


class Track:
    """One side's WAV file, written as samples arrive and kept on the wall clock."""

    def __init__(self, path, origin):
        self.path = Path(path)
        self.origin = origin
        self.lock = threading.Lock()
        self.wav = wave.open(str(self.path), 'wb')
        self.wav.setnchannels(1)
        self.wav.setsampwidth(2)
        self.wav.setframerate(RATE)
        self.written = 0
        self.level = 0.0
        self.heard = False  # any sound at all: a loopback in silence writes only padding
        self.closed = False

    def write(self, samples, now=None):
        import numpy as np
        samples = np.clip(np.asarray(samples, dtype=np.float64), -1.0, 1.0)
        with self.lock:
            if self.closed:
                return
            due = ((now if now is not None else time.monotonic()) - self.origin) * RATE
            gap = int(due - len(samples) - self.written)
            if gap > GAP_SECONDS * RATE:
                self._frames(np.zeros(gap))
            if len(samples):
                self.level = max(self.level, float(np.sqrt(np.mean(samples ** 2))))
                self.heard = self.heard or bool(np.max(np.abs(samples)) > HEARD)
                self._frames(samples)

    def _frames(self, samples):
        import numpy as np
        self.wav.writeframes((np.asarray(samples) * 32767).astype('<i2').tobytes())
        self.written += len(samples)

    def take_level(self):
        with self.lock:
            level, self.level = self.level, 0.0
        return level

    def close(self):
        with self.lock:
            if not self.closed:
                self.closed = True
                self.wav.close()


def say(**event):
    # ASCII only: on Windows a pipe is written in the ANSI code page, and a device named
    # "Hoparlör" would not reach the app as UTF-8.
    sys.stdout.write(json.dumps(event) + '\n')
    sys.stdout.flush()


def _com():
    """Each capture thread joins COM's multithreaded apartment; soundcard needs it."""
    try:
        import ctypes
        ctypes.windll.ole32.CoInitializeEx(None, 0)
    except (AttributeError, OSError):
        pass


def open_recorder(device, rates=CAPTURE_RATES):
    """The device's recorder at the first rate it accepts, with that rate."""
    last = None
    for rate in rates:
        try:
            recorder = device.recorder(samplerate=rate, blocksize=int(rate * BLOCK_SECONDS))
            recorder.__enter__()
            return recorder, rate
        except Exception as exc:  # soundcard raises plain RuntimeError for a refused format
            last = exc
    raise RuntimeError(f'{type(last).__name__}: {last}' if last else 'no_capture_rate')


def capture(device, track, stop, failed):
    _com()
    try:
        recorder, rate = open_recorder(device)
    except Exception as exc:
        failed.append(f'{track.path.stem}: {exc}')
        return
    resample = Resampler(rate)
    try:
        while not stop.is_set():
            data = recorder.record(numframes=int(rate * BLOCK_SECONDS))
            if data.ndim == 2:
                data = data.mean(axis=1)  # every channel into one, the call's stereo too
            track.write(resample.push(data))
    except Exception as exc:
        failed.append(f'{track.path.stem}: {type(exc).__name__}: {exc}')
    finally:
        try:
            recorder.__exit__(None, None, None)
        except Exception:
            pass


def devices():
    """(microphone, loopback of the default output) from soundcard; the loopback may be None."""
    import soundcard
    mic = soundcard.default_microphone()
    try:
        speaker = soundcard.default_speaker()
        loop = soundcard.get_microphone(id=str(speaker.name), include_loopback=True)
    except Exception:
        loop = None
    return mic, loop


def record(folder, busy=None, stdin=None, max_seconds=None, listen=True):
    """Record until `stop` arrives on stdin, stdin closes or `max_seconds` pass. With
    `listen` false only `max_seconds` ends it (the check)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    stdin = stdin or sys.stdin
    try:
        mic, loop = devices()
    except Exception as exc:
        say(event='error', error=f'no_microphone: {type(exc).__name__}: {exc}')
        return 1
    origin = time.monotonic()
    stop = threading.Event()
    failed = []
    tracks = dict(me=Track(folder / 'me.wav', origin))
    if loop is not None:
        tracks['others'] = Track(folder / 'others.wav', origin)
    threads = [threading.Thread(target=capture, args=(mic, tracks['me'], stop, failed), daemon=True)]
    if loop is not None:
        threads.append(threading.Thread(target=capture, args=(loop, tracks['others'], stop, failed), daemon=True))
    for t in threads:
        t.start()
    say(event='started', microphone=str(mic.name), system=str(loop.name) if loop is not None else None)

    def wait_for_stop():
        for line in stdin:
            if line.strip() == 'stop':
                break
        stop.set()
    if listen:
        threading.Thread(target=wait_for_stop, daemon=True).start()

    reported = set()
    touched = 0.0
    while not stop.wait(1.0):
        now = time.monotonic()
        if busy and now - touched >= BUSY_SECONDS:
            try:
                Path(busy).touch()
            except OSError:
                pass
            touched = now
        for problem in failed:
            if problem not in reported:
                reported.add(problem)
                say(event='warning', message=problem)
        if 'me' in {p.split(':')[0] for p in failed}:
            break  # no microphone, no meeting: stop rather than record the call alone
        say(event='level', seconds=round(now - origin, 1), **{k: round(t.take_level(), 4) for k, t in tracks.items()})
        if max_seconds and now - origin >= max_seconds:
            break
    stop.set()
    seconds = time.monotonic() - origin
    for t in threads:
        t.join(timeout=2)  # a loopback in silence may still wait for its next packet
    for t in tracks.values():
        t.close()
    if busy:
        try:
            Path(busy).unlink()
        except OSError:
            pass
    heard_others = 'others' in tracks and tracks['others'].heard
    if 'others' in tracks and not heard_others:
        (folder / 'others.wav').unlink(missing_ok=True)
    say(event='stopped', seconds=round(seconds, 1), mic_only=not heard_others,
        errors=sorted(set(failed)))
    return 0 if tracks['me'].written else 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog='carry.winapp.recorder')
    parser.add_argument('--folder', required=True, help='meet-audio/<name> in the workspace')
    parser.add_argument('--busy', help='the meet-busy flag to keep fresh')
    parser.add_argument('--seconds', type=float, help='stop after this many seconds')
    args = parser.parse_args(argv)
    return record(args.folder, busy=args.busy, max_seconds=args.seconds)


if __name__ == '__main__':
    sys.exit(main())
