"""ego lite integration: find the `ego-browser` command and run page scripts through it.

The user installs ego lite (https://lite.ego.app/download); this module only detects it.
ego lite's onboarding puts `ego-browser` on the PATH (on macOS usually ~/.local/bin).
"""
import base64
import json
import os
import re
import shutil
import signal
import subprocess
import threading
from pathlib import Path

from .paths import IS_MAC, IS_WINDOWS

DOWNLOAD_URL = 'https://lite.ego.app/download'
EXPLORE_URL = 'https://www.xiaohongshu.com/explore'
DRIVER = Path(__file__).resolve().parent / 'driver.js'
MISSING = '未检测到 ego lite。请先从 https://lite.ego.app/download 下载安装，打开一次完成首次设置，再回来开始采集。'

_RESULT = re.compile(r'XHS_RESULT:([A-Za-z0-9+/=]+)')
_UNAVAILABLE = re.compile(r'(?m)Error: NOTE_UNAVAILABLE\s*$')


class EgoError(Exception):
    """An ego lite problem. The message is shown to the user as is."""


class EgoMissing(EgoError):
    pass


class Blocked(EgoError):
    """Xiaohongshu asks to log in or shows a verification page. Collecting must stop."""


class BrowserError(EgoError):
    """A page script failed or timed out. Worth retrying a few times."""


class NoteUnavailable(EgoError):
    """The note is deleted, private or otherwise not shown."""


class Cancelled(Exception):
    """The run was stopped while a page script was running."""


# ---------------------------------------------------------------- detection

def _windows_path_dirs():
    """PATH as stored in the registry. Installing ego lite updates it there, while this
    process keeps the copy it started with."""
    import winreg
    keys = ((winreg.HKEY_CURRENT_USER, 'Environment'),
            (winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment'))
    dirs = []
    for root, name in keys:
        try:
            with winreg.OpenKey(root, name) as key:
                value, _ = winreg.QueryValueEx(key, 'Path')
        except OSError:
            continue
        dirs += [os.path.expandvars(d) for d in str(value).split(';') if d.strip()]
    return dirs


def find_ego():
    """Absolute path of the ego-browser command, or None."""
    override = os.getenv('EGO_BROWSER')
    if override:
        found = shutil.which(os.path.expanduser(override))
        return str(Path(found).absolute()) if found else None
    found = shutil.which('ego-browser')
    if not found:
        extra = [str(Path.home() / '.local' / 'bin')]
        if IS_WINDOWS:
            extra += _windows_path_dirs()
        found = shutil.which('ego-browser', path=os.pathsep.join(extra))
    if not found and IS_MAC:
        for apps in (Path('/Applications'), Path.home() / 'Applications'):
            contents = apps / 'ego lite.app' / 'Contents'
            candidates = [contents / 'MacOS' / 'ego-browser']
            candidates += contents.glob('Frameworks/*.framework/Versions/*/Helpers/ego-browser')
            for candidate in candidates:
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    found = str(candidate)
                    break
            if found:
                break
    return str(Path(found).absolute()) if found else None


# ---------------------------------------------------------------- running scripts

def _launch(exe):
    # A separate process group: Ctrl-C in the terminal reaches this program, which then
    # stops the script itself, instead of killing it mid-page.
    options = {}
    if IS_WINDOWS:
        options['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options['start_new_session'] = True
    try:
        return subprocess.Popen([exe, 'nodejs'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, encoding='utf-8', errors='replace', **options)
    except OSError as exc:
        raise EgoMissing(f'无法启动 ego-browser（{exe}）：{exc.strerror or exc}') from None


def _kill(proc):
    if proc.poll() is not None:
        return
    try:
        if IS_WINDOWS:
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(proc.pid)], capture_output=True, timeout=15)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _communicate(proc, script, timeout):
    try:
        out, err = proc.communicate(script, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill(proc)
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise BrowserError(f'ego lite 在 {timeout} 秒内没有完成操作，请确认 ego lite 已打开、页面正常') from None
    return (out or '') + '\n' + (err or '')


_STACK = re.compile(r'^\s+at\s|process exited with code')
_HEADLINE = re.compile(r'^\w*Error(?: \[[^\]]*\])?: ')


def summarize(output):
    """The error message of a failed script, without the stack trace that used to crowd it out."""
    lines = [line for line in re.sub(r'https?://\S+', '[URL]', output).splitlines()
             if line.strip() and not _STACK.search(line)]
    heads = [i for i, line in enumerate(lines) if _HEADLINE.match(line)]
    if heads:
        return '\n'.join(lines[heads[-1]:])[:300]
    text = '\n'.join(lines).strip()
    return text[-300:] if text else '没有输出'


def run_once(script, timeout=45):
    exe = find_ego()
    if not exe:
        raise EgoMissing(MISSING)
    return _communicate(_launch(exe), script, timeout)


class Browser:
    """Runs driver.js operations for one collection run. Thread-safe cancel()."""

    def __init__(self, stop_event):
        self.exe = find_ego()
        if not self.exe:
            raise EgoMissing(MISSING)
        self.driver = DRIVER.read_text(encoding='utf-8')
        self.stop_event = stop_event
        self._lock = threading.Lock()
        self._proc = None

    def cancel(self):
        with self._lock:
            if self._proc is not None:
                _kill(self._proc)

    def call(self, op, timeout, **args):
        script = 'const input = ' + json.dumps(dict(op=op, **args)) + ';\n' + self.driver
        with self._lock:
            if self.stop_event.is_set():
                raise Cancelled()
            proc = self._proc = _launch(self.exe)
        try:
            output = _communicate(proc, script, timeout)
        finally:
            with self._lock:
                self._proc = None
        if self.stop_event.is_set():
            raise Cancelled()
        match = _RESULT.search(output)
        if match:
            return json.loads(base64.b64decode(match.group(1)).decode('utf-8'))
        if 'XHS_STOP_login' in output:
            raise Blocked('小红书要求登录。请点「打开 ego 登录页」扫码登录后，再重新开始。')
        if 'XHS_STOP_restriction' in output:
            raise Blocked('小红书出现了安全验证或访问限制。请在 ego lite 中手动完成验证，'
                          '休息一段时间并调大采集间隔后再开始。')
        if 'XHS_STOP_search_timeout' in output:
            raise BrowserError('搜索页 20 秒内没有加载出笔记')
        if op == 'note' and _UNAVAILABLE.search(output):
            raise NoteUnavailable('笔记无法打开')
        raise BrowserError(summarize(output))


# ---------------------------------------------------------------- readiness and login

def check_ready():
    """(ok, message): whether ego lite answers a trivial script."""
    try:
        output = run_once('console.log("EGO_" + "READY");', 45)
    except EgoError as exc:
        return False, str(exc)
    if 'EGO_READY' in output:
        return True, 'ego lite 可以正常使用'
    return False, 'ego lite 没有正常响应，请打开 ego lite 完成首次设置。详情：' + summarize(output)


LOGIN_SCRIPT = r'''
const t = await taskSpace("小红书登录检查");
const pages = await t.pages();
const p = pages.length ? t.page(pages[0].label) : await t.newPage();
await p.goto("https://www.xiaohongshu.com/explore");
await new Promise((r) => setTimeout(r, 1500));
const state = await p.evaluate(() => {
  if (location.hostname !== "www.xiaohongshu.com") return "unknown";
  const text = document.body.innerText;
  const visible = (e) => e && e.getClientRects().length;
  if (/安全验证|请完成验证/.test(text)) return "verify";
  if (/手机号登录|扫码登录|登录后查看/.test(text)) return "login";
  if ([...document.querySelectorAll('a[href*="/user/profile/"]')].some((e) => visible(e) && e.innerText.trim() === "我")) return "ok";
  if ([...document.querySelectorAll("button,a")].some((e) => visible(e) && e.innerText.trim() === "登录")) return "login";
  return "unknown";
});
console.log("LOGIN_STATE:" + state);
'''

LOGIN_TEXT = {
    'ok': '已登录',
    'login': '未登录：请点「打开 ego 登录页」，在页面中点「登录」，用小红书 App 扫码',
    'verify': '需要安全验证：请在 ego lite 的小红书页面中手动完成',
    'unknown': '无法确认，请在 ego lite 中查看小红书页面',
}


def login_status():
    """(code, text). Opens the explore page in a separate ego task space."""
    output = run_once(LOGIN_SCRIPT, 60)
    for line in output.splitlines():
        if 'LOGIN_STATE:' in line:
            code = line.split('LOGIN_STATE:', 1)[1].strip()
            if code in LOGIN_TEXT:
                return code, LOGIN_TEXT[code]
    raise BrowserError('无法读取 ego lite 页面，请确认 ego lite 已打开。详情：' + summarize(output))


def _windows_app():
    """ego lite's own window program; the installer location is not documented, so look around."""
    roots = []
    for var in ('LOCALAPPDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)'):
        base = os.getenv(var)
        if base:
            roots += [Path(base), Path(base) / 'Programs']
    for root in roots:
        try:
            folders = [f for f in root.glob('ego*') if f.is_dir()]
        except OSError:
            continue
        for folder in folders:
            for exe in sorted(folder.glob('*.exe')):
                name = exe.name.lower()
                if name.startswith('ego') and not any(w in name for w in ('browser', 'uninst', 'update', 'setup')):
                    return exe
    return None


def _windows_shortcut():
    for var in ('APPDATA', 'PROGRAMDATA'):
        base = os.getenv(var)
        if not base:
            continue
        menu = Path(base) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs'
        try:
            for link in menu.rglob('ego*.lnk'):
                return link
        except OSError:
            continue
    return None


def open_login_page():
    """Open Xiaohongshu in a visible ego lite window on this computer."""
    manual = '请手动打开 ego lite，访问 www.xiaohongshu.com，点「登录」后用小红书 App 扫码。'
    if IS_MAC:
        app = 'ego lite'
        for apps in (Path('/Applications'), Path.home() / 'Applications'):
            if (apps / 'ego lite.app').is_dir():
                app = str(apps / 'ego lite.app')
                break
        result = subprocess.run(['/usr/bin/open', '-a', app, EXPLORE_URL], capture_output=True, timeout=15)
        if result.returncode:
            raise EgoError('未能打开 ego lite。' + manual)
        return '已在 ego lite 中打开小红书。请点页面上的「登录」并用小红书 App 扫码，然后点「检查登录状态」。'
    if IS_WINDOWS:
        exe = _windows_app()
        if exe:
            subprocess.Popen([str(exe), EXPLORE_URL], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True,
                             creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
            return '已在 ego lite 中打开小红书。请点页面上的「登录」并用小红书 App 扫码，然后点「检查登录状态」。'
        link = _windows_shortcut()
        if link:
            os.startfile(str(link))  # noqa: S606 - the Start menu shortcut of ego lite
            return '已打开 ego lite。' + manual
    raise EgoError(manual)
