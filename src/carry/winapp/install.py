"""`carry app install` on Windows: a Start menu shortcut to this installation's Carry window.

Like the macOS app, nothing is bundled: the shortcut runs pythonw.exe of this installation with
`-m carry.winapp`, so `carry update` updates the window too. The workspace it opens is kept in
%APPDATA%\\Carry\\app.json.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

from ..background import system_tool
from ..errors import CarryError
from . import settings_path

SHORTCUT = 'Carry.lnk'


def start_menu():
    base = os.environ.get('APPDATA') or str(Path.home() / 'AppData' / 'Roaming')
    return Path(base) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs'


def windowed_python(python=None):
    here = Path(python or sys.executable)
    quiet = here.with_name('pythonw.exe')
    return quiet if quiet.is_file() else here


def missing_parts():
    """The Windows app's own packages (the `windows` extra) that this installation lacks."""
    missing = []
    for module, package in (('webview', 'pywebview'), ('soundcard', 'soundcard')):
        try:
            __import__(module)
        except Exception:
            missing.append(package)
    return missing


def install(workspace=None, python=None):
    if sys.platform != 'win32':
        raise CarryError('app_requires_windows')
    missing = missing_parts()
    if missing:
        raise CarryError('app_needs_windows_extra: ' + ', '.join(missing))
    if workspace:
        settings = settings_path()
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps(dict(workspace=str(Path(workspace).expanduser())), ensure_ascii=False), encoding='utf-8')
    target = start_menu() / SHORTCUT
    target.parent.mkdir(parents=True, exist_ok=True)
    # The values go in through the environment, never into the script's text: a path with a
    # quote or a $ in it cannot change what PowerShell runs.
    script = ('$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:CARRY_LNK); '
              '$s.TargetPath = $env:CARRY_EXE; $s.Arguments = "-m carry.winapp"; '
              '$s.WorkingDirectory = $env:USERPROFILE; $s.Description = "Carry"; $s.Save()')
    env = dict(os.environ, CARRY_LNK=str(target), CARRY_EXE=str(windowed_python(python)))
    done = subprocess.run([system_tool(r'WindowsPowerShell\v1.0\powershell.exe'), '-NoProfile', '-NonInteractive', '-Command', script],
                          env=env, capture_output=True, text=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    if done.returncode != 0 or not target.is_file():
        raise CarryError('app_shortcut_failed: ' + (done.stderr or done.stdout).strip()[-200:])
    return target


def remove():
    target = start_menu() / SHORTCUT
    if target.is_file():
        target.unlink()
        return True
    return False


def open_app(workspace=None, python=None):
    from ..background import detached
    args = [str(windowed_python(python)), '-m', 'carry.winapp'] + (['--workspace', str(workspace)] if workspace else [])
    detached(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
