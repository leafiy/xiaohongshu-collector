"""X (Twitter): posts are saved straight from the search results (card mode).

The search page loads about 20 posts at a time as JSON while it is scrolled, each with its full
text, counts, media addresses and its author's follower count and badge. The page script reads
those answers as the page receives them (see drivers/x.js), so the collector opens neither posts
nor profiles. One "page" is one screen of results; the interval and the batch count those.
"""
import datetime as dt
import time

from . import x_search
from .base import Platform, csv_row, https, matches

POST_ID = r'\d{1,20}'
USER_ID = r'\d{1,20}'
HANDLE = r'[A-Za-z0-9_]{1,20}'
# A post's id holds its time: unix milliseconds = (id >> 22) + this. Ids before November 2010
# were plain numbers and hold none; the post's own created_at is used for them.
ID_EPOCH_MS = 1288834974657
FIRST_TIMED_ID = 30_000_000_000

TYPES = ('text', 'image', 'video', 'gif')
VERIFIED = ('enterprise', 'official', '')
TEXTS = ('text', 'lang', 'created_at', 'source', 'location', 'author', 'author_name', 'verified_label',
         'reply_to_post_id', 'reply_to_author')
COUNTS = ('replies', 'reposts', 'quotes', 'likes', 'bookmarks', 'views', 'author_followers')

COLUMNS = (
    'post_id', 'url', 'text', 'type', 'lang', 'tags', 'replies', 'reposts', 'quotes', 'likes',
    'bookmarks', 'views', 'created_at', 'source', 'location', 'author', 'author_name', 'user_id',
    'author_followers', 'verified', 'is_reply', 'reply_to_post_id', 'reply_to_author', 'is_quote',
    'quote_post_id', 'quote_url', 'quote_author', 'quote_text', 'image_count', 'image_urls',
    'image_files', 'video_urls', 'video_files', 'search_keyword', 'collected_at',
)


def post_time(post_id, shown):
    """When the post was sent, as ISO time in UTC; `shown` is the time X gives with it."""
    number = int(post_id)
    if number >= FIRST_TIMED_ID:
        seconds = ((number >> 22) + ID_EPOCH_MS) // 1000
        if seconds <= time.time() + 86400:
            return dt.datetime.fromtimestamp(seconds, tz=dt.timezone.utc).isoformat()
    try:
        return dt.datetime.strptime(shown, '%a %b %d %H:%M:%S %z %Y').isoformat()
    except ValueError:
        return ''


def _number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _post_url(author, post_id):
    return f'https://x.com/{author if matches(HANDLE, author) else "i"}/status/{post_id}'


class X(Platform):
    key = 'x'
    name = 'X'
    item = '帖子'
    collect_space = 'X采集'
    login_space = 'X登录检查'
    driver = 'x.js'
    login_steps = '请在页面上登录 X，'

    card_mode = True
    video_switch = True
    fuzzy_switch = True
    filter_switch = True
    query_length = 512
    keyword_length = 500      # room for search operators
    unit = '页'
    batch_word = '读'
    batch_verb = '读取'
    next_text = '读取下一页'
    max_screens = 100
    screens_capped_by_site = False
    search_wait = 25

    folder = 'x'
    mongo_default = 'x_posts'
    columns = COLUMNS
    text_columns = frozenset({'text', 'tags', 'source', 'location', 'author', 'author_name',
                              'reply_to_author', 'quote_author', 'quote_text'})

    media_hosts = ('.twimg.com',)

    interval = 60
    safe_interval = 60
    rest = (100, 5)
    rest_range = (20, 500)

    reasons = {'creator': '达人', 'enterprise': '机构认证号', 'official': '蓝标认证号'}
    # Search results carry the author's badge and follower count: no profile page is ever opened.
    hint_covers = frozenset({'creator', 'enterprise', 'official'})

    login_texts = {
        'ok': '已登录',
        'login': '未登录：请点「打开 ego 登录页」，在 ego lite 中登录 X',
        'verify': '需要安全验证：请点「打开 ego 登录页」，在 ego lite 的页面中手动完成',
        'unknown': '无法确认，请在 ego lite 中查看 X 页面（国内网络需要代理）',
    }
    blocked_login = 'X 要求登录。请点「打开 ego 登录页」登录后，再重新开始。'
    blocked_restriction = ('X 出现了安全验证，或因搜索过于频繁暂时限制了账号。请在 ego lite 中查看并处理，'
                           '休息一段时间并调大采集间隔后再开始。')

    def query(self, keyword, settings):
        """X finds posts holding every word, in any order and place; a quoted phrase only as written."""
        if not settings['fuzzy_search']:
            phrase = ' '.join(keyword.replace('"', ' ').split())
            keyword = f'"{phrase}"' if phrase else keyword
        return x_search.build(keyword, settings['search_filters'])

    def clean_filters(self, value):
        return x_search.clean(value)

    def clean_hits(self, hits):
        clean = []
        for hit in hits:
            if not (isinstance(hit, dict) and matches(POST_ID, hit.get('id'))):
                continue
            for field in TEXTS:
                if not isinstance(hit.get(field), str):
                    hit[field] = ''
            for field in COUNTS:
                hit[field] = _number(hit.get(field))
            if not matches(USER_ID, hit.get('user_id')):
                hit['user_id'] = ''
            if hit.get('verified') not in VERIFIED:
                hit['verified'] = ''
            if hit.get('type') not in TYPES:
                hit['type'] = 'text'
            tags = hit.get('tags') if isinstance(hit.get('tags'), list) else []
            hit['tags'] = [tag for tag in tags if isinstance(tag, str)]
            media = hit.get('media') if isinstance(hit.get('media'), list) else []
            hit['media'] = [item for item in media if isinstance(item, dict) and isinstance(item.get('image'), str)]
            if not (isinstance(hit.get('quote'), dict) and matches(POST_ID, hit['quote'].get('id'))):
                hit['quote'] = None
            hit['url'] = _post_url(hit['author'], hit['id'])
            hit['profile'] = f'https://x.com/{hit["author"]}' if matches(HANDLE, hit['author']) else ''
            clean.append(hit)
        return clean

    def card_hint(self, hit):
        return {'verified': hit['verified'], 'followers': hit['author_followers']}

    def screen_note(self, settings):
        return '粉丝数和认证标在搜索结果里就有，不用打开作者主页'

    def card_doc(self, hit):
        images, videos = [], []
        for item in hit['media']:
            video = https(item.get('video'))
            image = {'url': https(item['image'])}
            if item.get('kind') != 'photo':
                image['video_cover'] = True
            images.append(image)
            if video:
                videos.append({'url': video})
        quote = None
        if hit['quote']:
            source = hit['quote']
            author = source.get('author') if isinstance(source.get('author'), str) else ''
            quote = {
                'post_id': source['id'],
                'url': _post_url(author, source['id']),
                'author': author,
                'text': source.get('text') if isinstance(source.get('text'), str) else '',
            }
        doc = {field: hit[field] for field in TEXTS + COUNTS}
        doc.update(
            post_id=hit['id'], url=hit['url'], type=hit['type'], tags=hit['tags'], user_id=hit['user_id'],
            verified=hit['verified'], created_at=post_time(hit['id'], hit['created_at']),
            is_reply=bool(hit['reply_to_post_id']), is_quote=quote is not None, quote=quote,
            image_count=sum(1 for image in images if not image.get('video_cover')),
            images=images, videos=videos)
        return doc

    def row(self, doc):
        images = [image for image in doc.get('images') or [] if not image.get('video_cover')]
        videos = doc.get('videos') or []
        quote = doc.get('quote') or {}
        values = {column: doc.get(column) for column in COLUMNS}
        values.update(
            tags=' '.join(doc.get('tags') or []),
            verified=doc.get('verified_label'),
            quote_post_id=quote.get('post_id'),
            quote_url=quote.get('url'),
            quote_author=quote.get('author'),
            quote_text=quote.get('text'),
            image_urls=[image.get('url') for image in images],
            image_files=[image.get('local_path') for image in images],
            video_urls=[video.get('url') for video in videos],
            video_files=[video.get('local_path') for video in videos])
        return csv_row(values, self.text_columns)


PLATFORM = X()
