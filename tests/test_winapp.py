"""Carry on Windows: the recorder's audio files, the save at Stop and Whisper as the only transcript.

The capture devices are faked; what is checked is the contract with carry.meet: 16 kHz mono
16-bit WAV per side, kept on the wall clock, and a meeting saved with an empty transcript."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import wave
from unittest.mock import patch

import _support  # noqa: F401
from carry import harvest, meet, vault, whisper_model, winapp
from carry.config import Workspace
from carry.errors import CarryError, ProviderUnavailable
from carry.markdown import parse_frontmatter
from carry.winapp import recorder

try:
    import numpy as np
except ImportError:  # numpy is a core dependency; this only keeps the import error readable
    np = None


def sine(rate, seconds, hz=440.0, amplitude=0.5):
    t = np.arange(int(rate * seconds)) / rate
    return amplitude * np.sin(2 * np.pi * hz * t)


class FakeRecorder:
    def __init__(self, blocks, rate):
        self.blocks, self.rate = blocks, rate

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def record(self, numframes=None):
        try:
            block = next(self.blocks)
        except StopIteration:
            time.sleep(0.05)
            return np.zeros((0, 2))
        time.sleep(numframes / self.rate)  # a device hands a block when it has filled
        return block


class FakeDevice:
    """A capture device at 48 kHz stereo that gives `seconds` of a tone, then nothing (a
    loopback in silence), or refuses every rate."""

    def __init__(self, name, seconds=1.0, refuse=False):
        self.name, self.seconds, self.refuse = name, seconds, refuse

    def recorder(self, samplerate, blocksize):
        if self.refuse:
            raise RuntimeError('format not supported')
        if samplerate != 48000:
            raise RuntimeError('format not supported')
        mono = sine(48000, self.seconds)
        stereo = np.stack([mono, mono], axis=1)
        return FakeRecorder(iter([stereo[i:i + blocksize] for i in range(0, len(stereo), blocksize)]), samplerate)


def read(path):
    with wave.open(str(path), 'rb') as w:
        return (w.getframerate(), w.getnchannels(), w.getsampwidth()), w.getnframes()


@unittest.skipIf(np is None, 'numpy')
class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_resampling_keeps_the_tone_and_has_no_seam_between_blocks(self):
        tone = sine(48000, 1.0, hz=1000)
        whole = recorder.Resampler(48000).push(tone)
        parts = recorder.Resampler(48000)
        pieces = np.concatenate([parts.push(tone[i:i + 4800]) for i in range(0, len(tone), 4800)])
        self.assertAlmostEqual(len(whole) / 16000, 1.0, delta=0.01)
        self.assertEqual(len(pieces), len(whole))
        self.assertLess(float(np.max(np.abs(pieces - whole))), 1e-9)
        spectrum = np.abs(np.fft.rfft(whole[200:]))
        self.assertAlmostEqual(float(np.argmax(spectrum)) * 16000 / len(whole[200:]) / 2 * 2, 1000, delta=5)

    def test_a_rate_that_is_not_a_multiple_is_resampled_too(self):
        out = recorder.Resampler(44100).push(sine(44100, 2.0))
        self.assertAlmostEqual(len(out) / 16000, 2.0, delta=0.01)

    def test_frequencies_above_eight_khz_do_not_fold_into_speech(self):
        out = recorder.Resampler(48000).push(sine(48000, 1.0, hz=12000))
        self.assertLess(float(np.sqrt(np.mean(out[100:] ** 2))), 0.02)  # a 0.35 RMS tone, filtered out

    def test_a_side_that_fell_silent_is_padded_to_the_wall_clock(self):
        track = recorder.Track(self.dir / 'others.wav', origin=100.0)
        track.write(np.full(16000, 0.1), now=101.0)   # the first second
        track.write(np.full(1600, 0.1), now=104.1)    # nothing for three seconds, then 0.1 s
        track.close()
        fmt, frames = read(self.dir / 'others.wav')
        self.assertEqual(fmt, (16000, 1, 2))
        self.assertAlmostEqual(frames / 16000, 4.1, delta=0.01)
        samples = whisper_model.read_wav(self.dir / 'others.wav')
        self.assertEqual(float(np.max(np.abs(samples[20000:60000]))), 0.0)  # the gap is silence
        self.assertAlmostEqual(float(samples[-1]), 0.1, delta=0.001)

    def test_small_jitter_is_not_padded(self):
        track = recorder.Track(self.dir / 'me.wav', origin=0.0)
        track.write(np.zeros(16000), now=1.3)
        track.close()
        self.assertEqual(read(self.dir / 'me.wav')[1], 16000)

    def record(self, mic, loop, seconds=1.5):
        events = []
        busy = self.dir / 'meet-busy'
        with patch.object(recorder, 'devices', return_value=(mic, loop)), \
                patch.object(recorder, 'say', side_effect=lambda **e: events.append(e)):
            code = recorder.record(self.dir / 'm1', busy=busy, max_seconds=seconds, listen=False)
        self.assertFalse(busy.exists())  # a stopped recording never keeps Whisper paused
        return code, events

    def test_both_sides_are_written_as_whisper_reads_them(self):
        code, events = self.record(FakeDevice('Mic'), FakeDevice('Speakers'))
        self.assertEqual(code, 0)
        for side in ('me', 'others'):
            fmt, frames = read(self.dir / 'm1' / f'{side}.wav')
            self.assertEqual(fmt, (16000, 1, 2))
            self.assertGreater(frames, 12000)
        stopped = events[-1]
        self.assertEqual((stopped['event'], stopped['mic_only']), ('stopped', False))
        self.assertEqual(events[0], dict(event='started', microphone='Mic', system='Speakers'))
        self.assertTrue(any(e['event'] == 'level' and e['me'] > 0.1 for e in events))

    def test_a_call_side_that_never_played_leaves_a_mic_only_meeting(self):
        code, events = self.record(FakeDevice('Mic'), FakeDevice('Speakers', seconds=0))
        self.assertEqual(code, 0)
        self.assertFalse((self.dir / 'm1' / 'others.wav').exists())
        self.assertTrue(events[-1]['mic_only'])

    def test_a_loopback_that_cannot_open_is_a_warning_not_a_failure(self):
        code, events = self.record(FakeDevice('Mic'), FakeDevice('Speakers', refuse=True))
        self.assertEqual(code, 0)
        self.assertTrue(events[-1]['mic_only'])
        self.assertTrue(any(e['event'] == 'warning' and e['message'].startswith('others') for e in events))

    def test_no_microphone_ends_the_recording(self):
        code, events = self.record(FakeDevice('Mic', refuse=True), None, seconds=5)
        self.assertEqual(code, 1)
        self.assertTrue(events[-1]['mic_only'])

    def test_what_the_recorder_says_survives_a_windows_code_page(self):
        out = io.StringIO()
        with patch.object(sys, 'stdout', out):
            recorder.say(event='started', microphone='Mikrofon', system='Hoparlör (Realtek)')
        raw = out.getvalue().encode('cp1254')  # how a pipe carries it on a Turkish Windows
        self.assertEqual(json.loads(raw.decode('utf-8'))['system'], 'Hoparlör (Realtek)')

    def test_stop_on_stdin_ends_it(self):
        reader, writer = os.pipe()
        lines = os.fdopen(reader, 'r')
        result = {}

        def run():
            with patch.object(recorder, 'devices', return_value=(FakeDevice('Mic', seconds=30), None)), \
                    patch.object(recorder, 'say', side_effect=lambda **e: None):
                result['code'] = recorder.record(self.dir / 'm2', stdin=lines)
        worker = threading.Thread(target=run); worker.start()
        time.sleep(1.5)
        os.write(writer, b'stop\n'); os.close(writer)
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result['code'], 0)
        lines.close()


class MeetOnWindowsTest(unittest.TestCase):
    """The parts of carry.meet a Windows meeting goes through: no live transcript, Whisper only."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / 'Vault'
        vault.apply(vault.plan(self.root, language='Turkish', workspace=base / 'ws', attach=True), git=False)
        self.ws = Workspace.load(base / 'ws')
        stop = patch.object(harvest, 'ask_agent', side_effect=CarryError('no_agent_in_tests')); stop.start(); self.addCleanup(stop.stop)
        reindex = patch.object(meet, 'reindex'); reindex.start(); self.addCleanup(reindex.stop)

    def audio(self, name='4b0c7a52-1f0e-4a43-9d7c-0d3f8f0e2a11', journal=None):
        folder = Path(self.ws.state_dir) / 'meet-audio' / name
        folder.mkdir(parents=True)
        for side in ('me', 'others'):
            with wave.open(str(folder / f'{side}.wav'), 'wb') as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(b'\0\0' * 32000)
        if journal:
            (folder / winapp.JOURNAL).write_text(json.dumps(journal), encoding='utf-8')
        return folder

    def test_a_failed_whisper_keeps_the_only_copy_of_the_audio_for_a_retry(self):
        rel = meet.save(self.ws, [], title='Windows', started='2026-11-18T10:00:00+03:00', duration=120, whisper=True)['path']
        folder = self.audio()
        with patch.object(whisper_model, 'load', side_effect=ProviderUnavailable('whisper_load_failed:RuntimeError')), \
                patch('sys.stderr', io.StringIO()):
            self.assertFalse(meet.transcribe(self.ws, rel, self.root, folder.name))
        self.assertTrue((folder / 'me.wav').exists())

    def test_the_retry_after_a_failed_whisper_finds_the_kept_audio(self):
        rel = meet.save(self.ws, [], title='Windows', started='2026-11-18T10:00:00+03:00', duration=120, whisper=True)['path']
        folder = self.audio()
        meet._record(self.ws, rel, status='running', pid=1, audio=folder.name)
        with patch.object(whisper_model, 'load', side_effect=ProviderUnavailable('whisper_load_failed:RuntimeError')), \
                patch('sys.stderr', io.StringIO()), self.assertRaisesRegex(CarryError, 'meeting_transcript_empty'):
            meet.summarize(self.ws, rel, which='claude:sonnet', audio=folder.name)
        self.assertEqual(meet.leftover_audio(self.ws, rel), folder.name)
        listed = {m['path']: m for m in meet.listing(self.ws)['meetings']}
        self.assertEqual(listed[rel]['status'], 'failed')

    def test_whisper_fills_an_empty_note_and_the_audio_goes(self):
        rel = meet.save(self.ws, [], title='Windows', started='2026-11-18T10:00:00+03:00', duration=120, whisper=True)['path']
        self.assertIn('meet_status: pending', (self.root / rel).read_text(encoding='utf-8'))
        folder = self.audio()
        heard = iter([[(0.5, 3.0, 'Merhaba, Windows kaydı çalışıyor.')], [(4.0, 7.0, 'Karşı taraf da duyuluyor.')]])
        with patch.object(whisper_model, 'load', return_value=object()), \
                patch.object(whisper_model, 'read_wav', return_value=[0.0] * 10), \
                patch.object(whisper_model, 'transcribe', side_effect=lambda *a, **k: next(heard)):
            self.assertTrue(meet.transcribe(self.ws, rel, self.root, folder.name))
        self.assertFalse(folder.exists())
        front, body = parse_frontmatter((self.root / rel).read_text(encoding='utf-8'))
        self.assertEqual(front['meet_transcript'], 'whisper')
        self.assertIn('Ben:** Merhaba, Windows kaydı çalışıyor.', body)
        self.assertIn('Karşı taraf:** Karşı taraf da duyuluyor.', body)

    def test_alive_never_signals_a_process(self):
        for pid in (None, '', 'x', 0, -4):
            self.assertFalse(meet._alive(pid))
        self.assertTrue(meet._alive(os.getpid()))

    def test_the_summary_on_windows_finds_the_assistants_on_a_windows_path(self):
        found = {'claude': r'C:\Users\a\.local\bin\claude.exe', 'codex': None}
        with patch.object(meet.sys, 'platform', 'win32'), patch('carry.background.which', side_effect=found.get), \
                patch.dict(os.environ, {'APPDATA': r'C:\Users\a\AppData\Roaming'}):
            folders = meet._assistant_path()
        self.assertEqual(folders[-1], str(Path(r'C:\Users\a\AppData\Roaming') / 'npm'))
        self.assertTrue(all(':' not in f.replace(':\\', '') for f in folders))  # never cut at a drive letter

    def api(self):
        api = winapp.Api(str(self.ws.state_dir))
        return api

    def test_recording_does_not_start_without_whisper(self):
        with patch.object(meet, 'whisper_ready', return_value=False), \
                patch.object(whisper_model, 'runtime_available', return_value=True), \
                patch.object(whisper_model, 'installed', return_value=False), \
                patch.object(winapp, 'Meeting') as meeting:
            result = self.api().start('Deneme')
        self.assertFalse(result['ok'])
        self.assertIn('Whisper', result['error'])
        meeting.assert_not_called()

    def test_a_meeting_left_unsaved_is_offered_and_saved_for_whisper(self):
        folder = self.audio(journal=dict(title='', language='Turkish', started='2026-11-18T09:00:00+03:00'))
        api = self.api()
        self.assertEqual([u['name'] for u in api.unsaved()], [folder.name])
        with patch.object(meet, 'whisper_ready', return_value=True), patch.object(meet, 'spawn') as spawn, \
                patch.object(whisper_model, 'runtime_available', return_value=True), \
                patch.object(whisper_model, 'installed', return_value=True), \
                patch('carry.desktop.maintenance.start'):
            result = api.recover(folder.name)
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['result']['whisper'])
        self.assertEqual(spawn.call_args.kwargs['audio'], folder.name)
        text = (self.root / result['result']['path']).read_text(encoding='utf-8')
        self.assertIn('meet_title: auto', text)  # nobody typed a name: the summary gives one
        self.assertNotIn('meet_mic_only', text)
        self.assertEqual(api.unsaved(), [])
        self.assertFalse((folder / winapp.JOURNAL).exists())

    def test_without_whisper_the_save_keeps_the_audio(self):
        folder = self.audio(journal=dict(title='Deneme', language='Turkish', started='2026-11-18T09:00:00+03:00'))
        with patch.object(whisper_model, 'runtime_available', return_value=True), \
                patch.object(whisper_model, 'installed', return_value=False):
            result = self.api().recover(folder.name)
        self.assertFalse(result['ok'])
        self.assertTrue((folder / 'me.wav').exists() and (folder / winapp.JOURNAL).exists())

    def test_a_recorder_that_never_said_stopped_is_saved_from_its_files(self):
        folder = self.audio()
        meeting = winapp.Meeting.__new__(winapp.Meeting)
        meeting.folder, meeting.title, meeting.language, meeting.seconds = folder, '', 'Turkish', 0.0
        meeting.started = winapp.datetime.datetime(2026, 11, 18, 9, 0).astimezone()
        meeting.stop = lambda: None
        api = self.api()
        api._meeting = meeting
        with patch.object(meet, 'whisper_ready', return_value=True), \
                patch.object(whisper_model, 'runtime_available', return_value=True), \
                patch.object(whisper_model, 'installed', return_value=True), \
                patch.object(meet, 'spawn'), patch('carry.desktop.maintenance.start'):
            result = api.stop()
        self.assertTrue(result['ok'], result)
        text = (self.root / result['result']['path']).read_text(encoding='utf-8')
        self.assertNotIn('meet_mic_only', text)  # others.wav is there: the call was heard

    def test_the_page_can_reach_only_its_own_actions(self):
        result = self.api().call('jev_key', dict(key='x'))
        self.assertFalse(result['ok'])
        self.assertEqual(result['code'], 'unknown_desktop_action')

    def test_the_page_never_sees_the_bridge_or_the_recording(self):
        api = self.api()
        public = {k for k in vars(api) if not k.startswith('_')}
        self.assertEqual(public, set())

    def test_the_window_finds_the_workspace_carry_setup_made(self):
        with patch.dict(os.environ, {'APPDATA': self.tmp.name}, clear=False):
            os.environ.pop('CARRY_WORKSPACE', None)
            settings = winapp.settings_path()
            settings.parent.mkdir(parents=True)
            settings.write_text(json.dumps(dict(workspace=str(self.ws.state_dir))), encoding='utf-8')
            self.assertEqual(winapp.find_workspace(), str(self.ws.state_dir))
            self.assertEqual(winapp.find_workspace('~/elsewhere'), str(Path('~/elsewhere').expanduser()))


class UpdateTest(unittest.TestCase):
    """The Güncelle button: the branch Carry was installed from, and only Carry reinstalled."""
    SOURCE = ('https://github.com/ismaykut/carry', 'windows-app', 'a' * 40)

    def test_the_update_reinstalls_carry_from_its_branch_with_its_extras(self):
        from carry.winapp import updates
        with patch.object(updates, 'source', return_value=self.SOURCE), \
                patch('carry.update.installed_extras', return_value=['windows']):
            self.assertEqual(updates.requirement(), 'carry[windows] @ git+https://github.com/ismaykut/carry@windows-app')

    def test_a_new_commit_on_the_branch_is_an_update(self):
        from carry.winapp import updates
        answer = type('Done', (), dict(returncode=0, stdout='b' * 40 + '\trefs/heads/windows-app\n'))
        with patch.object(updates, 'source', return_value=self.SOURCE), patch.object(updates, 'which', return_value='/usr/bin/git'), \
                patch.object(updates.subprocess, 'run', return_value=answer) as run:
            result = updates.check()
        self.assertEqual((result['available'], result['commit'], result['latest']), (True, 'aaaaaaa', 'bbbbbbb'))
        self.assertEqual(run.call_args.args[0][1:], ['ls-remote', 'https://github.com/ismaykut/carry', 'windows-app'])
        answer.stdout = 'a' * 40 + '\trefs/heads/windows-app\n'
        with patch.object(updates, 'source', return_value=self.SOURCE), patch.object(updates, 'which', return_value='/usr/bin/git'), \
                patch.object(updates.subprocess, 'run', return_value=answer):
            self.assertFalse(updates.check()['available'])

    def test_an_install_from_a_file_shows_no_button(self):
        from carry.winapp import updates
        with patch.object(updates, 'source', return_value=None):
            self.assertIsNone(updates.check()['available'])

    def test_no_update_during_a_recording(self):
        api = winapp.Api('/nonexistent')
        api._meeting = type('M', (), dict(done=threading.Event()))()
        self.assertFalse(api.update_now()['ok'])


if __name__ == '__main__':
    unittest.main()
