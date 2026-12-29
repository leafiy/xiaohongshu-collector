"""Collector settings: defaults, validation, and settings.json in the app folder.

Storage settings are shared; everything about what and how fast to collect is kept per platform:
{'storage', 'data_dir', 'image_dir', 'mongo_uri', 'platforms': {'xhs': {...}, 'weibo': {...}, ...}}.
A run gets one platform's flat view (run_settings), with 'platform' set to its key.
Files of versions before 3.0 held only Xiaohongshu's settings, flat; load() moves them into place.
"""
import json
import os
import re
import tempfile
from pathlib import Path

from . import platforms
from .paths import app_dir, default_data_dir

STORAGES = ('csv', 'sqlite', 'mongo')
COMMON = ('storage', 'data_dir', 'image_dir', 'mongo_uri')
MIN_INTERVAL = 10       # seconds between two posts (or result pages); hard floor
MAX_COMMENTS = 200
MAX_KEYWORDS = 100
MAX_AUTHORS = 100
SOURCES = ('keywords', 'authors')   # search for keywords, or read chosen authors' profile pages
REST_HOURS = (1, 10)
# Excluding creators (达人): authors with at least this many followers.
CREATOR_FOLLOWERS = (1, 100_000_000)
DEFAULT_CREATOR_FOLLOWERS = 10_000


class SettingsError(ValueError):
    """Invalid user input. The message is shown to the user as is."""


def platform_defaults(platform):
    return {
        'source': 'keywords',
        'keywords': [],
        'authors': [],
        'fuzzy_search': platform.fuzzy_switch,
        'search_filters': platform.clean_filters({}),
        'dedupe': True,
        'exclude_creators': False,
        'creator_followers': DEFAULT_CREATOR_FOLLOWERS,
        'exclude_enterprise': False,
        'exclude_official': False,
        'interval_seconds': platform.interval,
        'max_notes': 0,
        'duration_minutes': 0,
        'repeat': False,
        'account_rest': True,
        'rest_after': platform.rest[0],
        'rest_hours': platform.rest[1],
        'download_images': True,
        'download_videos': False,
        'comments': False,
        'comment_limit': 50,
        'author_profile': False,
        'ip_location': platform.ip_switch,
        'mongo_collection': platform.mongo_default,
    }


def defaults():
    return {
        'storage': 'csv',
        'data_dir': str(default_data_dir()),
        'image_dir': '',
        'mongo_uri': 'mongodb://127.0.0.1:27017/xhs',
        'platforms': {key: platform_defaults(platforms.PLATFORMS[key]) for key in platforms.ORDER},
    }


def run_settings(settings, key):
    """One platform's settings for a run, flat, with the shared ones and 'platform' added."""
    flat = dict(settings['platforms'][key])
    flat.update({name: settings[name] for name in COMMON})
    flat['platform'] = key
    return flat


def by_author(run):
    """Whether a run collects chosen authors' posts instead of search results."""
    return run['source'] == 'authors'


def targets(run):
    """What a run goes through one by one, as shown to the user: its keywords or its authors' ids."""
    if by_author(run):
        platform = platforms.get(run['platform'])
        return [platform.author_id(author) for author in run['authors']]
    return list(run['keywords'])


def missing_target(run):
    """What to tell the user when a run has no keyword (or author) to collect, else ''."""
    if targets(run):
        return ''
    platform = platforms.get(run['platform'])
    return platform.say(f'请至少填写一个{platform.name}{"作者" if by_author(run) else "关键词"}')


def data_folder(run) -> Path:
    """Where a run's data files go: the data folder, or the platform's folder inside it."""
    folder = platforms.get(run['platform']).folder
    root = Path(run['data_dir'])
    return root / folder if folder else root


def image_folder(run) -> Path:
    """An empty image_dir means `images` in the run's data folder. Platforms with a folder of
    their own get it inside a chosen image_dir too."""
    if run['image_dir']:
        folder = platforms.get(run['platform']).folder
        return Path(run['image_dir']) / folder if folder else Path(run['image_dir'])
    return data_folder(run) / 'images'


def saves_videos(run):
    """Whether a run downloads videos: the platform's own switch, or with the images where it
    has none (see Platform.video_switch)."""
    if platforms.get(run['platform']).video_switch:
        return run['download_videos']
    return run['download_images']


def _integer(value, low, high, label):
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettingsError(f'{label}需要填写整数')
    if not low <= value <= high:
        raise SettingsError(f'{label}应在 {low}～{high} 之间')
    return value


def _flag(value, label):
    if not isinstance(value, bool):
        raise SettingsError(f'「{label}」设置无效')
    return value


def _folder(value, label, required=True):
    if not isinstance(value, str):
        raise SettingsError(f'{label}需要是文件夹路径')
    value = value.strip()
    if not value:
        if required:
            raise SettingsError(f'请填写{label}')
        return ''
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise SettingsError(f'{label}请填写完整路径，例如 {default_data_dir()}')
    return str(path)


def parse_keywords(value, longest=50):
    """Accept a list, or text with one keyword per line (commas and semicolons also separate)."""
    if isinstance(value, str):
        value = re.split(r'[\r\n,，;；]+', value)
    if not isinstance(value, list):
        raise SettingsError('关键词格式无效')
    keywords = []
    for item in value:
        if not isinstance(item, str):
            raise SettingsError('关键词必须是文字')
        item = ' '.join(item.split())
        if not item or item in keywords:
            continue
        if len(item) > longest or not item.isprintable():
            raise SettingsError(f'关键词「{item[:20]}」过长或含有特殊字符（每个不超过 {longest} 字）')
        keywords.append(item)
    if len(keywords) > MAX_KEYWORDS:
        raise SettingsError(f'关键词最多 {MAX_KEYWORDS} 个')
    return keywords


def _collection(value):
    if not isinstance(value, str):
        raise SettingsError('集合名无效')
    name = value.strip()
    if (not name or len(name.encode('utf-8')) > 100 or '$' in name or not name.isprintable()
            or any(c.isspace() for c in name) or name.startswith(('system.', '.')) or name.endswith('.')):
        raise SettingsError('集合名不能为空，不能含 $ 或空格，也不能以 system. 开头')
    return name


def _filters(platform, value):
    try:
        return platform.clean_filters(value)
    except ValueError as exc:
        raise SettingsError(str(exc)) from None


def _source(platform, value):
    if value not in SOURCES:
        raise SettingsError('请选择按关键词或按作者采集')
    return value if platform.author_source else 'keywords'


def _authors(platform, value):
    try:
        authors = platform.clean_authors(value)
    except ValueError as exc:
        raise SettingsError(str(exc)) from None
    if len(authors) > MAX_AUTHORS:
        raise SettingsError(f'作者最多 {MAX_AUTHORS} 个')
    return authors


def _platform_values(platform, values):
    """One platform's settings, fully checked."""
    unit = platform.unit
    rest_low, rest_high = platform.rest_range
    checked = {
        'source': _source(platform, values['source']),
        'keywords': parse_keywords(values['keywords'], platform.keyword_length),
        'authors': _authors(platform, values['authors']),
        # Only X offers the choice; elsewhere the site decides how a keyword matches.
        'fuzzy_search': _flag(values['fuzzy_search'], '模糊搜索') and platform.fuzzy_switch,
        'search_filters': _filters(platform, values['search_filters']),
        'dedupe': _flag(values['dedupe'], '去重'),
        'exclude_creators': _flag(values['exclude_creators'], '排除达人'),
        'creator_followers': _integer(values['creator_followers'], *CREATOR_FOLLOWERS, '达人粉丝数'),
        'exclude_enterprise': _flag(values['exclude_enterprise'], '排除' + platform.reasons['enterprise']),
        'exclude_official': _flag(values['exclude_official'], '排除' + platform.reasons['official']),
        'interval_seconds': _integer(values['interval_seconds'], MIN_INTERVAL, 3600, '采集间隔（秒）'),
        'max_notes': _integer(values['max_notes'], 0, 1000000, '采集数量上限'),
        'duration_minutes': _integer(values['duration_minutes'], 0, 7 * 24 * 60, '运行时长（分钟）'),
        'repeat': _flag(values['repeat'], '持续模式'),
        'account_rest': _flag(values['account_rest'], '分批休息'),
        'rest_after': _integer(values['rest_after'], rest_low, rest_high, f'每批{"读取页数" if unit == "页" else "采集条数"}'),
        'rest_hours': _integer(values['rest_hours'], *REST_HOURS, '休息时长（小时）'),
        'download_images': _flag(values['download_images'], '下载图片'),
        # Instagram has no video switch: its videos come with the images, see saves_videos().
        'download_videos': _flag(values['download_videos'], '保存视频') and platform.video_switch,
        # Weibo, Instagram and X are collected without comments or the author's profile.
        'comments': _flag(values['comments'], '采集评论') and platform.has_comments,
        'comment_limit': _integer(values['comment_limit'], 1, MAX_COMMENTS, f'每条{platform.item}的评论数'),
        'author_profile': _flag(values['author_profile'], '作者主页信息') and platform.has_author_profile,
        # Instagram and X show no IP location of a post.
        'ip_location': _flag(values['ip_location'], '记录发布 IP 属地') and platform.ip_switch,
        'mongo_collection': _collection(values['mongo_collection']),
    }
    if platform.query_length:
        for keyword in checked['keywords']:
            length = len(platform.query(keyword, checked))
            if length > platform.query_length:
                raise SettingsError(f'关键词「{keyword[:20]}」加上筛选条件共 {length} 字，超过 {platform.name} 的上限 '
                                    f'{platform.query_length} 字，请删减关键词、排除词或指定账号')
    return checked


def validate(data, base=None):
    """Return `base` (or the defaults) updated with the known keys of `data`, fully checked.

    `data` has the shape of the settings; a platform it leaves out keeps its settings."""
    if not isinstance(data, dict):
        raise SettingsError('设置格式无效')
    base = base or defaults()
    merged = {key: data.get(key, base[key]) for key in COMMON}

    storage = merged['storage']
    if storage not in STORAGES:
        raise SettingsError('请选择 CSV、SQLite 或 MongoDB')
    uri = merged['mongo_uri']
    if not isinstance(uri, str):
        raise SettingsError('MongoDB 连接地址无效')
    uri = uri.strip()
    if storage == 'mongo' and not uri.startswith(('mongodb://', 'mongodb+srv://')):
        raise SettingsError('MongoDB 连接地址应以 mongodb:// 或 mongodb+srv:// 开头')
    given = data.get('platforms') or {}
    if not isinstance(given, dict):
        raise SettingsError('设置格式无效')

    result = {
        'storage': storage,
        'data_dir': _folder(merged['data_dir'], '数据保存位置'),
        'image_dir': _folder(merged['image_dir'], '图片和视频保存位置', required=False),
        'mongo_uri': uri,
        'platforms': {},
    }
    for key in platforms.ORDER:
        platform = platforms.PLATFORMS[key]
        values = dict(base['platforms'][key])
        part = given.get(key) or {}
        if not isinstance(part, dict):
            raise SettingsError('设置格式无效')
        values.update({name: part[name] for name in values if name in part})
        try:
            result['platforms'][key] = _platform_values(platform, values)
        except SettingsError as exc:
            raise SettingsError(f'{platform.name}：{exc}') from None
    return result


def settings_path() -> Path:
    return app_dir() / 'settings.json'


def _upgrade(raw):
    """A settings file from before 3.0 (Xiaohongshu only, flat) in the current shape."""
    if 'platforms' in raw or not isinstance(raw, dict):
        return raw
    shared = {key: raw[key] for key in COMMON if key in raw}
    shared['platforms'] = {'xhs': {key: value for key, value in raw.items() if key not in COMMON}}
    return shared


def load():
    """Saved settings. A bad or outdated field falls back to its default; the rest are kept."""
    try:
        raw = json.loads(settings_path().read_text(encoding='utf-8'))
    except FileNotFoundError:
        return defaults()
    except (OSError, ValueError) as exc:
        print(f'设置文件无法读取，使用默认设置：{exc}', flush=True)
        return defaults()
    settings = defaults()
    if not isinstance(raw, dict):
        return settings
    raw = _upgrade(raw)
    for key in COMMON:
        if key in raw:
            try:
                settings = validate({key: raw[key]}, base=settings)
            except SettingsError:
                pass
    parts = raw.get('platforms') if isinstance(raw.get('platforms'), dict) else {}
    for name, part in parts.items():
        if name not in platforms.PLATFORMS or not isinstance(part, dict):
            continue
        for key, value in part.items():
            try:
                settings = validate({'platforms': {name: {key: value}}}, base=settings)
            except SettingsError:
                pass
    return settings


def save(settings):
    """Write atomically. mkstemp creates the file readable by this user only (it may hold a DB password)."""
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.settings-', suffix='.json', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(settings, stream, ensure_ascii=False, indent=2)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
