"""Author screening: leave out notes by creators (达人), enterprise accounts or officially
verified accounts, as the user chose in the settings.

Search results show neither follower counts nor verification badges, so the collector opens an
author's profile page once. What screening needs from it is kept in authors.json in the app
folder for a week: the same authors turn up under many keywords and in every run, and each
profile page opened is one more page view for Xiaohongshu's risk control.
"""
import json
import os
import re
import tempfile
import time
from pathlib import Path

from .paths import app_dir

KEEP_SECONDS = 7 * 86400
MAX_AUTHORS = 20000
VERIFIED = ('enterprise', 'official', 'unknown')   # see readAuthor in driver.js

_COUNT = re.compile(r'(\d+(?:\.\d+)?)\s*([万wW亿]?)')
_UNITS = {'万': 10 ** 4, 'w': 10 ** 4, 'W': 10 ** 4, '亿': 10 ** 8}


def follower_count(text):
    """`3456`, `1.2万` or `10万+` as shown on a profile page, as a number. None if there is none."""
    match = _COUNT.search(str(text or '').replace(',', ''))
    if not match:
        return None
    return round(float(match.group(1)) * _UNITS.get(match.group(2), 1))


def follower_text(count):
    """12300 → `1.23万`, the way Xiaohongshu writes it."""
    if count < 10 ** 4:
        return str(count)
    return f'{count / 10 ** 4:.2f}'.rstrip('0').rstrip('.') + '万'


def active(settings):
    return settings['exclude_creators'] or settings['exclude_enterprise'] or settings['exclude_official']


def describe(settings):
    """What a run leaves out, for its log."""
    parts = []
    if settings['exclude_creators']:
        parts.append(f'粉丝 {settings["creator_followers"]} 及以上的达人')
    if settings['exclude_enterprise']:
        parts.append('企业号')
    if settings['exclude_official']:
        parts.append('官方认证号')
    return '、'.join(parts)


def reason(settings, info):
    """Why the author's notes are left out ('企业号', '官方认证号' or '达人'), or '' to collect them."""
    verified = info.get('verified')
    if verified == 'enterprise' and settings['exclude_enterprise']:
        return '企业号'
    if verified == 'official' and settings['exclude_official']:
        return '官方认证号'
    followers = info.get('followers')
    if settings['exclude_creators'] and followers is not None and followers >= settings['creator_followers']:
        return '达人'
    return ''


def _valid(info, now):
    return (isinstance(info, dict) and isinstance(info.get('at'), (int, float)) and 0 <= now - info['at'] < KEEP_SECONDS
            and (info.get('followers') is None or isinstance(info['followers'], int))
            and info.get('verified') in VERIFIED + ('',))


class AuthorCache:
    """Screening facts per user_id: {'followers': int or None, 'verified': str, 'at': time read}.

    Used by one collector thread at a time. If authors.json cannot be written, the facts are
    kept for this run only.
    """

    def __init__(self):
        self.path = app_dir() / 'authors.json'
        now = time.time()
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            data = {}
        self.items = {uid: info for uid, info in data.items() if _valid(info, now)} if isinstance(data, dict) else {}

    def get(self, uid):
        info = self.items.get(uid)
        return info if info is not None and _valid(info, time.time()) else None

    def put(self, uid, profile):
        """Keep what screening needs from a profile read by readAuthor. Returns it."""
        verified = profile.get('verified')
        info = {
            'followers': follower_count((profile.get('counts') or {}).get('粉丝')),
            'verified': verified if verified in VERIFIED else '',
            'at': time.time(),
        }
        self.items[uid] = info
        if len(self.items) > MAX_AUTHORS:
            oldest = sorted(self.items, key=lambda key: self.items[key]['at'])
            for key in oldest[:len(self.items) - MAX_AUTHORS]:
                del self.items[key]
        self._save()
        return info

    def _save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp = tempfile.mkstemp(prefix='.authors-', suffix='.json', dir=self.path.parent)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump(self.items, stream, separators=(',', ':'))
                os.replace(temp, self.path)
            except BaseException:
                Path(temp).unlink(missing_ok=True)
                raise
        except OSError as exc:
            print(f'作者信息无法写入 {self.path}：{exc}', flush=True)
