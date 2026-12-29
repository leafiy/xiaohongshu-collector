"""The console's search options for X, written as X's search operators.

`clean` checks the options (setting search_filters), `build` adds them to one keyword. An option
is left out where the keyword already uses the same operator, so a hand-written query wins.
Problems raise ValueError with a message for the user.
"""
import datetime as dt
import re

DEFAULTS = {
    'lang': '',             # language code, '' for any
    'since': '', 'until': '',   # first and last day, YYYY-MM-DD
    'media': '',            # see MEDIA
    'no_replies': False, 'no_reposts': False, 'no_quotes': False, 'no_links': False,
    'min_likes': 0, 'min_reposts': 0, 'min_replies': 0,
    'exclude': '',          # words, separated by commas or line breaks
    'accounts': '',         # only posts by these accounts
}
MEDIA = {'': '', 'text': '-filter:media', 'media': 'filter:media', 'images': 'filter:images',
         'videos': 'filter:native_video'}
FLAGS = (('no_replies', 'filter:replies', '不要回复'), ('no_reposts', 'filter:retweets', '不要转发'),
         ('no_quotes', 'filter:quote', '不要引用'), ('no_links', 'filter:links', '不要带链接的'))
MINIMUMS = (('min_likes', 'min_faves:', '最少点赞'), ('min_reposts', 'min_retweets:', '最少转发'),
            ('min_replies', 'min_replies:', '最少回复'))
MAX_COUNT = 100_000_000


def _day(value, label):
    if value == '':
        return ''
    try:
        return dt.datetime.strptime(value, '%Y-%m-%d').date().isoformat()
    except (TypeError, ValueError):
        raise ValueError(f'{label}日期无效') from None


def _items(value):
    return [' '.join(item.replace('"', ' ').split()) for item in re.split(r'[\r\n,，;；、]+', value) if item.strip()]


def _accounts(value):
    return [name.lstrip('@') for name in re.split(r'[\s,，;；、]+', value) if name.lstrip('@')]


def clean(value):
    """The options, fully checked, with defaults for the missing ones."""
    if not isinstance(value, dict):
        raise ValueError('筛选条件格式无效')
    options = {key: value.get(key, default) for key, default in DEFAULTS.items()}
    if not isinstance(options['lang'], str) or not re.fullmatch(r'([a-z]{2,3})?', options['lang']):
        raise ValueError('语言设置无效')
    if not isinstance(options['media'], str) or options['media'] not in MEDIA:
        raise ValueError('内容类型设置无效')
    options['since'], options['until'] = _day(options['since'], '开始'), _day(options['until'], '结束')
    if options['since'] and options['until'] and options['since'] > options['until']:
        raise ValueError('开始日期不能晚于结束日期')
    for key, _, label in FLAGS:
        if not isinstance(options[key], bool):
            raise ValueError(f'「{label}」设置无效')
    for key, _, label in MINIMUMS:
        count = options[key]
        if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= MAX_COUNT:
            raise ValueError(f'「{label}」需要填写 0 或更大的整数')
    for key, label in (('exclude', '排除词'), ('accounts', '指定账号')):
        if not isinstance(options[key], str) or not options[key].replace('\n', '').replace('\r', '').isprintable():
            raise ValueError(f'{label}含有特殊字符')
        options[key] = options[key].strip()
    for name in _accounts(options['accounts']):
        if not re.fullmatch(r'[A-Za-z0-9_]{1,20}', name):
            raise ValueError(f'账号「{name[:20]}」无效：请填 @ 后面的用户名（字母、数字、下划线），不是昵称')
    return options


def _word(text):
    """A word or phrase as one search term: quoted unless it is a single plain word."""
    return text if re.fullmatch(r'\w+', text) and text not in ('OR', 'AND') else f'"{text}"'


def terms(options):
    """[(pattern of the same operator in a keyword, search term)] for the options that are set."""
    found = []
    accounts = _accounts(options['accounts'])
    if accounts:
        names = ' OR '.join('from:' + name for name in accounts)
        found.append((r'from:', f'({names})' if len(accounts) > 1 else names))
    if options['lang']:
        found.append((r'lang:', 'lang:' + options['lang']))
    if options['media']:
        found.append((r'filter:(media|images|videos|native_video)\b', MEDIA[options['media']]))
    found += [(re.escape(operator) + r'\b', '-' + operator) for key, operator, _ in FLAGS if options[key]]
    found += [(operator, f'{operator}{options[key]}') for key, operator, _ in MINIMUMS if options[key]]
    if options['since']:
        found.append((r'since:', 'since:' + options['since']))
    if options['until']:
        # X leaves out the `until` day itself; the console's last day is included.
        after = dt.date.fromisoformat(options['until']) + dt.timedelta(days=1)
        found.append((r'until:', 'until:' + after.isoformat()))
    found += [(None, '-' + _word(word)) for word in _items(options['exclude'])]
    return found


def _open_or(query):
    """Whether `query` (quoted phrases removed) has an OR outside parentheses."""
    depth = 0
    for token in re.findall(r'[()]|[^\s()]+', query):
        depth += {'(': 1, ')': -1}.get(token, 0)
        if token == 'OR' and depth <= 0:
            return True
    return False


def build(keyword, options):
    plain = re.sub(r'"[^"]*"', ' "" ', keyword)
    added = [term for pattern, term in terms(options)
             if pattern is None or not re.search(r'(?<!\w)' + pattern, plain, re.IGNORECASE)]
    if not added:
        return keyword
    # Without parentheses the conditions would apply to the last alternative only.
    return ' '.join([f'({keyword})' if _open_or(plain) else keyword, *added])
