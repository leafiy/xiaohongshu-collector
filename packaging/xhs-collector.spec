# PyInstaller spec for the Windows exe: one file holding Python, the dependencies and the program.
# GitHub Actions builds it on Windows (.github/workflows/windows-exe.yml):
#     python -m PyInstaller --noconfirm --clean packaging/xhs-collector.spec
# The exe lands in dist/. Its name is also used by the workflow.
import re
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo)

NAME = 'xiaohongshu-collector-windows'
ROOT = Path(SPECPATH).parent
PACKAGE = ROOT / 'xhs_collector'
VERSION = re.search(r"__version__ = '([0-9.]+)'", (PACKAGE / '__init__.py').read_text(encoding='utf-8')).group(1)

a = Analysis(
    [str(ROOT / 'packaging' / 'exe.py')],
    pathex=[str(ROOT)],
    # Read from disk at run time: ego.DRIVERS and web.STATIC sit beside the modules.
    datas=[(str(PACKAGE / 'static'), 'xhs_collector/static'),
           (str(PACKAGE / 'drivers'), 'xhs_collector/drivers')],
    # pymongo is imported only when MongoDB storage is chosen, and loads parts of itself by name.
    hiddenimports=collect_submodules('pymongo') + collect_submodules('bson'),
)

# Fail the build rather than ship an exe that breaks once a user picks MongoDB or downloads images.
bundled = {entry[0] for entry in a.pure}
missing = [name for name in ('xhs_collector.web', 'xhs_collector.platforms.instagram', 'pymongo.mongo_client',
                             'dns.resolver', 'certifi') if name not in bundled]
if not any(Path(entry[0]).as_posix() == 'certifi/cacert.pem' for entry in a.datas):
    missing.append('certifi/cacert.pem')
if missing:
    raise SystemExit('Not bundled: ' + ', '.join(missing))

numbers = tuple(int(part) for part in VERSION.split('.'))
numbers = (numbers + (0, 0, 0, 0))[:4]
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=numbers, prodvers=numbers),
    kids=[
        StringFileInfo([StringTable('080404b0', [
            StringStruct('ProductName', '小红书采集器'),
            StringStruct('FileDescription', '小红书采集器'),
            StringStruct('FileVersion', VERSION),
            StringStruct('ProductVersion', VERSION),
            StringStruct('InternalName', 'xhs-collector'),
            StringStruct('OriginalFilename', NAME + '.exe'),
        ])]),
        VarFileInfo([VarStruct('Translation', [0x0804, 1200])]),
    ],
)

pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=NAME,
    console=True,   # the window shows where the console is, and stays open on errors (see exe.py)
    upx=False,      # packed exes are flagged by antivirus programs more often
    version=version_info,
)
