"""Local web console: settings, start/stop, live progress, scheduled starts, for every platform.

Listens on 0.0.0.0 by default so phones and other computers on the same network can open it.
There is no login: anyone on the network can control it. `--host 127.0.0.1` keeps it local.
The launcher normally runs it in the background (see __main__.start_background); /api/quit ends it.
"""
import ipaddress
import json
import os
import re
import signal
import socket
import socketserver
import sys
import threading
import time
import traceback
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__, ego, platforms, rest, system
from . import settings as config
from .collector import Collector
from .paths import IS_MAC, IS_WINDOWS
from .storage import StorageError, count_saved, open_store

STATIC = Path(__file__).resolve().parent / 'static'
DEFAULT_HOST = '0.0.0.0'
DEFAULT_PORT = 30144
PORT_TRIES = 10
MAX_BODY = 64 * 1024
LOOPBACK = ('127.0.0.1', 'localhost')
IMAGE_TYPES = {'.jpg': 'image/jpeg', '.png': 'image/png', '.gif': 'image/gif', '.webp': 'image/webp',
               '.avif': 'image/avif', '.heic': 'image/heic'}
CSP = ("default-src 'self'; img-src 'self' https: data:; style-src 'self' 'unsafe-inline'; "
       "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")


class UserError(Exception):
    """Shown to the user as is."""


def os_name():
    return 'mac' if IS_MAC else 'windows' if IS_WINDOWS else 'linux'


def launcher():
    """What the user double-clicks to start the program again, for the console's hints."""
    if getattr(sys, 'frozen', False):  # the Windows exe, under whatever name it was saved
        return Path(sys.executable).name
    return 'start.command' if IS_MAC else 'start.bat' if IS_WINDOWS else ''


def _site(data):
    """The platform a request is about (`platform` in its body)."""
    key = data.get('platform') if isinstance(data, dict) else None
    if key not in platforms.PLATFORMS:
        raise UserError('请选择要采集的平台')
    return platforms.PLATFORMS[key]


class App:
    """The console's state. Each platform has its own run; several may run at the same time."""

    def __init__(self, lan_urls=()):
        self.lock = threading.RLock()
        self.lan_urls = list(lan_urls)
        self.settings = config.load()
        self.collectors = {}        # platform key: its current or most recent run
        self.reaped = {}            # platform key: run_id of its last run whose end was handled
        self.edited_runs = {}       # platform key: run_id of its run during which settings were last saved
        self.jobs = {}
        self.notices = []           # scheduler messages, shown with the run log
        self.closing = False
        self.counts = {key: {'value': None, 'error': None, 'busy': False, 'storage': ''}
                       for key in platforms.ORDER}
        self.count_generations = dict.fromkeys(platforms.ORDER, 0)
        self.ego_cache = (0.0, None)
        self.on_quit = lambda: None  # serve() makes this stop the web server

    # ------------------------------------------------------------ status

    def running(self, key=None):
        """Whether the platform's run (any run without `key`) is going on."""
        if key is None:
            return any(self.running(name) for name in platforms.ORDER)
        collector = self.collectors.get(key)
        return collector is not None and collector.is_alive()

    def run_settings(self, key):
        return config.run_settings(self.settings, key)

    def restart_needed(self, key):
        """Settings saved during the platform's current run differ from the ones it started with.

        A run keeps the settings it started with, so the new ones take effect only on the next start.
        """
        with self.lock:
            collector = self.collectors.get(key)
            return (self.running(key) and self.edited_runs.get(key) == collector.run_id
                    and collector.settings != self.run_settings(key))

    def ego(self, fresh=False):
        checked, status = self.ego_cache
        if fresh or status is None or time.monotonic() - checked > 5:
            path = ego.find_ego()
            status = {'installed': bool(path), 'path': path or '', 'download_url': ego.DOWNLOAD_URL}
            self.ego_cache = (time.monotonic(), status)
        return status

    def _reap(self):
        for key, collector in self.collectors.items():
            if not collector.is_alive() and self.reaped.get(key) != collector.run_id:
                self.reaped[key] = collector.run_id
                self.refresh_count(keys=[key])

    def state(self):
        with self.lock:
            self._reap()
            jobs = [dict(job['view'], id=key) for key, job in self.jobs.items()]
            runs = {key: self.run_settings(key) for key in platforms.ORDER}
            return {
                'app': 'xhs-collector', 'version': __version__, 'os': os_name(),
                'launcher': launcher(),
                'now': time.time(), 'lan_urls': self.lan_urls, 'settings': self.settings,
                'platforms': [platforms.PLATFORMS[key].meta() for key in platforms.ORDER],
                'image_dirs': {key: str(config.image_folder(run)) for key, run in runs.items()},
                'limits': {'min_interval': config.MIN_INTERVAL, 'max_comments': config.MAX_COMMENTS},
                'rest': {key: rest.status(run) for key, run in runs.items()},
                'ego': self.ego(),
                'running': {key: self.running(key) for key in platforms.ORDER},
                'restart_needed': {key: self.restart_needed(key) for key in platforms.ORDER},
                'runs': {key: collector.snapshot() for key, collector in self.collectors.items()},
                'counts': {key: dict(count) for key, count in self.counts.items()},
                'jobs': sorted(jobs, key=lambda job: job['at']),
                'notices': list(self.notices),
            }

    def notice(self, text, level='info', key=None):
        """A scheduler message; `key` shows it with that platform's log only."""
        print(time.strftime('%H:%M:%S'), text, flush=True)
        with self.lock:
            self.notices.append({'t': time.time(), 'level': level, 'text': text, 'platform': key})
            del self.notices[:-20]

    def refresh_count(self, data=None, keys=None):
        """Count saved posts in the background; for MongoDB this also creates the collection."""
        keys = list(keys or platforms.ORDER)
        with self.lock:
            work_list = []
            for key in keys:
                self.count_generations[key] += 1
                self.counts[key]['busy'] = True
                work_list.append((key, self.count_generations[key], self.run_settings(key)))

        def work():
            for key, generation, run in work_list:
                value, error, label = None, None, ''
                try:
                    value, label = count_saved(run)
                except StorageError as exc:
                    error = str(exc)
                except Exception as exc:
                    error = '读取失败：' + str(exc)[:200]
                with self.lock:
                    if generation == self.count_generations[key]:
                        self.counts[key] = {'value': value, 'error': error, 'busy': False, 'storage': label}

        threading.Thread(target=work, name='count', daemon=True).start()
        return {}

    def thumbnail(self, key, post_id):
        collector = self.collectors.get(key)
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', post_id) or collector is None:
            return None
        file, root = collector.cover_file(post_id)
        if not file or not root:
            return None
        try:
            file, root = Path(file).resolve(), Path(root).resolve()
            if file.is_relative_to(root) and file.is_file():
                return file
        except OSError:
            pass
        return None

    # ------------------------------------------------------------ settings and runs

    def save_settings(self, data):
        """Save settings of the shape config.validate takes (shared ones plus `platforms`)."""
        with self.lock:
            new = config.validate(data, base=self.settings)
            try:
                config.save(new)
            except OSError as exc:
                raise UserError(f'设置保存失败：{exc}') from None
            storage_keys = ('storage', 'data_dir', 'mongo_uri', 'mongo_collection')
            changed = [key for key in platforms.ORDER
                       if any(config.run_settings(new, key)[name] != self.run_settings(key)[name]
                              for name in storage_keys) or self.counts[key]['value'] is None]
            self.settings = new
            for key in platforms.ORDER:
                if self.running(key):
                    self.edited_runs[key] = self.collectors[key].run_id
            restart = {key: self.restart_needed(key) for key in platforms.ORDER}
        if changed:
            self.refresh_count(keys=changed)
        return {'settings': new, 'restart_needed': restart}

    def start(self, data=None, origin='manual', snapshot=None):
        """Start a platform's run. From the console `data` holds `platform`, the settings to save
        first (`settings`) and `claim`; the scheduler passes the run settings as `snapshot`."""
        data = data or {}
        site = platforms.get(snapshot['platform']) if snapshot is not None else _site(data)
        # A run the user starts here may take the ego lite task space back from them: without asking
        # after we handed it over (login, verification), after asking if they took it over themselves.
        # Scheduled runs never do; they stop if the space is not ours.
        takeover = None
        if origin == 'manual':
            claim = bool(data.get('claim'))
            owner = ego.space_owner(site)
            if owner not in (None, 'agent', 'agentDelegatedToUser') and not claim:
                raise ego.NeedsClaim(ego.claim_question(site.collect_space))
            takeover = {'resume': True, 'claim': claim}
        with self.lock:
            if self.closing:
                raise UserError('控制台正在关闭')
            if self.running(site.key):
                raise UserError(site.say(f'{site.name}已有采集任务在运行'))
            if snapshot is None:
                if isinstance(data.get('settings'), dict):
                    self.save_settings(data['settings'])
                snapshot = self.run_settings(site.key)
            if config.missing_target(snapshot):
                raise UserError(config.missing_target(snapshot))
            if not self.ego(fresh=True)['installed']:
                raise UserError(ego.MISSING)
            self._reap()
            collector = Collector(dict(snapshot), origin=origin, takeover=takeover)
            collector.start()
            self.collectors[site.key] = collector
        return {}

    def stop(self, data=None):
        site = _site(data)
        with self.lock:
            if not self.running(site.key):
                raise UserError(site.say(f'{site.name}当前没有运行中的任务'))
            self.collectors[site.key].stop()
        return {}

    def test_storage(self, data):
        """Check a storage choice before saving it. MongoDB collections are created here."""
        site = _site(data)
        settings = config.validate(data.get('settings') or {}, base=self.settings)
        store = open_store(config.run_settings(settings, site.key), writable=False)
        try:
            return {'count': store.count(), 'storage': store.describe()}
        finally:
            store.close()

    def preview_queries(self, data):
        """What the edited settings would search for, for the console: nothing is saved."""
        site = _site(data)
        run = config.run_settings(config.validate(data.get('settings') or {}, base=self.settings), site.key)
        return {'queries': [site.query(keyword, run) for keyword in run['keywords']]}

    # ------------------------------------------------------------ scheduled starts

    def add_job(self, data):
        site = _site(data)
        at = data.get('at')
        now = time.time()
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not now + 5 < at < now + 366 * 86400:
            raise UserError('请选择将来的启动时间')
        snapshot = config.run_settings(config.validate(data.get('settings') or {}, base=self.settings), site.key)
        if config.missing_target(snapshot):
            raise UserError(config.missing_target(snapshot))
        with self.lock:
            if len(self.jobs) >= 50:
                raise UserError('定时任务最多 50 个')
            self.jobs[uuid.uuid4().hex[:12]] = {'at': float(at), 'settings': snapshot, 'view': {
                'at': float(at), 'platform': site.key, 'source': snapshot['source'], 'keywords': config.targets(snapshot),
                'max_notes': snapshot['max_notes'], 'duration_minutes': snapshot['duration_minutes'],
                'interval_seconds': snapshot['interval_seconds']}}
        return {}

    def cancel_job(self, data):
        with self.lock:
            self.jobs.pop(str(data.get('id')), None)
        return {}

    def scheduler(self):
        while not self.closing:
            time.sleep(1)
            with self.lock:
                if self.closing:
                    return
                self._reap()
                due = sorted((job['at'], key) for key, job in self.jobs.items() if job['at'] <= time.time())
                for _, key in due:
                    job = self.jobs.pop(key)
                    site = platforms.get(job['settings']['platform'])
                    try:
                        self.start(snapshot=job['settings'], origin='schedule')
                        self.notice(site.say(f'{site.name}定时任务已开始：') + '、'.join(config.targets(job['settings'])),
                                    key=site.key)
                    except UserError as exc:
                        self.notice(site.say(f'{site.name}定时任务未启动：') + str(exc), 'warn', key=site.key)

    # ------------------------------------------------------------ ego lite

    def ego_check(self, data):
        status = dict(self.ego(fresh=True))
        if status['installed']:
            status['ready'], status['message'] = ego.check_ready()
        return {'ego': status}

    def ego_open(self, data):
        return {'message': ego.open_login_page(_site(data), claim=bool(data.get('claim')))}

    def ego_login(self, data):
        site = _site(data)
        if self.running(site.key):
            raise UserError(site.say(f'{site.name}采集进行中，为避免打扰采集页面，暂不检查登录状态'))
        # The automatic check when the console opens must not take the login page from the user.
        code, text = ego.login_status(site, resume=not data.get('silent'), claim=bool(data.get('claim')))
        return {'login': code, 'message': text}

    # ------------------------------------------------------------ folders

    @staticmethod
    def _path(data):
        value = data.get('path')
        if not isinstance(value, str) or not value.strip():
            raise UserError('没有填写路径')
        path = Path(value.strip()).expanduser()
        if not path.is_absolute():
            raise UserError('请填写完整路径')
        return path

    def folder_open(self, data):
        path = self._path(data)
        if not path.is_dir():
            raise UserError('文件夹还不存在，开始采集后会自动创建')
        system.open_folder(path)
        return {}

    def folder_pick(self, data):
        start = data.get('path') if isinstance(data.get('path'), str) else ''
        try:
            return {'path': system.pick_folder(start)}
        except OSError as exc:
            raise UserError(str(exc)) from None

    def shutdown(self):
        with self.lock:
            self.closing = True
            self.jobs.clear()
            running = [collector for key, collector in self.collectors.items() if self.running(key)]
        if running:
            print('正在停止采集…', flush=True)
            for collector in running:
                collector.stop()
            deadline = time.monotonic() + 20
            for collector in running:
                collector.join(max(0.1, deadline - time.monotonic()))

    def quit(self, data=None):
        """Exit the program. It runs in the background, so this replaces closing its window.

        Answers once the runs have stopped, so the caller knows the collecting is over.
        """
        print(time.strftime('%H:%M:%S'), '收到退出请求', flush=True)
        self.shutdown()
        self.on_quit()
        return {}


class Handler(BaseHTTPRequestHandler):
    server_version = 'xhs-collector'
    routes = {
        '/api/settings': 'save_settings', '/api/start': 'start', '/api/stop': 'stop',
        '/api/count': 'refresh_count', '/api/storage/test': 'test_storage',
        '/api/preview': 'preview_queries',
        '/api/schedule/add': 'add_job', '/api/schedule/cancel': 'cancel_job',
        '/api/ego/check': 'ego_check', '/api/ego/open': 'ego_open', '/api/ego/login': 'ego_login',
        '/api/folder/open': 'folder_open', '/api/folder/pick': 'folder_pick', '/api/quit': 'quit',
    }
    # These act on the screen of the computer running the console; a remote visitor would never see them.
    local_only = {'folder_open', 'folder_pick'}

    def log_message(self, *args):
        pass

    def _send(self, code, body, content_type, extra=()):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value, code=200):
        body = json.dumps(value, ensure_ascii=False).encode('utf-8')
        self._send(code, body, 'application/json; charset=utf-8')

    def _host_ok(self):
        """Refuse host names a web page could point at this computer (DNS rebinding).

        A hostile site can make its own domain resolve to this computer, but the browser then
        sends that domain as Host. IP addresses, .local names and this computer's own name
        cannot belong to such a site, so on the LAN those are allowed.
        """
        host = (self.headers.get('Host') or '').lower()
        if host.endswith(']') or ':' not in host:
            name, port = host, '80'
        else:
            name, _, port = host.rpartition(':')
        if not name or port != str(self.server.server_port):
            return False
        name = name.strip('[]')
        if name in LOOPBACK:
            return True
        if self.server.loopback:
            return False
        if name.endswith('.local') or name in self.server.host_names:
            return True
        try:
            ipaddress.ip_address(name)
        except ValueError:
            return False
        return True

    def _client_local(self):
        try:
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            return False

    def _refuse(self):
        return self._json({'error': '拒绝访问：请用 IP 地址（如 http://192.168.1.20:端口）或本机名称打开控制台'}, 403)

    def do_GET(self):
        if not self._host_ok():
            return self._refuse()
        path = urlsplit(self.path).path
        app = self.server.app
        if path in ('/', '/index.html'):
            return self._send(200, (STATIC / 'index.html').read_bytes(), 'text/html; charset=utf-8',
                              [('Content-Security-Policy', CSP), ('X-Frame-Options', 'DENY')])
        if path == '/api/ping':
            return self._json({'app': 'xhs-collector', 'version': __version__})
        if path == '/api/state':
            return self._json(app.state())
        if path.startswith('/api/thumb/'):
            key, _, post_id = path[len('/api/thumb/'):].partition('/')
            file = app.thumbnail(key, post_id)
            if file is not None:
                kind = IMAGE_TYPES.get(file.suffix.lower(), 'application/octet-stream')
                return self._send(200, file.read_bytes(), kind)
        return self._json({'error': '未找到'}, 404)

    def do_POST(self):
        # A page from another site cannot forge the Origin header of a browser request.
        if not self._host_ok():
            return self._refuse()
        if self.headers.get('Origin') != 'http://' + (self.headers.get('Host') or ''):
            return self._json({'error': '拒绝访问'}, 403)
        name = self.routes.get(urlsplit(self.path).path)
        if name is None:
            return self._json({'error': '未找到'}, 404)
        if name in self.local_only and not self._client_local():
            return self._json({'error': '只能在运行本程序的电脑上操作，其他设备上请直接填写路径'}, 400)
        try:
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 <= length <= MAX_BODY:
                raise UserError('请求过大')
            data = json.loads(self.rfile.read(length) or b'{}')
            if not isinstance(data, dict):
                raise UserError('请求格式无效')
            result = getattr(self.server.app, name)(data)
        except ego.NeedsClaim as exc:  # the console asks the user, then repeats with claim: true
            return self._json({'error': str(exc), 'claim': True}, 409)
        except (UserError, config.SettingsError, StorageError, ego.EgoError) as exc:
            return self._json({'error': str(exc)}, 400)
        except ValueError:
            return self._json({'error': '请求格式无效'}, 400)
        except Exception as exc:
            traceback.print_exc()
            return self._json({'error': f'内部错误：{exc}'}, 500)
        self._json(result or {})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second process take the same port; never set it there.
    allow_reuse_address = not IS_WINDOWS

    def server_bind(self):
        # HTTPServer.server_bind does a reverse DNS lookup that can stall for seconds; skip it.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name, self.server_port = host, port


_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _ping(port):
    """The ping answer of our own console on this port, or None."""
    try:
        with _LOCAL.open(f'http://127.0.0.1:{port}/api/ping', timeout=2) as response:
            answer = json.loads(response.read())
    except Exception:
        return None
    return answer if isinstance(answer, dict) and answer.get('app') == 'xhs-collector' else None


def find_console(port=DEFAULT_PORT):
    """Port of our console running on this computer, or None.

    serve() takes the first free port from `port` on, so the search ends at the first free one.
    """
    for candidate in range(port, port + PORT_TRIES):
        if _ping(candidate):
            return candidate
        with socket.socket() as probe:
            try:
                probe.bind(('127.0.0.1', candidate))
            except OSError:
                continue  # another program has it
        return None
    return None


def running_version(port):
    """Version of our console on this port, or None when it does not answer."""
    answer = _ping(port)
    return answer.get('version', '') if answer else None


def quit_console(port):
    """Ask our console on this port to exit. Returns once its run, if any, has stopped."""
    origin = f'http://127.0.0.1:{port}'
    request = urllib.request.Request(origin + '/api/quit', data=b'{}', method='POST', headers={
        'Content-Type': 'application/json', 'Origin': origin})
    with _LOCAL.open(request, timeout=60) as response:
        response.read()


def banner(url, lan_urls, loopback):
    """Where to open the console. Printed by the console itself, or by the launcher that started it."""
    lines = [f'控制台：{url}']
    if not loopback:
        where = '：' + ' 或 '.join(lan_urls) if lan_urls else ''
        lines.append(f'同一网络的手机、电脑也可以打开{where}')
        lines.append('控制台没有密码，请只在家里、公司等可信的网络中使用。只允许本机访问：加参数 --host 127.0.0.1')
    return lines


def _report_ready(path, info):
    """Tell the launcher that started this console where to find it (see __main__.start_background)."""
    if not path:
        return
    path = Path(path)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(info, ensure_ascii=False), encoding='utf-8')
    os.replace(temp, path)


def _host_names():
    """This computer's own name as other devices may type it, e.g. `my-macbook` or `desktop-ab12cd`."""
    name = socket.gethostname().lower().rstrip('.')
    return {name, name.split('.')[0]} - {''}


def serve(host=DEFAULT_HOST, port=DEFAULT_PORT, open_browser=True, ready_file=None):
    """Run the console in this process until /api/quit, Ctrl+C or SIGTERM.

    ready_file: set by the launcher that started this process in the background. Where the console
    is (or that one was already running) is written there, and the terminal hints are left out.
    """
    loopback = host in LOOPBACK
    server, error = None, None
    for candidate in range(port, port + PORT_TRIES):
        # Ask first: on macOS a wildcard bind can succeed beside a console bound to 127.0.0.1.
        running = _ping(candidate)
        if running:
            url = f'http://127.0.0.1:{candidate}/'
            print(f'控制台已经在运行：{url}', flush=True)
            _report_ready(ready_file, {'url': url, 'existing': True, 'version': running.get('version', '')})
            if open_browser:
                webbrowser.open(url)
            return
        try:
            server = Server((host, candidate), Handler)
            break
        except OSError as exc:
            error = exc
    if server is None:
        raise SystemExit(f'无法使用端口 {port}～{port + PORT_TRIES - 1}（{error}）。可以用 --port 指定其他端口。')

    if loopback:
        addresses = []
    else:
        addresses = system.lan_addresses() if host in ('', '0.0.0.0') else [host]
    lan_urls = [f'http://{address}:{server.server_port}/' for address in addresses]
    app = App(lan_urls=lan_urls)
    server.app = app
    server.loopback = loopback
    server.host_names = _host_names()
    url = f'http://127.0.0.1:{server.server_port}/'
    print(f'小红书采集器 v{__version__}', flush=True)
    for line in banner(url, lan_urls, loopback):
        print(line, flush=True)
    if ready_file is None:
        print('保持这个窗口打开；关闭窗口或按 Ctrl+C 会停止采集。', flush=True)
    # A moment later, so the answer to /api/quit goes out before the process ends.
    app.on_quit = lambda: threading.Timer(0.5, server.shutdown).start()
    app.refresh_count()
    threading.Thread(target=app.scheduler, name='scheduler', daemon=True).start()
    if open_browser:
        threading.Timer(0.8, webbrowser.open, args=(url,)).start()
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    # The socket already listens, so requests from here on wait for serve_forever instead of failing.
    _report_ready(ready_file, {'url': url, 'lan_urls': lan_urls, 'loopback': loopback, 'version': __version__})
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print('\n正在退出…', flush=True)
    finally:
        app.shutdown()
        server.server_close()
        print(time.strftime('%H:%M:%S'), '控制台已退出', flush=True)
