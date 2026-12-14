"""Entry point of the Windows exe (see xhs-collector.spec). The same as `python -m xhs_collector`.

Double-clicking the exe starts the web console in the background, like start.bat. When that
fails, the window stays open so the message can be read.
"""
import sys
import traceback

from xhs_collector.__main__ import main

if __name__ == '__main__':
    double_clicked = len(sys.argv) == 1
    try:
        code = main()
    except SystemExit as exc:
        if exc.code is None or isinstance(exc.code, int):
            code = exc.code or 0
        else:  # SystemExit('message'): print it the way Python would
            print(exc.code, file=sys.stderr)
            code = 1
    except Exception:  # noqa: BLE001 - show it instead of letting the window vanish
        traceback.print_exc()
        code = 1
    if code and double_clicked:
        try:
            input('按回车键关闭…')
        except (EOFError, KeyboardInterrupt):
            pass
    sys.exit(code)
