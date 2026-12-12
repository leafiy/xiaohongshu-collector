"""Instagram: the collector opens every post from the keyword search grid.

The grid shows neither the author nor the caption, so each post is opened; its page embeds the
whole post as JSON. A Reel's card in the grid plays the clip, and that video is what gets saved
with it. Whether an author is a business account and how many followers they have is read
from the data their profile page loads.
"""
import datetime as dt

from .base import Platform, csv_row, https, matches

CODE = r'[A-Za-z0-9_-]{5,64}'
USER_ID = r'\d{1,25}'
POST_URL = 'https://www.instagram.com/p/'

COLUMNS = (
    'post_id', 'url', 'type', 'caption', 'tags', 'likes', 'likes_hidden', 'comments_count',
    'play_count', 'taken_at', 'location', 'author', 'author_name', 'user_id', 'verified',
    'coauthors', 'image_count', 'image_urls', 'image_files', 'video_files', 'search_keyword',
    'collected_at',
)


class Instagram(Platform):
    key = 'instagram'
    name = 'Instagram'
    item = '帖子'
    collect_space = 'Instagram采集'
    login_space = 'Instagram登录检查'
    driver = 'instagram.js'
    login_steps = '请在页面上登录 Instagram，'

    folder = 'instagram'
    mongo_default = 'instagram_posts'
    columns = COLUMNS
    text_columns = frozenset({'caption', 'tags', 'author', 'author_name', 'location', 'coauthors'})

    media_hosts = ('.cdninstagram.com', '.fbcdn.net')
    search_wait = 25          # the search grid loads slower, often through a proxy

    # Instagram limits accounts more readily than the other sites: a slower default pace.
    interval = 120
    safe_interval = 120
    rest = (200, 6)
    rest_range = (50, 500)

    reasons = {'creator': '达人', 'enterprise': '企业号', 'official': '认证号'}
    hint_covers = frozenset({'official'})   # the blue tick is in the post's own data
    profile_gap = 8
    author_timeout = 90

    login_texts = {
        'ok': '已登录',
        'login': '未登录：请点「打开 ego 登录页」，在 ego lite 中登录 Instagram',
        'verify': '需要安全验证：请点「打开 ego 登录页」，在 ego lite 的页面中手动完成',
        'unknown': '无法确认，请在 ego lite 中查看 Instagram 页面（国内网络需要代理）',
    }
    blocked_login = 'Instagram 要求登录。请点「打开 ego 登录页」登录后，再重新开始。'
    blocked_restriction = ('Instagram 出现了安全验证或操作限制（如「请稍后重试」）。请在 ego lite 中查看并处理，'
                           '休息一段时间并调大采集间隔后再开始。')

    def clean_hits(self, hits):
        clean = []
        for hit in hits:
            if not (isinstance(hit, dict) and matches(CODE, hit.get('id'))):
                continue
            video = https(hit.get('video'))
            hit.update(url=POST_URL + hit['id'] + '/', user_id='', profile='', author='',
                       video=video if video.startswith('https://') else '')
            clean.append(hit)
        return clean

    def post_url(self, hit):
        return POST_URL + hit['id'] + '/'

    def screen_note(self, settings):
        if settings['exclude_creators'] or settings['exclude_enterprise']:
            return '蓝勾在帖子里就能看到；查粉丝数和企业号时每位新作者先打开一次主页，结果保留 7 天'
        return '按帖子里作者名字后的蓝勾判断，不用打开作者主页'

    def finish_note(self, doc, hit):
        taken = doc.get('taken_at')
        doc['taken_at'] = (dt.datetime.fromtimestamp(taken, tz=dt.timezone.utc).isoformat()
                           if isinstance(taken, int) and taken > 0 else '')
        doc['images'] = [{'url': https(image['url']), 'video_cover': bool(image.get('video'))}
                         for image in doc.get('images') or []
                         if isinstance(image, dict) and isinstance(image.get('url'), str)]
        # The clip the search grid played, saved as is.
        doc['videos'] = [{'url': hit['video']}] if hit.get('video') else []
        if not matches(USER_ID, doc.get('user_id')):
            doc['user_id'] = ''
        if doc.get('verified') != 'official':
            doc['verified'] = ''
        return doc

    def note_hint(self, doc):
        return {'verified': doc.get('verified') or ''}

    def doc_title(self, doc):
        return (doc.get('caption') or '').strip().split('\n')[0][:60]

    def row(self, doc):
        images = doc.get('images') or []
        return csv_row({
            'post_id': doc.get('post_id'),
            'url': doc.get('url'),
            'type': doc.get('type'),
            'caption': doc.get('caption'),
            'tags': ' '.join(doc.get('tags') or []),
            'likes': doc.get('likes'),
            'likes_hidden': bool(doc.get('likes_hidden')),
            'comments_count': doc.get('comments_count'),
            'play_count': doc.get('play_count'),
            'taken_at': doc.get('taken_at'),
            'location': doc.get('location'),
            'author': doc.get('author'),
            'author_name': doc.get('author_name'),
            'user_id': doc.get('user_id'),
            'verified': doc.get('verified') == 'official',
            'coauthors': doc.get('coauthors'),
            'image_count': doc.get('image_count'),
            'image_urls': [image.get('url') for image in images],
            'image_files': [image.get('local_path') for image in images],
            'video_files': [video.get('local_path') for video in doc.get('videos') or []],
            'search_keyword': doc.get('search_keyword'),
            'collected_at': doc.get('collected_at'),
        }, self.text_columns)


PLATFORM = Instagram()
