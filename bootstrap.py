"""Prepare a private Python environment, then start xhs-collector.

start.command (macOS) and start.bat (Windows) run this with the system Python.
Standard library only, so it works on a fresh Python install. Arguments are passed on,
e.g. `start.command check` or `start.bat run -k 成都美食`.
"""
import hashlib
import os
import subprocess
import sys
import venv
from pathlib import Path

if sys.version_info < (3, 9):
    sys.exit('需要 Python 3.9 或更新版本。')

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from xhs_collector.paths import IS_WINDOWS, app_dir  # noqa: E402

MIRROR = 'https://pypi.tuna.tsinghua.edu.cn/simple'


def install(python, requirements):
    print('正在安装依赖（只在首次或升级后进行）…', flush=True)
    command = [str(python), '-m', 'pip', 'install', '--disable-pip-version-check', '--timeout', '30',
               '-q', '-r', str(requirements)]
    index = os.getenv('XHS_PIP_INDEX')
    attempts = [command + ['-i', index]] if index else [command, command + ['-i', MIRROR]]
    for number, attempt in enumerate(attempts):
        if number:
            print('官方源安装失败，改用清华镜像重试…', flush=True)
        if subprocess.run(attempt).returncode == 0:
            return
    sys.exit('依赖安装失败。请检查网络，或设置环境变量 XHS_PIP_INDEX 为可用的 PyPI 镜像后重试。')


def environment():
    env = app_dir() / 'env'
    python = env / ('Scripts/python.exe' if IS_WINDOWS else 'bin/python')
    if not python.exists():  # also true when the Python it was made from is gone
        print(f'首次运行：正在创建独立的 Python 环境（{env}）…', flush=True)
        env.parent.mkdir(parents=True, exist_ok=True)
        try:
            venv.EnvBuilder(with_pip=True, clear=env.exists()).create(env)
        except (OSError, subprocess.CalledProcessError) as exc:
            sys.exit(f'创建 Python 环境失败：{exc}')
    requirements = ROOT / 'requirements.txt'
    stamp = env / 'requirements.sha256'
    digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
    if not stamp.exists() or stamp.read_text(encoding='utf-8').strip() != digest:
        install(python, requirements)
        stamp.write_text(digest, encoding='utf-8')
    return python


def main():
    python = environment()
    command = [str(python), '-m', 'xhs_collector', *sys.argv[1:]]
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE='1')
    if not IS_WINDOWS:
        os.execve(str(python), command, env)
    # Windows has no real exec: wait for the child, which also receives Ctrl+C and shuts down cleanly.
    child = subprocess.Popen(command, env=env)
    while True:
        try:
            sys.exit(child.wait())
        except KeyboardInterrupt:
            continue


if __name__ == '__main__':
    main()
