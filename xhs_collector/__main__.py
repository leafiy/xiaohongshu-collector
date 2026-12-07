"""Command line entry: `python -m xhs_collector [web|check|run]`. The launchers call this."""
import argparse
import importlib.util
import platform
import sys

from . import __version__


def _console_safe():
    # Note titles may hold emoji; a console in a legacy code page must not crash on them.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors='replace')
        except (AttributeError, ValueError):
            pass


def check():
    from . import ego, settings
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
    try:
        count, label = count_saved(current)
        print(f'[通过] 数据存储：{label}，已有 {count} 条笔记')
    except StorageError as exc:
        ok = False
        print(f'[问题] 数据存储：{exc}')
    print('环境检查通过。' if ok else '请按上面的提示处理后再试。')
    return 0 if ok else 1


def run_in_terminal(args):
    from . import ego, settings
    from .collector import Collector

    overrides = {}
    if args.keyword:
        overrides['keywords'] = args.keyword
    for key, value in (('max_notes', args.max), ('duration_minutes', args.minutes),
                       ('interval_seconds', args.interval)):
        if value is not None:
            overrides[key] = value
    try:
        current = settings.validate(overrides, base=settings.load())
    except settings.SettingsError as exc:
        print(exc)
        return 2
    if not current['keywords']:
        print('请用 -k 指定关键词，或先在网页控制台保存关键词。')
        return 2
    if not ego.find_ego():
        print(ego.MISSING)
        return 1
    if current['interval_seconds'] < settings.SAFE_INTERVAL:
        print(f'注意：采集间隔 {current["interval_seconds"]} 秒，低于 1 分钟，可能触发小红书风控。')
    print('开始采集：' + '、'.join(current['keywords']) + '。按 Ctrl+C 停止。', flush=True)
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


def main(argv=None):
    _console_safe()
    from .web import DEFAULT_HOST, DEFAULT_PORT

    web_options = argparse.ArgumentParser(add_help=False)
    web_options.add_argument('--host', default=DEFAULT_HOST,
                             help=f'监听地址，默认 {DEFAULT_HOST}：同一网络的设备都能打开（没有密码）。只允许本机访问用 127.0.0.1')
    web_options.add_argument('--port', type=int, default=DEFAULT_PORT, help=f'端口，默认 {DEFAULT_PORT}')
    web_options.add_argument('--no-browser', action='store_true', help='启动后不自动打开浏览器')

    parser = argparse.ArgumentParser(prog='xhs-collector', parents=[web_options],
                                     description='小红书笔记采集器。不带命令时启动网页控制台。')
    parser.add_argument('--version', action='version', version=f'xhs-collector {__version__}')
    commands = parser.add_subparsers(dest='command', metavar='命令')
    commands.add_parser('web', parents=[web_options], help='启动网页控制台（默认）')
    commands.add_parser('check', help='检查 Python 依赖、ego lite 和数据存储')
    terminal = commands.add_parser('run', help='不开网页，按已保存的设置直接在终端采集')
    terminal.add_argument('-k', '--keyword', action='append', help='关键词，可重复多次；不填则用已保存的关键词')
    terminal.add_argument('--max', type=int, help='最多采集多少条（0 不限）')
    terminal.add_argument('--minutes', type=int, help='最长运行多少分钟（0 不限）')
    terminal.add_argument('--interval', type=int, help='每条间隔秒数')
    args = parser.parse_args(argv)

    if args.command == 'check':
        return check()
    if args.command == 'run':
        return run_in_terminal(args)
    from .web import serve
    serve(args.host, args.port, not args.no_browser)
    return 0


if __name__ == '__main__':
    sys.exit(main())
