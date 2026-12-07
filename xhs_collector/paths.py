"""Per-platform locations.

Standard library only: bootstrap.py imports this before any dependency is installed.
"""
import os
import sys
from pathlib import Path

APP = 'xhs-collector'
IS_WINDOWS = os.name == 'nt'
IS_MAC = sys.platform == 'darwin'


def app_dir() -> Path:
    """Program state (settings, private Python environment). Not the collected data."""
    override = os.getenv('XHS_HOME')
    if override:
        return Path(override).expanduser()
    if IS_WINDOWS:
        base = Path(os.getenv('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
    elif IS_MAC:
        base = Path.home() / 'Library' / 'Application Support'
    else:
        base = Path(os.getenv('XDG_DATA_HOME') or Path.home() / '.local' / 'share')
    return base / APP


def default_data_dir() -> Path:
    """Where CSV files and images go unless the user picks another folder.

    The home folder itself is not privacy-protected on macOS, unlike Documents or Desktop,
    so writing here never triggers a permission prompt.
    """
    return Path.home() / 'xhs-collector-data'
