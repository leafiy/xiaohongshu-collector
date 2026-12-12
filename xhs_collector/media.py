"""Download a post's images and videos from the site's own CDN (Platform.media_hosts)."""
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

IMAGE_BYTES = 40 * 1024 * 1024
VIDEO_BYTES = 500 * 1024 * 1024
CHUNK = 256 * 1024
USER_AGENT = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
# python.org builds for macOS ship without a certificate store; certifi brings one.
_TLS = ssl.create_default_context(cafile=certifi.where() if certifi else None)
_IMAGE_BRANDS = {b'avif': 'avif', b'avis': 'avif', b'heic': 'heic', b'heix': 'heic', b'mif1': 'heic',
                 b'msf1': 'heic', b'hevc': 'heic'}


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
        return _IMAGE_BRANDS.get(data[8:12])
    return None


def sniff_video(data):
    """File extension from the video's own bytes; None if it is not an MP4 or QuickTime video."""
    if data[4:8] != b'ftyp' or data[8:12] in _IMAGE_BRANDS:
        return None
    return 'mov' if data[8:12] == b'qt  ' else 'mp4'


def _request(url, platform, video):
    if not isinstance(url, str) or not url:
        raise MediaError('没有视频地址' if video else '没有图片地址')
    if url.startswith('//'):
        url = 'https:' + url
    elif url.startswith('http://'):
        url = 'https://' + url[len('http://'):]
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    if parts.scheme != 'https' or not host.endswith(tuple(platform.media_hosts)):
        raise MediaError(f'不是{platform.name}的{"视频" if video else "图片"}地址')
    headers = {
        'User-Agent': USER_AGENT,
        'Accept': '*/*' if video else 'image/webp,image/jpeg,image/png,image/*;q=0.8',
    }
    if platform.referer:
        headers['Referer'] = platform.referer
    return urllib.request.Request(url, headers=headers)


def save(url, stem: Path, platform, video=False, cancelled=None, timeout=25):
    """Save to `stem` plus the real extension, e.g. images/<post>/01.webp, streaming to a .part
    file first. `cancelled()` is asked between chunks and abandons the download when true."""
    what = '视频' if video else '图片'
    limit = VIDEO_BYTES if video else IMAGE_BYTES
    kind_of = sniff_video if video else sniff
    request = _request(url, platform, video)
    digest, size, partial, stream = hashlib.sha256(), 0, None, None
    try:
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=_TLS) as response:
                length = response.headers.get('Content-Length', '')
                if length.isdigit() and int(length) > limit:
                    raise MediaError(f'{what}过大')
                head = b''
                while len(head) < 16:
                    chunk = response.read(CHUNK)
                    if not chunk:
                        break
                    head += chunk
                kind = kind_of(head)
                if not kind:
                    raise MediaError(f'下载的内容不是{what}')
                target = stem.with_name(f'{stem.name}.{kind}')
                partial = target.with_name(target.name + '.part')
                chunk = head
                while chunk:
                    size += len(chunk)
                    if size > limit:
                        raise MediaError(f'{what}过大')
                    if cancelled is not None and cancelled():
                        raise MediaError('下载已取消')
                    digest.update(chunk)
                    if stream is None:
                        stream = _open(partial, what)
                    _write(stream, chunk, what)
                    chunk = response.read(CHUNK)
        except urllib.error.HTTPError as exc:
            raise MediaError(f'HTTP {exc.code}') from None
        except urllib.error.URLError as exc:
            raise MediaError(f'网络错误：{exc.reason}') from None
        except (socket.timeout, http.client.HTTPException, ValueError) as exc:
            raise MediaError(f'网络错误：{exc or type(exc).__name__}') from None
        except MediaError:
            raise
        except OSError as exc:
            raise MediaError(f'网络错误：{exc or type(exc).__name__}') from None
        try:
            stream.close()
            stream = None
            os.replace(partial, target)
        except OSError as exc:
            raise MediaError(f'{what}写入失败：{exc.strerror or exc}') from None
    except BaseException:
        if stream is not None:
            stream.close()
        if partial is not None:
            Path(partial).unlink(missing_ok=True)
        raise
    return {'path': str(target), 'bytes': size, 'sha256': digest.hexdigest()}


def _open(path, what):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return path.open('wb')
    except OSError as exc:
        raise MediaError(f'{what}写入失败：{exc.strerror or exc}') from None


def _write(stream, chunk, what):
    try:
        stream.write(chunk)
    except OSError as exc:
        raise MediaError(f'{what}写入失败：{exc.strerror or exc}') from None
