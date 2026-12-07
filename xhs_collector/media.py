"""Download note images from the Xiaohongshu CDN."""
import hashlib
import http.client
import os
import socket
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

try:
    import certifi
except ImportError:  # the launcher installs it; fall back to the system certificates
    certifi = None

HOSTS = ('.xhscdn.com', '.xiaohongshu.com')
MAX_BYTES = 40 * 1024 * 1024
USER_AGENT = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
# python.org builds for macOS ship without a certificate store; certifi brings one.
_TLS = ssl.create_default_context(cafile=certifi.where() if certifi else None)


class MediaError(Exception):
    pass


def sniff(data):
    """File extension from the image's own bytes; None if it is not an image."""
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data[:6] in (b'GIF87a', b'GIF89a'):
        return 'gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    if data[4:8] == b'ftyp':
        brand = data[8:12]
        if brand in (b'avif', b'avis'):
            return 'avif'
        if brand in (b'heic', b'heix', b'mif1', b'msf1', b'hevc'):
            return 'heic'
    return None


def fetch(url, timeout=25):
    if not isinstance(url, str) or not url:
        raise MediaError('没有图片地址')
    if url.startswith('//'):
        url = 'https:' + url
    elif url.startswith('http://'):
        url = 'https://' + url[len('http://'):]
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    if parts.scheme != 'https' or not host.endswith(HOSTS):
        raise MediaError('不是小红书的图片地址')
    request = urllib.request.Request(url, headers={
        'Referer': 'https://www.xiaohongshu.com/',
        'User-Agent': USER_AGENT,
        'Accept': 'image/webp,image/jpeg,image/png,image/*;q=0.8',
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=_TLS) as response:
            data = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise MediaError(f'HTTP {exc.code}') from None
    except urllib.error.URLError as exc:
        raise MediaError(f'网络错误：{exc.reason}') from None
    except (socket.timeout, http.client.HTTPException, OSError, ValueError) as exc:
        raise MediaError(f'网络错误：{exc or type(exc).__name__}') from None
    if len(data) > MAX_BYTES:
        raise MediaError('图片过大')
    kind = sniff(data)
    if not kind:
        raise MediaError('下载的内容不是图片')
    return data, kind


def save_image(url, stem: Path):
    """Save to `stem` plus the real extension, e.g. images/<note>/01.webp."""
    data, kind = fetch(url)
    target = stem.with_name(f'{stem.name}.{kind}')
    partial = target.with_name(target.name + '.part')
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        partial.write_bytes(data)
        os.replace(partial, target)
    except OSError as exc:
        raise MediaError(f'图片写入失败：{exc.strerror or exc}') from None
    return {'path': str(target), 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
