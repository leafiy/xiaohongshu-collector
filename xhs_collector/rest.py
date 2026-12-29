"""Account rest: after a batch the account stops collecting for some hours.

Whatever the collection interval, opening post after post for hours draws a site's risk
control. So every post (on Weibo and X: every result page) the logged-in account opens is counted, and
once a batch is full the collector pauses until the account has rested for the configured time.

The count belongs to the account, not to a run: one ego lite profile per computer means one
account per site, so each site's count lives in a file of its own in the app folder (rest.json
for Xiaohongshu, rest-<site>.json for the others), and stopping and starting again does not
reset it. A batch ends once the account has opened nothing for the whole rest time, whether the
collector made it rest or the user simply stopped.
"""
import json
import os
import tempfile
import threading
import time
from pathlib import Path

from .paths import app_dir

_lock = threading.Lock()      # also keeps reads off the files while they are replaced (Windows)
_memory = {}                  # per site; used when its file cannot be read or written


def _path(key) -> Path:
    return app_dir() / ('rest.json' if key == 'xhs' else f'rest-{key}.json')


def _remembered(key):
    return _memory.setdefault(key, {'count': 0, 'last_at': 0.0})


def _read(key):
    """(posts in the batch, time of the last one). Caller holds _lock."""
    memory = _remembered(key)
    try:
        data = json.loads(_path(key).read_text(encoding='utf-8'))
        count, last = data['count'], data['last_at']
        if isinstance(count, bool) or not isinstance(count, int) or not isinstance(last, (int, float)):
            raise ValueError('bad rest file')
        memory.update(count=max(0, count), last_at=float(last))
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return memory['count'], memory['last_at']


def _write(key, count, last):
    memory = _remembered(key)
    memory.update(count=count, last_at=last)
    path = _path(key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix='.rest-', suffix='.json', dir=path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(memory, stream)
            os.replace(temp, path)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise
    except OSError as exc:
        print(f'分批休息的计数无法写入 {path}：{exc}', flush=True)


def _batch(count, last, now, pause):
    if last > now:  # the clock was set back; count from now on
        last = now
    return (0, last) if now - last >= pause else (count, last)


def status(settings, now=None):
    """The account's batch under a run's settings (see settings.run_settings).

    count: posts (or pages) opened in the current batch; cap: batch size, 0 when resting is off;
    until: when the rest ends if the batch is full, else None.
    """
    now = time.time() if now is None else now
    pause = settings['rest_hours'] * 3600
    with _lock:
        count, last = _read(settings['platform'])
    count, last = _batch(count, last, now, pause)
    cap = settings['rest_after'] if settings['account_rest'] else 0
    until = last + pause if cap and count >= cap else None
    return {'count': count, 'cap': cap, 'hours': settings['rest_hours'], 'until': until}


def record(settings, now=None):
    """Count one post (or page) the account opens. Returns the count in the batch, this one included.

    Counted even when resting is off, so turning it on later knows how busy the account was."""
    now = time.time() if now is None else now
    pause = settings['rest_hours'] * 3600
    key = settings['platform']
    with _lock:
        count, last = _batch(*_read(key), now, pause)
        count += 1
        _write(key, count, now)
    return count
