"""What differs between the sites the collector reads.

Each site is one Platform (see xhs.py, weibo.py, instagram.py, x.py): its names, ego lite task spaces,
page script, id formats, files, CSV columns, image hosts, default pace and the texts shown to
the user. The collector, storage, settings and console look everything site-specific up here.
"""
import re

LIST_SEPARATOR = ' | '
SCREEN_KEYS = ('creator', 'enterprise', 'official')


def cell(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (list, tuple)):
        return LIST_SEPARATOR.join(cell(v) for v in value if v not in (None, ''))
    return str(value)


def csv_row(values, text_columns):
    """A CSV row of strings. Free text written by other people that starts with = + - @ gets a
    leading quote: spreadsheet apps would run such a cell as a formula."""
    row = {}
    for key, value in values.items():
        text = cell(value)
        if key in text_columns and text[:1] in ('=', '+', '-', '@', '\t', '\r'):
            text = "'" + text
        row[key] = text
    return row


def minutes_text(seconds):
    """60 → `1 分钟`, 90 → `90 秒`: how the console and the log name an interval."""
    return f'{seconds // 60} 分钟' if seconds % 60 == 0 else f'{seconds} 秒'


_HAN = '\u4e00-\u9fff'


def spaced(text, name):
    """`text` with a space wherever the Latin `name` touches a Chinese character, the way the
    console writes mixed text: `打开Instagram首页` → `打开 Instagram 首页`."""
    if not name.isascii():
        return text
    text = re.sub(f'([{_HAN}]){re.escape(name)}', lambda m: m.group(1) + ' ' + name, text)
    return re.sub(f'{re.escape(name)}([{_HAN}])', lambda m: name + ' ' + m.group(1), text)


def ip_place(value):
    """An IP location without the label a site puts before it: `发布于 四川` → `四川`,
    `IP属地：美国` → `美国`; '' for none."""
    if not isinstance(value, str):
        return ''
    return re.sub(r'^\s*(?:发布于|IP\s*属地\s*[：:]?)\s*', '', value).strip()[:40]


def https(url):
    """`//host/path` and `http://` addresses as https, anything else unchanged."""
    if not isinstance(url, str):
        return ''
    if url.startswith('//'):
        return 'https:' + url
    if url.startswith('http://'):
        return 'https://' + url[len('http://'):]
    return url


class Platform:
    key = ''                  # settings and file names
    name = ''                 # shown to the user
    item = '笔记'              # what one post is called
    collect_space = ''        # ego lite task spaces
    login_space = ''
    driver = ''               # page script in drivers/, run after drivers/common.js
    login_steps = ''          # what to do on the login page, for open_login_page

    # Card mode: search result pages hold whole posts, so they are saved from there and the pace
    # and the account's batch count search pages, not posts.
    card_mode = False
    has_comments = False
    has_author_profile = False
    # Whether videos have a switch of their own (download_videos, off by default). Without one,
    # a platform saves its videos along with the images. Live Photos (实况图) count as images on
    # every platform: only their still picture is saved, never their clip.
    video_switch = False
    # Whether the place a post was sent from (IP属地) can be recorded: setting ip_location, on by
    # default. Saved as the place alone (四川, 美国), '' when the site shows none.
    ip_switch = False
    keyword_length = 50       # longest keyword accepted, in characters
    # Whether keywords can be searched loosely or as an exact phrase: setting fuzzy_search, on by
    # default (see query). The other sites match loosely by themselves and offer no choice.
    fuzzy_switch = False
    # Whether search options can be chosen (setting search_filters, see clean_filters and query).
    filter_switch = False
    # Whether posts can also be collected from chosen authors' profile pages instead of a search
    # (settings source and authors, see clean_authors and Collector._author_posts).
    author_source = False
    max_author_screens = 200  # times a profile page is scrolled for more posts
    query_length = None       # longest query the site takes, options included
    unit = '条'               # what the interval and the batch count: '条' posts or '页' result pages
    batch_word = '采'         # 本批已采 N 条 / 本批已读 N 页
    batch_verb = '采集'       # 每采集 N 条 / 每读取 N 页
    next_text = '采集下一条'   # what comes after the interval
    max_screens = 60          # result screens (or pages) per keyword
    screens_capped_by_site = True   # card mode: max_screens is all the site shows, not our own limit
    search_wait = 20          # seconds the page script waits for search results (see drivers/)

    # Files: folder inside the data folder ('' is the data folder itself)
    folder = ''
    id_field = 'post_id'
    csv_name = 'posts.csv'
    comment_csv_name = None
    sqlite_name = 'posts.sqlite3'
    mongo_default = ''
    columns = ()
    comment_columns = ()
    text_columns = frozenset()

    media_hosts = ()          # image and video downloads must come from these hosts
    referer = None

    interval = 60             # default seconds between two posts (or pages)
    safe_interval = 60        # the console warns below this
    rest = (500, 5)           # default batch size and rest hours
    rest_range = (100, 500)

    # Author screening: the reason shown in the log for each switch, and which facts the search
    # card or the opened post shows by itself, without opening the author's profile page.
    reasons = {'creator': '达人', 'enterprise': '企业号', 'official': '官方认证号'}
    hint_covers = frozenset()
    profile_gap = 0           # seconds to wait between opening a post and its author's profile
    author_timeout = 60       # seconds the page script may take to read a profile page

    login_texts = {}
    blocked_login = ''
    blocked_restriction = ''

    def say(self, text):
        """A message naming the platform, spaced (see spaced()). Not for text holding user content."""
        return spaced(text, self.name)

    def clean_hits(self, hits):
        """The search results the collector can use, with the author fields checked."""
        raise NotImplementedError

    def query(self, keyword, settings):
        """What to type into the site's search for a keyword."""
        return keyword

    def clean_filters(self, value):
        """The search options, fully checked; ValueError with a message for the user."""
        return {}

    def clean_authors(self, value):
        """The authors to collect from (text or a list), fully checked; ValueError with a message
        for the user. Each is an id or a profile link."""
        return []

    def author_id(self, author):
        """The id of an author from clean_authors."""
        return author

    def author_url(self, author):
        raise NotImplementedError

    def post_url(self, hit):
        return hit['url']

    def finish_note(self, doc, hit):
        """Complete a post read by the page script's `note` operation."""
        return doc

    def note_hint(self, doc):
        """Screening facts an opened post shows about its author, or None."""
        return None

    def card_hint(self, hit):
        """Screening facts a search result card shows about its author (card mode)."""
        return {'verified': hit['verified']}

    def card_doc(self, hit):
        """The post to save from a search result card (card mode)."""
        raise NotImplementedError

    def doc_title(self, doc):
        """A one-line title for the console and the log."""
        return ' '.join((doc.get('title') or doc.get('text') or doc.get('desc') or '').split())[:60]

    def row(self, doc):
        raise NotImplementedError

    def comment_rows(self, doc):
        return []

    def screen_note(self, settings):
        """How a run finds out whom to leave out, for its log."""
        return '每位新作者先打开一次主页确认，结果保留 7 天'

    def meta(self):
        """What the console needs to know about the platform."""
        return {
            'key': self.key, 'name': self.name, 'item': self.item, 'unit': self.unit,
            'batch_word': self.batch_word, 'batch_verb': self.batch_verb, 'next_text': self.next_text,
            'card_mode': self.card_mode, 'has_comments': self.has_comments,
            'has_author_profile': self.has_author_profile, 'video_switch': self.video_switch,
            'ip_switch': self.ip_switch, 'fuzzy_switch': self.fuzzy_switch,
            'filter_switch': self.filter_switch, 'author_source': self.author_source, 'folder': self.folder,
            'csv_name': self.csv_name, 'comment_csv_name': self.comment_csv_name,
            'sqlite_name': self.sqlite_name, 'mongo_default': self.mongo_default,
            'interval': self.interval, 'safe_interval': self.safe_interval, 'rest': list(self.rest),
            'rest_range': list(self.rest_range), 'reasons': dict(self.reasons),
            'max_screens': self.max_screens,
        }


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None
