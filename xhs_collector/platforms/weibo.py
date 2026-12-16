"""Weibo (微博): posts are saved straight from the search result pages (card mode).

A result page (s.weibo.com) is plain HTML holding about 20 whole posts: full text, image ids,
the video its player shows, counts and the author's verification badge. So the collector opens
no post at all; the interval and the account's batch count result pages instead. Where a post
was sent from (IP属地) is not on the card: with ip_location on, it is asked from weibo.com for the
new posts of each page, one short request per post (see readRegions in drivers/weibo.js). An
author's profile page is opened only to read follower counts when creators are excluded.
"""
import datetime as dt
import re
import time
from urllib.parse import urlsplit

from .base import Platform, csv_row, https, ip_place, matches

MID = r'\d{10,20}'
UID = r'\d{3,12}'
VERIFIED = ('enterprise', 'official', 'unknown', '')
BEIJING = dt.timezone(dt.timedelta(hours=8))
# A post's id holds its time: unix seconds = (mid >> 22) + this. Checked against the times
# Weibo itself shows, to the second.
MID_EPOCH = 515483463
WEIBO_START = 1249084800   # 2009-08-01

COLUMNS = (
    'post_id', 'bid', 'url', 'text', 'type', 'tags', 'reposts', 'comments_count', 'likes',
    'created_at', 'date_display', 'source', 'ip_location', 'author', 'user_id', 'verified',
    'is_repost', 'repost_post_id', 'repost_url', 'repost_author', 'repost_user_id', 'repost_text',
    'image_count', 'image_urls', 'image_files', 'video_urls', 'video_files', 'search_keyword',
    'collected_at',
)


def mid_time(mid):
    """When the post with this id was sent, as ISO time in Beijing time; '' if it makes no sense."""
    try:
        seconds = (int(mid) >> 22) + MID_EPOCH
    except (TypeError, ValueError):
        return ''
    if not WEIBO_START <= seconds <= time.time() + 86400:
        return ''
    return dt.datetime.fromtimestamp(seconds, tz=BEIJING).isoformat()


def count(text):
    """A count as shown under a post: `135` → 135, the bare label (`转发`, `评论`, `赞`) → 0,
    anything else (`100万+`) as shown; None if missing."""
    text = str(text or '').strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if not re.search(r'\d', text):
        return 0
    return text


def _urls(values):
    return [https(url) for url in values or [] if isinstance(url, str) and url]


def _video(url):
    """A card's video as https, or '' for none. Live Photo clips (served from livephoto.*.sinaimg.cn)
    count as part of an image, not as the post's video."""
    url = https(url)
    try:
        host = (urlsplit(url).hostname or '').lower()
    except ValueError:
        return ''
    return '' if host.startswith('livephoto.') else url


class Weibo(Platform):
    key = 'weibo'
    name = '微博'
    item = '微博'
    collect_space = '微博采集'
    login_space = '微博登录检查'
    driver = 'weibo.js'
    login_steps = '请在页面上登录微博（可以用微博 App 扫码），'

    card_mode = True
    video_switch = True
    ip_switch = True
    unit = '页'
    batch_word = '读'
    batch_verb = '读取'
    next_text = '读取下一页'
    max_screens = 50          # Weibo shows at most 50 result pages

    folder = 'weibo'
    mongo_default = 'weibo_posts'
    columns = COLUMNS
    text_columns = frozenset({'text', 'tags', 'author', 'source', 'repost_author', 'repost_text'})

    media_hosts = ('.sinaimg.cn', '.weibocdn.com')
    # Video files and video covers are refused without it.
    referer = 'https://weibo.com/'

    interval = 60
    safe_interval = 60
    rest = (100, 5)
    rest_range = (20, 500)

    reasons = {'creator': '达人', 'enterprise': '蓝V机构号', 'official': '个人认证号'}
    hint_covers = frozenset({'enterprise', 'official'})   # the badge on the search card

    login_texts = {
        'ok': '已登录',
        'login': '未登录：请点「打开 ego 登录页」，在 ego lite 中登录微博（可以用微博 App 扫码）',
        'verify': '需要安全验证：请点「打开 ego 登录页」，在 ego lite 的页面中手动完成',
        'unknown': '无法确认，请在 ego lite 中查看微博页面',
    }
    blocked_login = '微博要求登录。请点「打开 ego 登录页」登录后，再重新开始。'
    blocked_restriction = ('微博出现了安全验证或访问限制。请在 ego lite 中手动完成验证，'
                           '休息一段时间并调大采集间隔后再开始。')

    def clean_hits(self, hits):
        clean = []
        for hit in hits:
            if not (isinstance(hit, dict) and matches(MID, hit.get('id'))
                    and isinstance(hit.get('url'), str) and hit['url'].startswith('https://weibo.com/')):
                continue
            uid = hit.get('user_id')
            if not (matches(UID, uid) and hit.get('profile') == f'https://weibo.com/u/{uid}'):
                hit['user_id'] = hit['profile'] = ''
            if hit.get('verified') not in VERIFIED:
                hit['verified'] = 'unknown'
            for field in ('author', 'text', 'bid', 'date_display', 'source', 'verified_label', 'video', 'poster'):
                if not isinstance(hit.get(field), str):
                    hit[field] = ''
            for field in ('images', 'tags'):
                if not isinstance(hit.get(field), list):
                    hit[field] = []
            if not isinstance(hit.get('repost'), dict):
                hit['repost'] = None
            clean.append(hit)
        return clean

    def screen_note(self, settings):
        if settings['exclude_creators']:
            return '认证标在搜索结果里就能看到；查粉丝数时每位新作者先打开一次主页，结果保留 7 天'
        return '按搜索结果里的认证标判断，不用打开作者主页'

    def card_doc(self, hit):
        """The post a search card shows. A repost shows the original's images and video."""
        repost = hit['repost']
        pictures, video, poster = _urls(hit['images']), _video(hit['video']), https(hit['poster'])
        if repost and not pictures and not video:
            pictures = _urls(repost.get('images'))
            video, poster = _video(repost.get('video')), https(repost.get('poster'))
        images = [{'url': url} for url in pictures]
        if video and poster:
            images.append({'url': poster, 'video_cover': True})
        original = None
        if repost:
            original = {
                'post_id': repost.get('mid') if matches(MID, repost.get('mid')) else '',
                'url': repost.get('url') if isinstance(repost.get('url'), str) else '',
                'author': repost.get('author') if isinstance(repost.get('author'), str) else '',
                'user_id': repost.get('user_id') if matches(UID, repost.get('user_id')) else '',
                'text': repost.get('text') if isinstance(repost.get('text'), str) else '',
                'deleted': bool(repost.get('deleted')),
            }
        return {
            'post_id': hit['id'],
            'bid': hit['bid'],
            'url': hit['url'],
            'text': hit['text'],
            'tags': [tag for tag in hit['tags'] if isinstance(tag, str)],
            'type': 'video' if video else 'image' if pictures else 'text',
            'long_text': bool(hit.get('long')),
            'reposts': count(hit.get('reposts')),
            'comments_count': count(hit.get('comments')),
            'likes': count(hit.get('likes')),
            'created_at': mid_time(hit['id']),
            'date_display': hit['date_display'],
            'source': hit['source'],
            # Set by the collector from weibo.com (Collector._card_regions); not on the card.
            'ip_location': ip_place(hit.get('ip_location')),
            'author': hit['author'],
            'user_id': hit['user_id'],
            'verified': hit['verified'],
            'verified_label': hit['verified_label'],
            'is_repost': original is not None,
            'repost': original,
            'image_count': len(pictures),
            'images': images,
            'videos': [{'url': video}] if video else [],
        }

    def row(self, doc):
        images = [image for image in doc.get('images') or [] if not image.get('video_cover')]
        videos = doc.get('videos') or []
        original = doc.get('repost') or {}
        return csv_row({
            'post_id': doc.get('post_id'),
            'bid': doc.get('bid'),
            'url': doc.get('url'),
            'text': doc.get('text'),
            'type': doc.get('type'),
            'tags': ' '.join(doc.get('tags') or []),
            'reposts': doc.get('reposts'),
            'comments_count': doc.get('comments_count'),
            'likes': doc.get('likes'),
            'created_at': doc.get('created_at'),
            'date_display': doc.get('date_display'),
            'source': doc.get('source'),
            'ip_location': doc.get('ip_location'),
            'author': doc.get('author'),
            'user_id': doc.get('user_id'),
            'verified': doc.get('verified_label'),
            'is_repost': bool(doc.get('is_repost')),
            'repost_post_id': original.get('post_id'),
            'repost_url': original.get('url'),
            'repost_author': original.get('author'),
            'repost_user_id': original.get('user_id'),
            'repost_text': original.get('text'),
            'image_count': doc.get('image_count'),
            'image_urls': [image.get('url') for image in images],
            'image_files': [image.get('local_path') for image in images],
            'video_urls': [video.get('url') for video in videos],
            'video_files': [video.get('local_path') for video in videos],
            'search_keyword': doc.get('search_keyword'),
            'collected_at': doc.get('collected_at'),
        }, self.text_columns)


PLATFORM = Weibo()
