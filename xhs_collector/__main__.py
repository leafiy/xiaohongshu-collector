"""Command line entry: `python -m xhs_collector [web|check|run|stop]`. The launchers call this."""
import argparse
import importlib.util
import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .paths import IS_WINDOWS, app_dir

ROOT = Path(__file__).resolve().parent.parent
LOG_LIMIT = 5 * 1024 * 1024
READY_TIMEOUT = 60
# The Windows exe built with PyInstaller (packaging/): Python and the dependencies are inside it.
FROZEN = getattr(sys, 'frozen', False)


def _console_safe(**options):
    # Note titles may hold emoji; a console in a legacy code page must not crash on them.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors='replace', **options)
        except (AttributeError, ValueError):
            pass


def check():
    from . import ego, platforms, settings
    from .storage import StorageError, count_saved

    ok = True
    print(f'xhs-collector {__version__} · Python {platform.python_version()} · {platform.system()} {platform.machine()}')
    for module in ('certifi', 'pymongo'):
        found = importlib.util.find_spec(module) is not None
        ok &= found
        print(f'[{"通过" if found else "缺少"}] 依赖 {module}')
    path = ego.find_ego()
    if path:
        print(f'[通过] 找到 ego-browser：{path}')
        ready, message = ego.check_ready()
        ok &= ready
        print(f'[{"通过" if ready else "问题"}] {message}')
    else:
        ok = False
        print(f'[问题] {ego.MISSING}')
    current = settings.load()
    for key in platforms.ORDER:
        site = platforms.PLATFORMS[key]
        try:
            count, label = count_saved(settings.run_settings(current, key))
            print(f'[通过] {site.say(site.name + "数据存储")}：{label}，已有 {count} 条{site.item}')
        except StorageError as exc:
            ok = False
            print(f'[问题] {site.say(site.name + "数据存储")}：{exc}')
    print('环境检查通过。' if ok else '请按上面的提示处理后再试。')
    return 0 if ok else 1


def run_in_terminal(args):
    from . import ego, platforms, settings
    from .collector import Collector
    from .platforms.base import minutes_text

    site = platforms.get(args.platform)
    overrides = {}
    if args.keyword:
        overrides.update(source='keywords', keywords=args.keyword)
    if args.author:
        if not site.author_source:
            print(site.say(f'{site.name}不支持按作者采集。'))
            return 2
        overrides.update(source='authors', authors=args.author)
    for key, value in (('max_notes', args.max), ('duration_minutes', args.minutes),
                       ('interval_seconds', args.interval)):
        if value is not None:
            overrides[key] = value
    try:
        saved = settings.validate({'platforms': {site.key: overrides}}, base=settings.load())
    except settings.SettingsError as exc:
        print(exc)
        return 2
    current = settings.run_settings(saved, site.key)
    if settings.missing_target(current):
        print(settings.missing_target(current) + ('：用 -a 指定' if settings.by_author(current) else '：用 -k 指定')
              + '，或先在网页控制台保存。')
        return 2
    if not ego.find_ego():
        print(ego.MISSING)
        return 1
    if current['interval_seconds'] < site.safe_interval:
        print(site.say(f'注意：采集间隔 {current["interval_seconds"]} 秒，低于 {minutes_text(site.safe_interval)}，'
                       f'可能触发{site.name}风控。'))
    print(site.say(f'开始采集{site.name}：') + '、'.join(settings.targets(current)) + '。按 Ctrl+C 停止。', flush=True)
    collector = Collector(current, origin='terminal')
    collector.start()
    try:
        while collector.is_alive():
            collector.join(0.5)
    except KeyboardInterrupt:
        print('\n正在停止…', flush=True)
        collector.stop()
        collector.join(30)
    return 1 if collector.snapshot()['result_level'] == 'error' else 0


def _spawn_detached(command, env, log):
    """Start a process that keeps running after this terminal closes."""
    options = {'stdin': subprocess.DEVNULL, 'stdout': log, 'stderr': subprocess.STDOUT, 'env': env}
    if not IS_WINDOWS:
        # A session of its own: closing the terminal (or an SSH connection) hangs up only its own session.
        return subprocess.Popen(command, start_new_session=True, **options)
    # A hidden console of its own: closing the window ends only the processes attached to that window,
    # and the console programs the collector starts (ego-browser) inherit the hidden one instead of
    # opening windows.
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        # Also leave the terminal's job object, if any: some terminals end the whole job when they close.
        return subprocess.Popen(command, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
    except OSError:  # the job does not allow leaving it
        return subprocess.Popen(command, creationflags=flags, **options)


def _trim(log):
    """Start a new log once it grows large, keeping the previous one."""
    try:
        if log.stat().st_size > LOG_LIMIT:
            os.replace(log, log.with_name(log.name + '.old'))
    except OSError:
        pass


def _launch_console(args):
    """Start the console process; return what it reported once it is up, or None if it failed.

    The console process writes where it listens to a file only this launch knows (`--ready-file`).
    Its own output goes to console.log in the program folder.
    """
    home = app_dir()
    home.mkdir(parents=True, exist_ok=True)
    log = home / 'console.log'
    ready = home / f'starting-{os.getpid()}.json'
    _trim(log)
    options = ['web', '--foreground', '--no-browser', '--host', args.host, '--port', str(args.port),
               '--ready-file', str(ready)]
    env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1')
    if FROZEN:
        # The exe starts itself again. Without this the new process would share the files this one
        # unpacked, which are deleted as soon as this one exits.
        command = [sys.executable, *options]
        env['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
    else:
        command = [sys.executable, '-m', 'xhs_collector', *options]
        env['PYTHONPATH'] = os.pathsep.join(filter(None, [str(ROOT), os.getenv('PYTHONPATH')]))
    with open(log, 'ab') as out:
        out.write(f'\n===== {time.strftime("%Y-%m-%d %H:%M:%S")} =====\n'.encode('utf-8'))
        out.flush()
        offset = out.tell()
        child = _spawn_detached(command, env, out)

    deadline = time.monotonic() + READY_TIMEOUT
    try:
        while True:
            exited = child.poll() is not None  # checked before the file: it may write the file, then exit
            if ready.exists():
                info = json.loads(ready.read_text(encoding='utf-8'))
                break
            if exited or time.monotonic() > deadline:
                with open(log, 'rb') as file:
                    file.seek(offset)
                    output = file.read().decode('utf-8', 'replace').strip()
                if output:
                    print(output)
                print(('控制台没有启动成功。' if exited else f'控制台 {READY_TIMEOUT} 秒内没有启动。')
                      + f'运行记录：{log}', flush=True)
                return None
            time.sleep(0.2)
    finally:
        try:
            ready.unlink()
        except OSError:
            pass
    return info


def start_background(args):
    """Start the web console in a background process that outlives this terminal; return once it is up."""
    import webbrowser

    from .web import banner, find_console, running_version

    port = find_console(args.port)
    if port is None:
        info = _launch_console(args)
        if info is None:
            return 1
    else:
        # Ask the running console instead of starting a process that would only find it: the
        # running one keeps console.log open, and on Windows a second writer garbles the file.
        info = {'url': f'http://127.0.0.1:{port}/', 'existing': True, 'version': running_version(port) or ''}

    url = info['url']
    other_version = info.get('existing') and info.get('version') != __version__
    if info.get('existing'):
        print(f'控制台已经在运行：{url}')
        if other_version:
            print(f'正在运行的是 v{info.get("version")}，这里是 v{__version__}。'
                  '要换成这个版本：先在控制台右上角点「退出程序」，再重新启动。')
    else:
        print(f'小红书采集器 v{__version__} 已在后台运行。')
        for line in banner(url, info['lan_urls'], info['loopback']):
            print(line)
        print('现在可以关闭这个窗口，采集会继续。要彻底退出，在控制台右上角点「退出程序」。')
    sys.stdout.flush()
    if not args.no_browser:
        webbrowser.open(url)
    # Not an error, but the launchers keep their window open on a non-zero code so this can be read.
    return 1 if other_version else 0


def stop(args):
    from .web import find_console, quit_console

    port = find_console(args.port)
    if port is None:
        print('没有在运行的控制台。')
        return 0
    print('正在退出控制台（正在采集的话会先停下）…', flush=True)
    try:
        quit_console(port)
    except OSError as exc:
        print(f'退出失败：{exc}')
        return 1
    print('已退出。')
    return 0


def main(argv=None):
    _console_safe()
    from .platforms import ORDER as PLATFORM_KEYS
    from .web import DEFAULT_HOST, DEFAULT_PORT

    port_option = argparse.ArgumentParser(add_help=False)
    port_option.add_argument('--port', type=int, default=DEFAULT_PORT, help=f'端口，默认 {DEFAULT_PORT}')
    web_options = argparse.ArgumentParser(add_help=False, parents=[port_option])
    web_options.add_argument('--host', default=DEFAULT_HOST,
                             help=f'监听地址，默认 {DEFAULT_HOST}：同一网络的设备都能打开（没有密码）。只允许本机访问用 127.0.0.1')
    web_options.add_argument('--no-browser', action='store_true', help='启动后不自动打开浏览器')
    web_options.add_argument('--foreground', action='store_true',
                             help='在当前终端里运行控制台，不转到后台：关闭终端或按 Ctrl+C 就会退出')
    web_options.add_argument('--ready-file', help=argparse.SUPPRESS)  # set by start_background

    parser = argparse.ArgumentParser(
        prog='xhs-collector', parents=[web_options],
        description='小红书采集器（小红书、微博、Instagram、X）。不带命令时在后台启动网页控制台，关闭终端后继续运行。')
    parser.add_argument('--version', action='version', version=f'xhs-collector {__version__}')
    commands = parser.add_subparsers(dest='command', metavar='命令')
    commands.add_parser('web', parents=[web_options], help='在后台启动网页控制台（默认）')
    commands.add_parser('stop', parents=[port_option], help='退出在后台运行的控制台，正在采集的话先停下')
    commands.add_parser('check', help='检查 Python 依赖、ego lite 和数据存储')
    terminal = commands.add_parser('run', help='不开网页，按已保存的设置直接在终端采集（关闭终端会停止）')
    terminal.add_argument('-p', '--platform', choices=PLATFORM_KEYS, default='xhs',
                          help='采集哪个平台：xhs 小红书（默认）、weibo 微博、instagram、x')
    chosen = terminal.add_mutually_exclusive_group()
    chosen.add_argument('-a', '--author', action='append',
                        help='只采这位作者的笔记：作者 ID 或主页网址（网址要加引号），可重复多次，仅小红书')
    chosen.add_argument('-k', '--keyword', action='append', help='关键词，可重复多次；不填则用已保存的关键词')
    terminal.add_argument('--max', type=int, help='最多采集多少条（0 不限）')
    terminal.add_argument('--minutes', type=int, help='最长运行多少分钟（0 不限）')
    terminal.add_argument('--interval', type=int, help='每条（微博和 X 为每页）间隔秒数')
    args = parser.parse_args(argv)

    if args.command == 'check':
        return check()
    if args.command == 'run':
        return run_in_terminal(args)
    if args.command == 'stop':
        return stop(args)
    if not args.foreground:
        return start_background(args)
    if args.ready_file:
        # Started by start_background: the output goes to console.log. The exe may not read the
        # PYTHONIOENCODING and PYTHONUNBUFFERED it was given, so set both here as well.
        _console_safe(encoding='utf-8', line_buffering=True)
    from .web import serve
    serve(args.host, args.port, not args.no_browser, ready_file=args.ready_file)
    return 0


if __name__ == '__main__':
    sys.exit(main())
