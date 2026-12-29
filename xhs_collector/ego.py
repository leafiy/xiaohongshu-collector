"""ego lite integration: find the `ego-browser` command and run page scripts through it.

The user installs ego lite (https://lite.ego.app/download); this module only detects it.
ego lite's onboarding puts `ego-browser` on the PATH (on macOS usually ~/.local/bin).
Each platform has its own page script and its own task spaces (see platforms/), so runs on
different platforms do not get in each other's way.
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
DRIVERS = Path(__file__).resolve().parent / 'drivers'
MISSING = '未检测到 ego lite。请先从 https://lite.ego.app/download 下载安装，打开一次完成首次设置，再回来开始采集。'

_RESULT = re.compile(r'XHS_RESULT:([A-Za-z0-9+/=]+)')
_UNAVAILABLE = re.compile(r'(?m)Error: NOTE_UNAVAILABLE\s*$')
_SEARCH_TIMEOUT = re.compile(r'XHS_STOP_search_timeout\|(.*)')


class EgoError(Exception):
    """An ego lite problem. The message is shown to the user as is."""


class EgoMissing(EgoError):
    pass


class Blocked(EgoError):
    """The site asks to log in or shows a verification page. Collecting must stop."""


class NotInControl(EgoError):
    """ego lite lists the task space as the user's, or as handed to the user. Leave it alone."""


class NeedsClaim(EgoError):
    """The user took over a task space they asked us to use. Ask them before taking it back."""


class BrowserError(EgoError):
    """A page script failed or timed out. Worth retrying a few times."""


class NoteUnavailable(EgoError):
    """The post is deleted, private or otherwise not shown."""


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


def driver(platform):
    """The page script for a platform: the shared part, the site's operations, the dispatch."""
    return '\n'.join((DRIVERS / name).read_text(encoding='utf-8')
                     for name in ('common.js', platform.driver, 'run.js'))


def _script(op, args, platform, source=None):
    return ('const input = ' + json.dumps(dict(op=op, **args)) + ';\n'
            + (source or driver(platform)))


def claim_question(space):
    return (f'ego lite 中的「{space}」任务空间现在由你控制（你在其中打开过页面或接管过它）。\n\n'
            '要让本程序收回它继续使用吗？你自己打开的标签页会保留。')


def _outcome(op, output, args, platform):
    """The value a page script operation printed, or the matching exception."""
    match = _RESULT.search(output)
    if match:
        return json.loads(base64.b64decode(match.group(1)).decode('utf-8'))
    space = args.get('space') or platform.collect_space
    next_step = '点「检查登录状态」' if space == platform.login_space else '点「开始采集」'
    if 'XHS_STOP_user_owned' in output:
        if args.get('resume') and not args.get('claim'):
            raise NeedsClaim(claim_question(space))
        raise NotInControl(f'ego lite 中的「{space}」任务空间现在由你控制，本程序没有动它。'
                           f'处理好后回到控制台{next_step}，确认后收回。')
    if 'XHS_STOP_handed_off' in output:
        raise NotInControl(f'ego lite 中的「{space}」任务空间已交给你处理（登录或验证），本程序没有动它。'
                           f'处理好后回到控制台{next_step}即可继续。')
    if 'XHS_STOP_login' in output:
        raise Blocked(platform.blocked_login)
    if 'XHS_STOP_restriction' in output:
        raise Blocked(platform.blocked_restriction)
    match = _SEARCH_TIMEOUT.search(output)
    if match:
        page = '作者主页' if op == 'author_notes' else '搜索页'
        raise BrowserError(f'{page} {platform.search_wait} 秒内没有加载出{platform.item}，页面显示：'
                          + match.group(1).strip()[:120])
    if op == 'note' and _UNAVAILABLE.search(output):
        raise NoteUnavailable(f'{platform.item}无法打开')
    raise BrowserError(summarize(output))


def space_owner(platform):
    """Who controls the platform's collector task space in ego lite ('agent',
    'agentDelegatedToUser', 'user', ...), or None while it does not exist."""
    args = {'space': platform.collect_space}
    entry = _outcome('space', run_once(_script('space', args, platform), 45), args, platform)
    return entry.get('ownership') if isinstance(entry, dict) else None


class Browser:
    """Runs page script operations for one collection run. Thread-safe cancel()."""

    def __init__(self, stop_event, takeover, platform):
        self.exe = find_ego()
        if not self.exe:
            raise EgoMissing(MISSING)
        self.platform = platform
        self.driver = driver(platform)
        self.stop_event = stop_event
        # resume / claim for the first call only, when the user started the run in the console;
        # later calls stop if the user takes the space over while the run is going.
        self.takeover = dict(takeover or {})
        self._lock = threading.Lock()
        self._proc = None

    def cancel(self):
        with self._lock:
            if self._proc is not None:
                _kill(self._proc)

    def call(self, op, timeout, **args):
        args = dict(self.takeover, space=self.platform.collect_space, **args)
        self.takeover = {}
        script = _script(op, args, self.platform, self.driver)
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
        return _outcome(op, output, args, self.platform)

    def hand_off(self):
        """Give the collector's task space to the user to deal with the page there. True if done."""
        try:
            self.call('handoff', 30)
        except (EgoError, Cancelled):
            return False
        return True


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


def _login_call(platform, op, resume, claim):
    args = {'space': platform.login_space, 'resume': resume, 'claim': claim}
    try:
        return _outcome(op, run_once(_script(op, args, platform), 75), args, platform)
    except BrowserError as exc:
        raise BrowserError(f'无法读取 ego lite 页面，请确认 ego lite 已打开。详情：{exc}') from None


def login_status(platform, resume=True, claim=False):
    """(code, text) read from the site's home page in its login task space. When the user has to
    act, the space is handed to them. `resume` takes it back first; pass it only for a user's click."""
    try:
        code = _login_call(platform, 'login', resume, claim)
    except NotInControl as exc:
        return 'unknown', str(exc)
    if code in platform.login_texts:
        return code, platform.login_texts[code]
    raise BrowserError(platform.say(f'无法读取{platform.name}登录状态，请在 ego lite 中查看{platform.name}页面'))


def open_login_page(platform, claim=False):
    """Open the site in its login task space and hand that space to the user.

    The page is opened through ego lite's script interface on purpose: opening a URL in the app
    puts the tab into whichever window is in front, which may be the collector's own task space,
    and ego lite then counts that space as the user's."""
    _login_call(platform, 'login_open', True, claim)
    if IS_MAC:  # bring ego lite to the front; on Windows starting it again would open a new window
        app = next((str(apps / 'ego lite.app') for apps in (Path('/Applications'), Path.home() / 'Applications')
                    if (apps / 'ego lite.app').is_dir()), 'ego lite')
        try:
            subprocess.run(['/usr/bin/open', '-a', app], capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass
    return platform.say(f'已在 ego lite 的「{platform.login_space}」中打开{platform.name}并交给你操作。'
                        f'{platform.login_steps}然后回到这里点「检查登录状态」。')
