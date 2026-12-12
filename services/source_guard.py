"""Fence direct runtime mutations of FRIDAY source. Developer tools run separately."""

import os
import re
import sys
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from pathlib import Path, PureWindowsPath
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
_output = ContextVar('work_order_output', default=())
_lock = threading.Lock()
_installed = False
_pinned = False
_scopes = 0
_protected_data = Path('memory/mind/signature.json')
_mutations = {'os.mkdir', 'os.remove', 'os.rmdir', 'os.chmod', 'os.chown', 'os.utime', 'os.truncate'}
_git_writes = {'add', 'apply', 'checkout', 'cherry-pick', 'clean', 'commit', 'merge', 'pull', 'push',
               'rebase', 'reset', 'restore', 'revert', 'switch'}


def _check(value, *, mkdir=False):
    if not isinstance(value, (str, bytes, os.PathLike)):
        return
    path = Path(os.path.abspath(os.fsdecode(value)))
    resolved = path.resolve()
    for candidate in (path, resolved):
        if not candidate.is_relative_to(ROOT):
            continue
        relative = candidate.relative_to(ROOT)
        if (relative.parts and relative.parts[0] in {'memory', 'logs'} and relative != _protected_data
                and (mkdir or not _protected_data.is_relative_to(relative))):
            continue
        if candidate in _output.get() and path == resolved:
            continue
        raise PermissionError('FRIDAY runtime cannot write into its source checkout.')


def _audit(event, args):
    if not (_pinned or _scopes):
        return
    if event == 'open':
        path, _, flags = args
        if flags and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            _check(path)
    elif event in _mutations:
        _check(args[0], mkdir=event == 'os.mkdir')
    elif event in {'os.rename', 'os.link'}:
        for path in args[:2]:
            _check(path)
    elif event == 'os.symlink':
        _check(args[1])
    elif event == 'sqlite3.connect':
        name = os.fsdecode(args[0])
        if name.startswith('file:'):
            uri = urlsplit(name)
            if parse_qs(uri.query).get('mode') == ['ro']:
                return
            # SQLite converts file:///C:/... to a native drive path on Windows.
            name = unquote(uri.path)
            if os.name == 'nt' and len(name) >= 3 and name[0] == '/' and name[2] == ':':
                name = name[1:]
        if name not in {':memory:', ''}:
            _check(name)
    elif event in {'subprocess.Popen', 'os.startfile', 'os.startfile/2'} and args[0] is not None:
        executable = PureWindowsPath(os.fsdecode(args[0])).stem.casefold()
        if executable in {'codex', 'codex-windows', 'codex-x86_64-pc-windows-msvc', 'codex-aarch64-pc-windows-msvc'}:
            raise PermissionError('Run Codex yourself from your development workspace.')
        if executable == 'git' and event == 'subprocess.Popen':
            arguments = args[1] if isinstance(args[1], (list, tuple)) else re.findall(r'"[^"]*"|\S+', args[1])
            if any(str(value).strip('"').casefold() in _git_writes for value in arguments[1:]):
                raise PermissionError('FRIDAY runtime can only inspect Git repositories.')


def _register():
    global _installed
    if not _installed:
        sys.dont_write_bytecode = True
        sys.addaudithook(_audit)
        _installed = True


def install():
    global _pinned
    with _lock:
        _register()
        _pinned = True


@contextmanager
def protect():
    global _scopes
    with _lock:
        _register()
        _scopes += 1
    try:
        yield
    finally:
        with _lock:
            _scopes -= 1


@contextmanager
def work_order_file(day: date):
    if type(day) is not date:
        raise ValueError('Use a local calendar date.')
    folder = ROOT / 'docs' / 'work_orders'
    target = folder / (day.isoformat() + '.md')
    if target.resolve() != target or folder.resolve() != folder:
        raise PermissionError('The work order directory must be inside FRIDAY and use regular paths.')
    token = _output.set((folder, target))
    try:
        yield target
    finally:
        _output.reset(token)
