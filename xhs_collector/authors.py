"""Author screening: leave out posts by creators (达人), enterprise accounts or verified
accounts, as the user chose in the settings. Each site names the last two its own way
(Platform.reasons): Weibo's blue V organisations and verified people, Instagram's business
accounts and blue ticks, X's gold or grey badges and blue ones.

Xiaohongshu's search results show neither follower counts nor verification badges, so the
collector opens an author's profile page once. Weibo's result cards and Instagram's posts show
the badge (Platform.hint_covers), so only follower counts, and Instagram's business accounts,
need the profile page; X's results hold both. What screening needs from it is kept for a week
in a file per site in the app folder (authors.json for Xiaohongshu, authors-<site>.json for the
others): the same
authors turn up under many keywords and in every run, and each profile page opened is one more
page view for the site's risk control.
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
VERIFIED = ('enterprise', 'official', 'unknown')   # see readAuthor in drivers/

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


def describe(settings, platform):
    """What a run leaves out, for its log."""
    parts = []
    if settings['exclude_creators']:
        parts.append(f'粉丝 {settings["creator_followers"]} 及以上的达人')
    if settings['exclude_enterprise']:
        parts.append(platform.reasons['enterprise'])
    if settings['exclude_official']:
        parts.append(platform.reasons['official'])
    return '、'.join(parts)


def wanted(settings):
    """The screening switches that are on: a subset of ('creator', 'enterprise', 'official')."""
    keys = (('creator', 'exclude_creators'), ('enterprise', 'exclude_enterprise'), ('official', 'exclude_official'))
    return {key for key, name in keys if settings[name]}


def reason(settings, info, platform):
    """Why the author's posts are left out (the platform's name for an enterprise account, for a
    verified account, or '达人'), or '' to collect them. `info` may hold only what a search card
    or a post shows (see Platform.hint_covers)."""
    verified = info.get('verified')
    if settings['exclude_enterprise'] and (verified == 'enterprise' or info.get('business') is True):
        return platform.reasons['enterprise']
    if verified == 'official' and settings['exclude_official']:
        return platform.reasons['official']
    followers = info.get('followers')
    if settings['exclude_creators'] and followers is not None and followers >= settings['creator_followers']:
        return platform.reasons['creator']
    return ''


def _valid(info, now):
    return (isinstance(info, dict) and isinstance(info.get('at'), (int, float)) and 0 <= now - info['at'] < KEEP_SECONDS
            and (info.get('followers') is None or isinstance(info['followers'], int))
            and info.get('verified') in VERIFIED + ('',)
            and info.get('business') in (None, True, False))


class AuthorCache:
    """Screening facts per user id: {'followers': int or None, 'verified': str, 'at': time read},
    plus 'business' for Instagram.

    Each site has a cache of its own. Used by one collector thread at a time. If the file cannot
    be written, the facts are kept for this run only.
    """

    def __init__(self, key='xhs'):
        self.path = app_dir() / ('authors.json' if key == 'xhs' else f'authors-{key}.json')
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
        """Keep what screening needs from a profile read by readAuthor. Returns it.

        Weibo and Instagram give the follower count as a number, Xiaohongshu as shown (`1.2万`)."""
        verified = profile.get('verified')
        followers = profile.get('followers')
        if isinstance(followers, bool) or not isinstance(followers, int):
            followers = follower_count((profile.get('counts') or {}).get('粉丝'))
        info = {
            'followers': followers,
            'verified': verified if verified in VERIFIED else '',
            'at': time.time(),
        }
        if isinstance(profile.get('business'), bool):
            info['business'] = profile['business']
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
