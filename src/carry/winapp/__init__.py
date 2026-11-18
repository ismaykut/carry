"""Carry on Windows: a small window over carry.desktop, for meetings first.

The macOS app is SwiftUI and records with Apple's frameworks; here a WebView2 window
(pywebview) calls the same bridge in-process and a recorder process (carry.winapp.recorder)
writes the meeting's audio. At Stop the note is saved with an empty transcript and Whisper
fills it in the background (carry.meet), then the connected assistant summarises it as on a Mac.

`carry app open` (or the Start menu's Carry) opens the window; `carry app check` tests the
microphone, the call's audio and Whisper on this PC, in the console. A window that does not
open writes why to %APPDATA%\\Carry\\app.log.
"""
import argparse
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

from ..errors import CarryError

APP_NAME = 'Carry'
SETTINGS = 'app.json'
JOURNAL = 'meeting.json'  # beside the audio: what the save needs if the app quits mid-meeting

MESSAGES = {
    'meeting_needs_own_notes': 'Toplantılar senin not klasörüne yazılır; önce "carry setup" ile bir not klasörü bağla.',
    'whisper_runtime_missing': 'Whisper bu kurulumda yok. Carry\'yi yeniden kur (kurulum rehberindeki komut).',
    'no_connected_assistant': 'Özet için Claude Code ya da Codex not klasörüne bağlı olmalı (carry setup).',
    'meeting_summary_running': 'Bu toplantının özeti zaten hazırlanıyor.',
    'meeting_transcript_empty': 'Kayıtta konuşma duyulmadı.',
    'workspace_required': 'Carry kurulumu bulunamadı; önce "carry setup" çalıştır.',
    'uv_missing': 'uv bulunamadı; kurulum rehberindeki uv komutunu yeniden çalıştır.',
    'update_not_from_git': 'Bu kurulum dosyadan yapılmış; güncellemek için rehberdeki kurulum komutunu çalıştır.',
}


def settings_path():
    base = os.environ.get('APPDATA') or str(Path.home() / 'AppData' / 'Roaming')
    return Path(base) / APP_NAME / SETTINGS


def find_workspace(explicit=None):
    """The workspace the app opens: --workspace, CARRY_WORKSPACE, the one `carry app install`
    recorded, else ~/CarryState (where `carry setup` puts it)."""
    if explicit:
        return str(Path(explicit).expanduser())
    if os.environ.get('CARRY_WORKSPACE'):
        return os.environ['CARRY_WORKSPACE']
    try:
        saved = json.loads(settings_path().read_text(encoding='utf-8')).get('workspace')
        if saved and Path(saved).is_dir():
            return saved
    except (OSError, ValueError, AttributeError):
        pass
    default = Path.home() / 'CarryState'
    return str(default) if default.is_dir() else None


def python_for_children():
    """python.exe beside this interpreter (pythonw.exe gives a child no stdout to report on)."""
    here = Path(sys.executable)
    console = here.with_name('python.exe')
    return str(console) if here.name.lower() == 'pythonw.exe' and console.is_file() else sys.executable


def message(error):
    key = str(error).split(':')[0].strip()
    return MESSAGES.get(key, str(error))


class Meeting:
    """One recording in progress: its recorder process and what the save will need."""

    def __init__(self, workspace, title, language):
        self.name = str(uuid.uuid4())
        self.folder = Path(workspace) / 'meet-audio' / self.name
        self.folder.mkdir(parents=True, exist_ok=True)
        self.title = title.strip()
        self.language = language if language in ('Turkish', 'English') else 'Turkish'
        self.started = datetime.datetime.now().astimezone()
        self.seconds = 0.0
        self.levels = dict(me=0.0, others=0.0)
        self.warnings = []
        self.system = None
        self.stopped = None
        self.failed = None
        self.journal()
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0
        with open(log_path(), 'a', encoding='utf-8') as log:  # the recorder's own errors, for a report
            self.proc = subprocess.Popen(
                [python_for_children(), '-I', '-m', 'carry.winapp.recorder', '--folder', str(self.folder),
                 '--busy', str(Path(workspace) / 'meet-busy')],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                text=True, encoding='utf-8', errors='replace', creationflags=flags)
        self.done = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()

    def journal(self, **extra):
        data = dict(title=self.title, language=self.language, started=self.started.isoformat(timespec='seconds'), **extra)
        (self.folder / JOURNAL).write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')

    def _read(self):
        try:
            self._events()
        except Exception as exc:  # the recording goes on; Stop reads the files instead
            self.warnings.append(f'{type(exc).__name__}: {exc}')
        self.proc.wait()
        self.done.set()

    def _events(self):
        for raw in self.proc.stdout:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get('event')
            if kind == 'level':
                self.seconds = event.get('seconds', self.seconds)
                self.levels = dict(me=event.get('me', 0.0), others=event.get('others', 0.0))
            elif kind == 'started':
                self.system = event.get('system')
            elif kind == 'warning':
                self.warnings.append(event.get('message'))
            elif kind == 'error':
                self.failed = event.get('error')
            elif kind == 'stopped':
                self.stopped = event

    def stop(self, timeout=15):
        try:
            self.proc.stdin.write('stop\n')
            self.proc.stdin.flush()
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass
        if not self.done.wait(timeout):
            self.proc.kill()
            self.done.wait(5)
        return self.stopped

    def state(self):
        return dict(recording=not self.done.is_set(), seconds=self.seconds, levels=self.levels,
                    system=self.system, warnings=self.warnings[-3:], title=self.title)


class Api:
    """What the page calls (window.pywebview.api). Every call returns {ok, result|error}.
    Attributes are private: pywebview exposes every public attribute to the page."""

    def __init__(self, workspace):
        from ..desktop import Bridge
        self._workspace = workspace
        self._bridge = Bridge()
        self._lock = threading.Lock()
        self._meeting = None
        self._window = None

    def _dispatch(self, action, **fields):
        if not self._workspace:
            raise CarryError('workspace_required')
        with self._lock:
            return self._bridge.dispatch(dict(fields, action=action, workspace=self._workspace))

    def call(self, action, fields=None):
        allowed = {'meeting_list', 'meeting_summarize', 'whisper_status', 'whisper_download', 'snapshot',
                   'digest_items', 'digest_decide', 'digest_accept_all', 'digest_undo', 'review', 'settings'}
        try:
            if action not in allowed:
                raise CarryError('unknown_desktop_action')
            return dict(ok=True, result=self._dispatch(action, **(fields or {})))
        except CarryError as exc:
            return dict(ok=False, error=message(exc), code=str(exc))
        except Exception as exc:  # the page shows it; the window stays up
            return dict(ok=False, error=f'{type(exc).__name__}: {exc}'[:300])

    def info(self):
        return dict(workspace=self._workspace, unsaved=self.unsaved())

    def start(self, title='', language='Turkish'):
        try:
            if self._meeting and not self._meeting.done.is_set():
                return dict(ok=False, error='Zaten bir kayıt sürüyor.')
            whisper = self._dispatch('whisper_status')
            if not (whisper.get('runtime') and whisper.get('installed')):
                # Here Whisper is the only transcript: without it the audio would be dropped at Stop.
                return dict(ok=False, error='Önce Whisper modelini indir (Toplantılar bölümünde "İndir").')
            from ..meet import meeting_source
            from ..config import Workspace
            meeting_source(Workspace.load(self._workspace))  # fails now, not after an hour of recording
            self._meeting = Meeting(self._workspace, title, language)
            return dict(ok=True, result=self._meeting.state())
        except CarryError as exc:
            return dict(ok=False, error=message(exc))
        except Exception as exc:
            return dict(ok=False, error=f'{type(exc).__name__}: {exc}'[:300])

    def status(self):
        if not self._meeting:
            return dict(ok=True, result=dict(recording=False))
        state = self._meeting.state()
        if self._meeting.failed:
            state['error'] = self._meeting.failed
        return dict(ok=True, result=state)

    def stop(self):
        meeting = self._meeting
        if not meeting:
            return dict(ok=False, error='Kayıt yok.')
        stopped = meeting.stop() or {}
        self._meeting = None
        # Without the recorder's last word, the files say how long it ran and who was heard.
        seconds = stopped.get('seconds') or wav_seconds(meeting.folder / 'me.wav') or meeting.seconds
        mic_only = stopped['mic_only'] if 'mic_only' in stopped else not (meeting.folder / 'others.wav').is_file()
        return self._save(meeting.folder, meeting.title, meeting.language, meeting.started.isoformat(timespec='seconds'),
                          seconds, mic_only)

    def _save(self, folder, title, language, started, seconds, mic_only):
        if not (Path(folder) / 'me.wav').is_file():
            return dict(ok=False, error='Mikrofon kaydı alınamadı; "carry app check" ile mikrofonu dene.')
        try:
            whisper = self._dispatch('whisper_status')
            if not (whisper.get('runtime') and whisper.get('installed')):
                # The save would drop the audio, the only copy: keep it for "Kaydedilmemiş toplantı".
                return dict(ok=False, error='Whisper modeli kurulu değil; kayıt saklandı. Modeli indirince "Kaydet" de.')
            saved = self._dispatch('meeting_save', segments=[], audio=str(folder), title=title,
                                   title_auto=not title.strip(), started=started, duration=seconds,
                                   language=language, mic_only=bool(mic_only))
            (Path(folder) / JOURNAL).unlink(missing_ok=True)
            return dict(ok=True, result=saved)
        except CarryError as exc:
            return dict(ok=False, error=message(exc))
        except Exception as exc:
            return dict(ok=False, error=f'{type(exc).__name__}: {exc}'[:300])

    def unsaved(self):
        """Meetings recorded but never saved (the app closed mid-meeting): their journal remains."""
        if not self._workspace:
            return []
        root = Path(self._workspace) / 'meet-audio'
        current = self._meeting.folder if self._meeting else None
        out = []
        for journal in sorted(root.glob(f'*/{JOURNAL}')) if root.is_dir() else []:
            if journal.parent == current or not (journal.parent / 'me.wav').is_file():
                continue
            try:
                data = json.loads(journal.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            out.append(dict(name=journal.parent.name, title=data.get('title') or '', started=data.get('started')))
        return out

    def recover(self, name):
        from ..meet import AUDIO_NAME
        if not AUDIO_NAME.match(str(name)):
            return dict(ok=False, error='Geçersiz kayıt.')
        folder = Path(self._workspace) / 'meet-audio' / name
        try:
            data = json.loads((folder / JOURNAL).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return dict(ok=False, error='Kayıt bilgisi okunamadı.')
        seconds = wav_seconds(folder / 'me.wav')
        return self._save(folder, data.get('title') or '', data.get('language') or 'Turkish', data.get('started'),
                          seconds, not (folder / 'others.wav').is_file())

    def open_note(self, root, rel):
        from ..paths import resolve_within
        try:
            path = resolve_within(Path(root), rel)
        except Exception as exc:
            return dict(ok=False, error=f'{type(exc).__name__}: {exc}'[:300])
        if sys.platform != 'win32':
            return dict(ok=False, error='Yalnız Windows\'ta.')
        try:
            os.startfile(str(path))  # the .md opens in the owner's own editor
        except OSError:
            from ..background import system_tool
            subprocess.Popen([system_tool('notepad.exe'), str(path)])  # no app for .md: Notepad reads it
        return dict(ok=True)

    def update_check(self):
        from . import updates
        try:
            return dict(ok=True, result=updates.check())
        except Exception as exc:
            return dict(ok=False, error=f'{type(exc).__name__}: {exc}'[:300])

    def update_now(self):
        """Close the window and let PowerShell install the branch's head, then open it again.
        Not during a recording or a transcription: their process holds this installation's files."""
        from . import updates
        from .install import windowed_python
        if self._meeting and not self._meeting.done.is_set():
            return dict(ok=False, error='Kayıt sürerken güncellenmez; önce kaydı durdur.')
        try:
            busy = [m for m in self._dispatch('meeting_list')['meetings'] if m['status'] in ('running', 'transcribing')]
            if busy:
                return dict(ok=False, error='Bir toplantı hâlâ yazıya dökülüyor ya da özetleniyor; bitince güncelle.')
            updates.start(log_path(), windowed_python())
        except CarryError as exc:
            return dict(ok=False, error=message(exc))
        except Exception as exc:
            return dict(ok=False, error=f'{type(exc).__name__}: {exc}'[:300])
        if self._window is not None:
            threading.Timer(0.5, self._window.destroy).start()  # the page gets its answer first
        return dict(ok=True)

    def closing(self):
        """The window closes during a recording: stop and save it rather than lose it."""
        if self._meeting and not self._meeting.done.is_set():
            self.stop()


def wav_seconds(path):
    import wave
    try:
        with wave.open(str(path), 'rb') as w:
            return w.getnframes() / float(w.getframerate())
    except (OSError, wave.Error, EOFError):
        return 0.0


def log_path():
    path = settings_path().with_name('app.log')
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def page():
    from importlib import resources
    return (resources.files('carry') / 'winapp' / 'ui.html').read_text(encoding='utf-8')


def run_window(workspace):
    import webview
    api = Api(workspace)
    window = webview.create_window(APP_NAME, html=page(), js_api=api, width=760, height=720, min_size=(560, 520))
    api._window = window
    window.events.closing += api.closing
    # WebView2 only: the old Internet Explorer engine cannot run the page.
    webview.start(gui='edgechromium' if sys.platform == 'win32' else None)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog='carry-app', description='Carry on Windows: record meetings, review notes.')
    parser.add_argument('--workspace', help='workspace state directory (default: the one carry setup made)')
    parser.add_argument('--check', action='store_true', help='test the microphone, the call audio and Whisper')
    parser.add_argument('--download', action='store_true', help='with --check: download the Whisper model first')
    parser.add_argument('--seconds', type=int, default=20, help='with --check: how long to record')
    args = parser.parse_args(argv)
    if args.check:
        from .doctor import check
        return 1 if check(seconds=args.seconds, download=args.download) else 0
    try:
        return run_window(find_workspace(args.workspace))
    except Exception:
        # Started from the Start menu (pythonw) nothing is shown: the log is what gets reported.
        import traceback
        with open(log_path(), 'a', encoding='utf-8') as log:
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} window failed\n{traceback.format_exc()}\n")
        raise


if __name__ == '__main__':
    sys.exit(main())
