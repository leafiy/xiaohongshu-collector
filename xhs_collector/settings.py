"""Collector settings: defaults, validation, and settings.json in the app folder."""
import json
import os
import re
import tempfile
from pathlib import Path

from .paths import app_dir, default_data_dir

STORAGES = ('csv', 'sqlite', 'mongo')
MIN_INTERVAL = 10       # seconds between two notes; hard floor
SAFE_INTERVAL = 60      # below this the console warns about platform risk control
MAX_COMMENTS = 200
MAX_KEYWORDS = 100
# Account rest: after a batch of notes the account pauses for some hours, whatever the interval.
# 500 notes + 5 hours is what long use showed to be very safe; it is the default and the advice.
REST_AFTER = (100, 500)     # notes per batch
REST_HOURS = (1, 10)
RECOMMENDED_REST = (500, 5)
# Excluding creators (达人): authors with at least this many followers.
CREATOR_FOLLOWERS = (1, 100_000_000)
DEFAULT_CREATOR_FOLLOWERS = 10_000


class SettingsError(ValueError):
    """Invalid user input. The message is shown to the user as is."""


def defaults():
    # Order matters to load(): the MongoDB fields are checked before `storage` selects them.
    return {
        'keywords': [],
        'dedupe': True,
        'exclude_creators': False,
        'creator_followers': DEFAULT_CREATOR_FOLLOWERS,
        'exclude_enterprise': False,
        'exclude_official': False,
        'interval_seconds': SAFE_INTERVAL,
        'max_notes': 0,
        'duration_minutes': 0,
        'repeat': False,
        'account_rest': True,
        'rest_after': RECOMMENDED_REST[0],
        'rest_hours': RECOMMENDED_REST[1],
        'download_images': True,
        'comments': False,
        'comment_limit': 50,
        'author_profile': False,
        'data_dir': str(default_data_dir()),
        'image_dir': '',
        'mongo_uri': 'mongodb://127.0.0.1:27017/xhs',
        'mongo_collection': 'xhs_notes',
        'storage': 'csv',
    }


def image_folder(settings) -> Path:
    """An empty image_dir means `<data_dir>/images`."""
    if settings['image_dir']:
        return Path(settings['image_dir'])
    return Path(settings['data_dir']) / 'images'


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


def parse_keywords(value):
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
        if len(item) > 50 or not item.isprintable():
            raise SettingsError(f'关键词「{item[:20]}」过长或含有特殊字符（每个不超过 50 字）')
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


def validate(data, base=None):
    """Return `base` (or the defaults) updated with the known keys of `data`, fully checked."""
    if not isinstance(data, dict):
        raise SettingsError('设置格式无效')
    merged = dict(base or defaults())
    for key in merged:
        if key in data:
            merged[key] = data[key]

    storage = merged['storage']
    if storage not in STORAGES:
        raise SettingsError('请选择 CSV、SQLite 或 MongoDB')
    uri = merged['mongo_uri']
    if not isinstance(uri, str):
        raise SettingsError('MongoDB 连接地址无效')
    uri = uri.strip()
    if storage == 'mongo' and not uri.startswith(('mongodb://', 'mongodb+srv://')):
        raise SettingsError('MongoDB 连接地址应以 mongodb:// 或 mongodb+srv:// 开头')

    return {
        'keywords': parse_keywords(merged['keywords']),
        'dedupe': _flag(merged['dedupe'], '去重'),
        'exclude_creators': _flag(merged['exclude_creators'], '排除达人'),
        'creator_followers': _integer(merged['creator_followers'], *CREATOR_FOLLOWERS, '达人粉丝数'),
        'exclude_enterprise': _flag(merged['exclude_enterprise'], '排除企业号'),
        'exclude_official': _flag(merged['exclude_official'], '排除官方认证号'),
        'interval_seconds': _integer(merged['interval_seconds'], MIN_INTERVAL, 3600, '采集间隔（秒）'),
        'max_notes': _integer(merged['max_notes'], 0, 1000000, '采集数量上限'),
        'duration_minutes': _integer(merged['duration_minutes'], 0, 7 * 24 * 60, '运行时长（分钟）'),
        'repeat': _flag(merged['repeat'], '持续模式'),
        'account_rest': _flag(merged['account_rest'], '分批休息'),
        'rest_after': _integer(merged['rest_after'], *REST_AFTER, '每批采集条数'),
        'rest_hours': _integer(merged['rest_hours'], *REST_HOURS, '休息时长（小时）'),
        'download_images': _flag(merged['download_images'], '下载图片'),
        'comments': _flag(merged['comments'], '采集评论'),
        'comment_limit': _integer(merged['comment_limit'], 1, MAX_COMMENTS, '每条笔记的评论数'),
        'author_profile': _flag(merged['author_profile'], '作者主页信息'),
        'data_dir': _folder(merged['data_dir'], '数据保存位置'),
        'image_dir': _folder(merged['image_dir'], '图片保存位置', required=False),
        'mongo_uri': uri,
        'mongo_collection': _collection(merged['mongo_collection']),
        'storage': storage,
    }


def settings_path() -> Path:
    return app_dir() / 'settings.json'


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
    if isinstance(raw, dict):
        for key in settings:
            if key in raw:
                try:
                    settings = validate({key: raw[key]}, base=settings)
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
