"""The sites the collector reads, in the order the console shows them."""
from . import instagram, weibo, xhs

ORDER = ('xhs', 'weibo', 'instagram')
PLATFORMS = {module.PLATFORM.key: module.PLATFORM for module in (xhs, weibo, instagram)}


def get(key):
    """The platform for a settings key; None if there is none."""
    return PLATFORMS.get(key) if isinstance(key, str) else None
