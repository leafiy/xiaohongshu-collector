"""Small OS integrations: keep the computer awake, open a folder, pick a folder."""
import os
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path

from .paths import IS_MAC, IS_WINDOWS

if IS_WINDOWS:
    import ctypes

    _ES_CONTINUOUS = 0x80000000
    _ES_SYSTEM_REQUIRED = 0x00000001


@contextmanager
def keep_awake():
    """Stop the computer from sleeping while a run is active. Call it from the collecting thread."""
    helper = None
    if IS_MAC:
        try:
            helper = subprocess.Popen(['/usr/bin/caffeinate', '-i', '-w', str(os.getpid())],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
        except OSError:
            helper = None
    elif IS_WINDOWS:
        # Applies to the calling thread until it is reset or the thread ends.
        ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
    try:
        yield
    finally:
        if helper is not None:
            helper.terminate()
            try:
                helper.wait(5)
            except subprocess.TimeoutExpired:
                helper.kill()
        elif IS_WINDOWS:
            ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS)


def open_folder(path):
    path = str(path)
    if IS_WINDOWS:
        os.startfile(path)  # noqa: S606 - opens Explorer on the user's own folder
    elif IS_MAC:
        subprocess.run(['/usr/bin/open', path], check=False, timeout=15)
    else:
        subprocess.run(['xdg-open', path], check=False, timeout=15)


_MAC_PICKER = (
    'on run argv',
    'activate',
    'set startFolder to (item 1 of argv) as POSIX file',
    'return POSIX path of (choose folder with prompt "选择保存位置" default location startFolder)',
    'end run',
)

_WINDOWS_PICKER = (
    'Add-Type -AssemblyName System.Windows.Forms;'
    '$owner = New-Object System.Windows.Forms.Form -Property @{TopMost=$true; ShowInTaskbar=$false};'
    '$dialog = New-Object System.Windows.Forms.FolderBrowserDialog;'
    '$dialog.Description = $env:XHS_PICK_TITLE;'
    '$dialog.SelectedPath = $env:XHS_PICK_START;'
    'if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {'
    '[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; [Console]::Write($dialog.SelectedPath) }'
)


def pick_folder(start=''):
    """Show the system folder chooser on this computer. Returns '' when cancelled."""
    start_path = Path(start).expanduser() if start else Path.home()
    while not start_path.is_dir() and start_path != start_path.parent:
        start_path = start_path.parent
    if not start_path.is_dir():
        start_path = Path.home()
    if IS_MAC:
        args = ['/usr/bin/osascript']
        for line in _MAC_PICKER:
            args += ['-e', line]
        result = subprocess.run(args + [str(start_path)], capture_output=True, timeout=900)
        output = result.stdout.decode('utf-8', 'replace').strip() if result.returncode == 0 else ''
        return output.rstrip('/') or output
    if IS_WINDOWS:
        env = dict(os.environ, XHS_PICK_TITLE='选择保存位置', XHS_PICK_START=str(start_path))
        result = subprocess.run(['powershell', '-NoProfile', '-STA', '-ExecutionPolicy', 'Bypass',
                                 '-Command', _WINDOWS_PICKER], capture_output=True, timeout=900, env=env)
        return result.stdout.decode('utf-8', 'replace').lstrip('﻿').strip()
    if shutil.which('zenity'):
        result = subprocess.run(['zenity', '--file-selection', '--directory', '--filename', str(start_path) + '/'],
                                capture_output=True, timeout=900)
        return result.stdout.decode('utf-8', 'replace').strip() if result.returncode == 0 else ''
    raise OSError('当前系统不支持选择文件夹，请直接输入路径')
