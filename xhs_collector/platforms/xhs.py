"""Xiaohongshu (小红书): the collector opens every note from the search results."""
import re
from urllib.parse import parse_qs, urlencode, urlsplit

from .base import Platform, csv_row, https, ip_place

NOTE_ID = re.compile(r'[0-9a-f]{24}')
USER_ID = re.compile(r'[0-9a-f]{24}')
NOTE_URL = 'https://www.xiaohongshu.com/explore/'
PROFILE_URL = 'https://www.xiaohongshu.com/user/profile/'
# A profile link, also inside the text the share button copies.
PROFILE_LINK = re.compile(r'(?:https?://)?(?:www\.)?xiaohongshu\.com/user/profile/([0-9a-f]{24})(?![0-9a-f])'
                          r'((?:/[0-9a-f]{24})?\?[A-Za-z0-9_=&%.~+-]*)?')

NOTE_COLUMNS = (
    'note_id', 'url', 'title', 'desc', 'type', 'tags', 'likes', 'collects', 'comments_count',
    'date_display', 'ip_location', 'author', 'user_id', 'author_red_id', 'author_ip_location',
    'author_bio', 'author_followers', 'author_following', 'author_likes_collects', 'image_count',
    'image_urls', 'image_files', 'video_urls', 'video_files', 'comments_saved', 'search_keyword',
    'collected_at',
)
COMMENT_COLUMNS = (
    'note_id', 'comment_id', 'parent_comment_id', 'is_reply', 'author', 'user_id', 'text', 'likes',
    'date_display', 'image_urls', 'image_files', 'collected_at',
)


class Xiaohongshu(Platform):
    key = 'xhs'
    name = '小红书'
    item = '笔记'
    collect_space = '小红书采集'
    login_space = '小红书登录检查'
    driver = 'xhs.js'
    login_steps = '请点页面上的「登录」，用小红书 App 扫码，'

    has_comments = True
    has_author_profile = True
    video_switch = True
    ip_switch = True
    author_source = True

    folder = ''
    id_field = 'note_id'
    csv_name = 'notes.csv'
    comment_csv_name = 'comments.csv'
    sqlite_name = 'notes.sqlite3'
    mongo_default = 'xhs_notes'
    columns = NOTE_COLUMNS
    comment_columns = COMMENT_COLUMNS
    text_columns = frozenset({'title', 'desc', 'tags', 'author', 'author_bio', 'text'})

    media_hosts = ('.xhscdn.com', '.xiaohongshu.com')
    referer = 'https://www.xiaohongshu.com/'

    interval = 60
    safe_interval = 60
    # 500 notes + 5 hours is what long use showed to be very safe; it is the default and the advice.
    rest = (500, 5)
    rest_range = (100, 500)

    login_texts = {
        'ok': '已登录',
        'login': '未登录：请点「打开 ego 登录页」，在 ego lite 中点页面上的「登录」，用小红书 App 扫码',
        'verify': '需要安全验证：请点「打开 ego 登录页」，在 ego lite 的页面中手动完成',
        'unknown': '无法确认，请在 ego lite 中查看小红书页面',
    }
    blocked_login = '小红书要求登录。请点「打开 ego 登录页」扫码登录后，再重新开始。'
    blocked_restriction = ('小红书出现了安全验证或访问限制。请在 ego lite 中手动完成验证，'
                           '休息一段时间并调大采集间隔后再开始。')

    def clean_hits(self, hits):
        hits = [hit for hit in hits if isinstance(hit, dict) and isinstance(hit.get('id'), str)
                and NOTE_ID.fullmatch(hit['id']) and isinstance(hit.get('url'), str)]
        for hit in hits:
            # The card's author, for screening; without it the author is judged once the note is open.
            uid, profile = hit.get('user_id'), hit.get('profile')
            if not (isinstance(uid, str) and USER_ID.fullmatch(uid)
                    and isinstance(profile, str) and profile.startswith(PROFILE_URL + uid)):
                hit['user_id'] = hit['profile'] = ''
            if not isinstance(hit.get('author'), str):
                hit['author'] = ''
        return hits

    def clean_authors(self, value):
        lines = value.splitlines() if isinstance(value, str) else value
        if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
            raise ValueError('作者格式无效')
        authors = {}
        for line in lines:
            links = list(PROFILE_LINK.finditer(line))
            for link in links:
                # Keep the access token of a copied link: the page is then opened as the link would.
                query = parse_qs(urlsplit(link.group(2) or '').query)
                kept = {name: query[name][0] for name in ('xsec_token', 'xsec_source') if name in query}
                uid = link.group(1)
                authors[uid] = PROFILE_URL + uid + '?' + urlencode(kept) if 'xsec_token' in kept else uid
            if links:
                continue
            for item in re.split(r'[\s,，;；]+', line):
                if not item:
                    continue
                if not USER_ID.fullmatch(item.lower()):
                    raise ValueError(f'「{item[:40]}」不是作者 ID。请填作者主页的网址，或网址里 /user/profile/ 后面的 '
                                     '24 位 ID；小红书号和 xhslink.com 短链接不能用')
                authors.setdefault(item.lower(), item.lower())
        return list(authors.values())

    def author_id(self, author):
        return PROFILE_LINK.match(author).group(1) if '/' in author else author

    def author_url(self, author):
        return author if '/' in author else PROFILE_URL + author

    def post_url(self, hit):
        return NOTE_URL + hit['id']

    def finish_note(self, doc, hit):
        # The clip a video note plays (see readNote in drivers/xhs.js). A Live Photo note is an
        # image note: the page script gives it no video, and only the stills are kept.
        url = https(doc.pop('video_url', ''))
        doc['videos'] = [{'url': url}] if doc.get('type') == 'video' and url.startswith('https://') else []
        doc['ip_location'] = ip_place(doc.get('ip_location'))
        return doc

    def doc_title(self, doc):
        return doc.get('title') or (doc.get('desc') or '')[:60]

    def row(self, doc):
        author = doc.get('author_profile') or {}
        counts = author.get('counts') or {}
        images = doc.get('images') or []
        videos = doc.get('videos') or []
        return csv_row({
            'note_id': doc.get('note_id'),
            'url': doc.get('url'),
            'title': doc.get('title'),
            'desc': doc.get('desc'),
            'type': doc.get('type'),
            'tags': ' '.join(doc.get('tags') or []),
            'likes': doc.get('likes'),
            'collects': doc.get('collects'),
            'comments_count': doc.get('comments_display'),
            'date_display': doc.get('date_display'),
            'ip_location': doc.get('ip_location'),
            'author': doc.get('author'),
            'user_id': doc.get('user_id'),
            'author_red_id': author.get('red_id'),
            'author_ip_location': author.get('ip_location'),
            'author_bio': author.get('bio'),
            'author_followers': counts.get('粉丝'),
            'author_following': counts.get('关注'),
            'author_likes_collects': counts.get('获赞与收藏'),
            'image_count': doc.get('image_count'),
            'image_urls': [image.get('url') for image in images],
            'image_files': [image.get('local_path') for image in images],
            'video_urls': [video.get('url') for video in videos],
            'video_files': [video.get('local_path') for video in videos],
            'comments_saved': doc.get('comments_saved'),
            'search_keyword': doc.get('search_keyword'),
            'collected_at': doc.get('collected_at'),
        }, self.text_columns)

    def comment_rows(self, doc):
        return [csv_row({
            'note_id': doc.get('note_id'),
            'comment_id': item.get('comment_id'),
            'parent_comment_id': item.get('thread_id') if item.get('is_reply') else '',
            'is_reply': bool(item.get('is_reply')),
            'author': item.get('author'),
            'user_id': item.get('user_id'),
            'text': item.get('text'),
            'likes': item.get('likes_display'),
            'date_display': item.get('date_display'),
            'image_urls': item.get('image_urls'),
            'image_files': item.get('image_paths'),
            'collected_at': doc.get('collected_at'),
        }, self.text_columns) for item in doc.get('comment_items') or []]


PLATFORM = Xiaohongshu()
