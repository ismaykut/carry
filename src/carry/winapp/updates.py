"""The window's "Güncelle" button: is there a newer commit on the branch Carry was installed
from, and install it.

Carry installed with `uv tool install "carry[windows] @ git+<repo>@<branch>"` records that
branch; the check asks the repository for its head (git ls-remote, no window). The update runs
after the window closes, from PowerShell, so no file of this process is in use: it reinstalls
only Carry itself from the branch's head (its dependencies stay as they are, a running Claude
Code may hold them open) and opens the window again.
"""
import json
import os
from importlib import metadata
from pathlib import Path
import subprocess
import sys

from ..background import detached, system_tool, which
from ..errors import CarryError

TIMEOUT = 30


def source():
    """(repository url, branch, installed commit), or None when Carry was not installed from git."""
    try:
        direct = json.loads(metadata.distribution('carry').read_text('direct_url.json') or '{}')
    except (metadata.PackageNotFoundError, ValueError):
        return None
    vcs = direct.get('vcs_info') or {}
    if vcs.get('vcs') != 'git' or not direct.get('url'):
        return None
    return direct['url'], vcs.get('requested_revision') or 'HEAD', vcs.get('commit_id', '')


def _quiet():
    return dict(creationflags=subprocess.CREATE_NO_WINDOW) if sys.platform == 'win32' else {}


def check():
    version = metadata.version('carry')
    found = source()
    if not found:
        return dict(version=version, commit=None, available=None, reason='not_installed_from_git')
    url, branch, installed = found
    git = which('git')
    if not git:
        return dict(version=version, commit=installed[:7], available=None, reason='git_missing')
    try:
        heads = subprocess.run([git, 'ls-remote', url, branch], capture_output=True, text=True, encoding='utf-8',
                               timeout=TIMEOUT, env=dict(os.environ, GIT_TERMINAL_PROMPT='0'), **_quiet())
    except (OSError, subprocess.SubprocessError) as exc:
        return dict(version=version, commit=installed[:7], available=None, reason=type(exc).__name__)
    latest = heads.stdout.split()[0] if heads.returncode == 0 and heads.stdout.split() else ''
    return dict(version=version, commit=installed[:7], latest=latest[:7] or None,
                available=bool(latest) and latest != installed, reason=None if latest else 'no_answer')


def requirement():
    """What `uv tool install` gets to put the branch's head in place: the same extras, the same branch."""
    from ..update import installed_extras
    found = source()
    if not found:
        raise CarryError('update_not_from_git')
    url, branch, _ = found
    extras = installed_extras()
    name = f"carry[{','.join(extras)}]" if extras else 'carry'
    url = url if url.startswith('git+') else 'git+' + url
    return f'{name} @ {url}' + (f'@{branch}' if branch != 'HEAD' else '')


def uv():
    found = which('uv') or next((str(p) for p in (Path.home() / '.local' / 'bin' / 'uv.exe',
                                                   Path.home() / '.cargo' / 'bin' / 'uv.exe') if p.is_file()), None)
    if not found:
        raise CarryError('uv_missing')
    return found


SCRIPT = ('Wait-Process -Id ([int]$env:CARRY_WAIT_PID) -Timeout 60 -ErrorAction SilentlyContinue; '
          '"$(Get-Date -Format s) update: $env:CARRY_REQUIREMENT" | Out-File -Append -Encoding utf8 $env:CARRY_LOG; '
          '& $env:CARRY_UV tool install --python $env:CARRY_PYTHON_VERSION --refresh-package carry --reinstall-package carry '
          '$env:CARRY_REQUIREMENT *>&1 | Out-File -Append -Encoding utf8 $env:CARRY_LOG; '
          'Start-Process -FilePath $env:CARRY_PYTHONW -ArgumentList "-m", "carry.winapp"')


def start(log, pythonw):
    """Hand the update to PowerShell, which waits for this process to end. The caller closes the window."""
    if sys.platform != 'win32':
        raise CarryError('update_windows_only')
    # Every value goes in through the environment, never into the script's text.
    env = dict(os.environ, CARRY_WAIT_PID=str(os.getpid()), CARRY_UV=uv(), CARRY_REQUIREMENT=requirement(),
               CARRY_LOG=str(log), CARRY_PYTHONW=str(pythonw),
               CARRY_PYTHON_VERSION=f'{sys.version_info.major}.{sys.version_info.minor}')
    detached([system_tool(r'WindowsPowerShell\v1.0\powershell.exe'), '-NoProfile', '-NonInteractive',
              '-ExecutionPolicy', 'Bypass', '-Command', SCRIPT],
             env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
