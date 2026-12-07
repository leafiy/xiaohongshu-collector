#!/bin/bash
# macOS：双击启动（或在终端运行 ./start.command）。控制台在后台运行，关闭终端也不会停。
# 参数会传给程序，例如 ./start.command check；./start.command stop 退出后台的控制台
cd "$(dirname "$0")" || exit 1
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

for candidate in "${XHS_PYTHON:-}" python3.13 python3.12 python3.11 python3.10 python3; do
  [ -n "$candidate" ] || continue
  if command -v "$candidate" >/dev/null 2>&1 &&
     "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; then
    exec "$candidate" bootstrap.py "$@"
  fi
done

echo "没有找到 Python 3.9 或更新版本。"
if command -v brew >/dev/null 2>&1; then
  echo "可以在终端执行：brew install python"
else
  echo "请从 https://www.python.org/downloads/macos/ 下载安装，或在终端执行：xcode-select --install"
fi
echo "安装完成后，重新打开 start.command。"
read -r -p "按回车键关闭…" _
exit 1
