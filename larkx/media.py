import mimetypes
import os
import re
import stat
import time
import zlib
from pathlib import Path
from urllib.parse import urlparse

import requests
from loguru import logger
from . import accounts, files
from .auth import LarkAuth
from .config import load_config
from .region import get_region

MAX_AUTO_IMAGES = 10
MAX_AUTO_IMAGE_BYTES = 20 * 1024 * 1024
MAX_AUTO_FILE_MB = 100
_SAFE_NAME = re.compile(r'[^\w\-.]')
_WIN_BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def message_resource_url(msg_id: str, key: str, chat_id: str, host: str=None) -> str:
    """host 为所属区域的文件主机(LarkAuth.region.file_host),不传时取 LARKX_REGION。"""
    host = host or get_region(load_config()['region']).file_host
    return f'{host}/download/messages/{msg_id}/keys/{key}?chat_id={chat_id}'


def extract_images(msg_type: int, content_data: dict) -> list:
    """从消息 content_data 里提取图片信息列表(兼容 IMAGE 独立消息和 POST/TEXT 富文本里的 images)。"""
    if not content_data:
        return []
    if msg_type == 5:
        v2 = content_data.get('imageV2') or {}
        if v2.get('imageKey'):
            width = height = 0
            for variant in v2.get('variants') or []:
                if variant.get('type') == 1:
                    size = variant.get('size') or {}
                    width, height = int(size.get('width') or 0), int(size.get('height') or 0)
                    break
            return [{'key': v2['imageKey'], 'alt': '', 'width': width, 'height': height, 'urls': []}]
        origin = (content_data.get('image') or {}).get('origin') or {}
        key = origin.get('key') or (content_data.get('image') or {}).get('imageKey', '')
        urls = [u for u in (origin.get('urls') or []) if u]
        if key or urls:
            return [{'key': key, 'alt': '', 'width': int(origin.get('width') or 0), 'height': int(origin.get('height') or 0), 'urls': urls}]
        return []
    if msg_type in (2, 4):
        imgs = content_data.get('images') or []
        return [img for img in imgs if isinstance(img, dict) and (img.get('key') or img.get('urls'))]
    return []


def _safe_int(val) -> int:
    try:
        return max(0, int(val or 0))
    except (TypeError, ValueError):
        return 0


def _safe_filename(name: str) -> str:
    raw = str(name or '').replace('\\', '/').rsplit('/', 1)[-1]
    cleaned = _WIN_BAD_NAME.sub('_', raw).strip().rstrip('.')
    if not cleaned or cleaned in ('.', '..'):
        return 'file'
    if len(cleaned) <= 120:
        return cleaned
    lower = cleaned.lower()
    for multi in ('.tar.gz', '.tar.bz2', '.tar.xz'):
        if lower.endswith(multi):
            stem = cleaned[:-len(multi)][:120 - len(multi)].rstrip('. ')
            return (stem or 'file') + cleaned[-len(multi):]
    p = Path(cleaned)
    suf = p.suffix[:20]
    stem = p.stem[:max(1, 120 - len(suf))].rstrip('. ')
    return (stem or 'file') + suf


def extract_file(msg_type: int, content_data: dict) -> dict:
    """从 FILE 消息(msg_type == 3)提取文件元信息，返回 {key, name, size, mime} 或 {}。"""
    if msg_type != 3 or not isinstance(content_data, dict):
        return {}
    key = str(content_data.get('key') or content_data.get('fileKey') or '').strip()
    if not key:
        return {}
    name = str(content_data.get('name') or content_data.get('fileName') or 'file').strip() or 'file'
    size_val = content_data.get('size') if content_data.get('size') is not None else content_data.get('fileSize')
    mime = str(content_data.get('mime') or content_data.get('fileMime') or '').strip()
    return {'key': key, 'name': name, 'size': _safe_int(size_val), 'mime': mime}


def extract_resource_key(msg_type: int, content_data: dict) -> str:
    if not content_data:
        return ''
    if msg_type in (5, 2, 4):
        imgs = extract_images(msg_type, content_data)
        return imgs[0].get('key', '') if imgs else ''
    if msg_type in (3, 15, 7, 10):
        return content_data.get('key', '')
    return ''


def detect_image_ext(data: bytes, content_type: str = '') -> str:
    """优先按文件头魔数识别图片格式,避免服务端返回 octet-stream 时后缀不对。"""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if data.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return '.gif'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return '.webp'
    if data.startswith(b'BM'):
        return '.bmp'
    ct = (content_type or '').split(';')[0].strip().lower()
    if ct.startswith('image/'):
        ext = mimetypes.guess_extension(ct) or ''
        return '.jpg' if ext == '.jpe' else (ext or '.png')
    return ''


def _decrypt_image_bytes(data: bytes, crypto: dict) -> bytes:
    """飞书加密图片(AES-256-GCM / AES-CTR)。如果数据本身已是明文图片则直接原样返回。"""
    if not crypto or detect_image_ext(data):
        return data
    key = crypto.get('key')
    iv = crypto.get('iv')
    if not isinstance(key, (bytes, bytearray)) or not isinstance(iv, (bytes, bytearray)) or not key or not iv:
        return data
    extra = crypto.get('extra') or b''
    ctype = int(crypto.get('type') or 1)
    if ctype == 1:
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            return AESGCM(bytes(key)).decrypt(bytes(iv), data, bytes(extra) if extra else None)
        except ImportError:
            pass
        try:
            from Crypto.Cipher import AES
            if len(data) <= 16:
                raise ValueError('加密数据长度不足')
            cipher = AES.new(bytes(key), AES.MODE_GCM, nonce=bytes(iv))
            if extra:
                cipher.update(bytes(extra))
            return cipher.decrypt_and_verify(data[:-16], data[-16:])
        except ImportError:
            raise ValueError('收到加密图片,但未安装解密库(请执行 pip install cryptography)')
    if ctype == 2:
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            dec = Cipher(algorithms.AES(bytes(key)), modes.CTR(bytes(iv))).decryptor()
            return dec.update(data) + dec.finalize()
        except ImportError:
            pass
        try:
            from Crypto.Cipher import AES
            cipher = AES.new(bytes(key), AES.MODE_CTR, nonce=b'', initial_value=bytes(iv))
            return cipher.decrypt(data)
        except ImportError:
            raise ValueError('收到加密图片,但未安装解密库(请执行 pip install cryptography)')
    raise ValueError(f'暂不支持的图片加密类型: {ctype}')


def media_dir(account_id: str = None, chat_id: str = '') -> Path:
    base = accounts.home_of(account_id) / 'media'
    if chat_id:
        return base / _SAFE_NAME.sub('_', str(chat_id))
    return base


def download(auth: LarkAuth, url: str, out_path: str=None, max_bytes: int=200 * 1024 * 1024, use_cookies: bool=True):
    cookies = auth.cookies if use_cookies else None
    with requests.get(url, cookies=cookies, timeout=60, stream=True) as r:
        r.raise_for_status()
        content_type = r.headers.get('content-type', '')
        cl = r.headers.get('content-length')
        if cl and str(cl).strip().isdigit() and int(str(cl).strip()) > max_bytes:
            raise ValueError('文件过大')
        if not out_path:
            buf = b''
            for chunk in r.iter_content(1 << 16):
                if not chunk:
                    continue
                buf += chunk
                if len(buf) > max_bytes:
                    raise ValueError('文件过大')
            return (buf, content_type)
        n = 0
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, 'wb') as f:
            for chunk in r.iter_content(1 << 16):
                if not chunk:
                    continue
                f.write(chunk)
                n += len(chunk)
                if n > max_bytes:
                    raise ValueError('文件过大')
        return (out_path, content_type, n)


def _fetch_image_bytes(auth: LarkAuth, msg_id: str, chat_id: str, spec: dict, max_bytes: int) -> tuple:
    key = spec.get('key') or ''
    urls = []
    if key:
        urls.append((message_resource_url(msg_id, key, chat_id, host=auth.region.file_host), True))
    file_host = urlparse(auth.region.file_host).hostname
    for u in (spec.get('urls') or []):
        same_host = bool(file_host and urlparse(u).hostname == file_host)
        urls.append((u, same_host))
    last_err = None
    for url, with_cookies in urls:
        try:
            data, content_type = download(auth, url, out_path=None, max_bytes=max_bytes, use_cookies=with_cookies)
            data = _decrypt_image_bytes(data, spec.get('crypto'))
            ext = detect_image_ext(data, content_type)
            if not ext:
                raise ValueError(f'下载内容不是有效图片 (content-type={content_type or "unknown"}, {len(data)} bytes)')
            return data, ext
        except Exception as e:
            last_err = e
    raise last_err or ValueError('没有可用的图片下载地址')


def download_message_images(auth: LarkAuth, msg: dict, account_id: str=None, max_images: int=MAX_AUTO_IMAGES, max_bytes: int=MAX_AUTO_IMAGE_BYTES) -> list:
    """下载一条消息里的图片到本地目录,返回 [{path, key, width, height, alt, size}] 或带 error 的失败项。"""
    specs = msg.get('_raw_images') or extract_images(msg.get('msg_type', 0), msg.get('content_data') or {})
    if not specs:
        return []
    msg_id = str(msg.get('msg_id') or '')
    chat_id = str(msg.get('chat_id') or '')
    out_dir = media_dir(account_id or auth.account_id, chat_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_mid = _SAFE_NAME.sub('_', msg_id) or 'msg'
    results = []
    for idx, spec in enumerate(specs[:max_images], 1):
        key = spec.get('key') or ''
        entry = {'key': key, 'alt': spec.get('alt') or '', 'width': int(spec.get('width') or 0), 'height': int(spec.get('height') or 0)}
        existing = list(out_dir.glob(f'{safe_mid}_{idx}.*'))
        if existing and existing[0].is_file() and existing[0].stat().st_size > 0:
            entry['path'] = str(existing[0])
            entry['size'] = existing[0].stat().st_size
            results.append(entry)
            continue
        try:
            data, ext = _fetch_image_bytes(auth, msg_id, chat_id, spec, max_bytes=max_bytes)
            dest = out_dir / f'{safe_mid}_{idx}{ext}'
            tmp = dest.with_suffix(dest.suffix + '.tmp')
            tmp.write_bytes(data)
            os.replace(tmp, dest)
            entry['path'] = str(dest)
            entry['size'] = len(data)
            logger.info(f'已下载图片: {dest} ({len(data)} bytes)')
        except Exception as e:
            logger.warning(f'下载图片失败 msg={msg_id} key={key}: {e}')
            entry['error'] = str(e)
        results.append(entry)
    return results


def download_message_file(
    auth: LarkAuth,
    msg: dict,
    account_id: str = None,
    max_bytes: int = MAX_AUTO_FILE_MB * 1024 * 1024,
) -> dict:
    """下载单条 FILE 消息的附件并执行安全解压/文档解析，返回包含本地路径与解析元信息的字典。"""
    spec = extract_file(msg.get('msg_type', 0), msg.get('content_data') or {})
    if not spec:
        return {}
    entry = {
        'key': spec['key'],
        'name': spec['name'],
        'size': spec['size'],
        'mime': spec['mime'],
        'path': '',
        'kind': '',
        'parsed_text': '',
        'extracted_dir': '',
        'entries': [],
        'extracted_images': [],
        'truncated': False,
        'note': '',
        'error': '',
    }
    if max_bytes > 0 and spec['size'] > max_bytes:
        size_mb = spec['size'] / (1024 * 1024)
        limit_mb = max_bytes / (1024 * 1024)
        entry['error'] = f'文件过大（{size_mb:.1f} MB），超过自动下载上限 {limit_mb:.0f} MB，已跳过自动下载'
        logger.info(f'跳过过大文件 msg={msg.get("msg_id")} name={spec["name"]} size={spec["size"]} > {max_bytes}')
        return entry

    msg_id = str(msg.get('msg_id') or '')
    chat_id = str(msg.get('chat_id') or '')
    out_dir = media_dir(account_id or auth.account_id, chat_id) / 'files'
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_mid = _SAFE_NAME.sub('_', msg_id) or 'msg'
    safe_name = _safe_filename(spec['name'])
    dest = out_dir / f'{safe_mid}_{safe_name}'

    if dest.is_file() and dest.stat().st_size > 0:
        entry['size'] = dest.stat().st_size
    else:
        url = message_resource_url(msg_id, spec['key'], chat_id, host=auth.region.file_host)
        tmp = dest.with_name(dest.name + '.tmp')
        try:
            _, _, n = download(auth, url, out_path=str(tmp), max_bytes=max_bytes, use_cookies=True)
            os.replace(tmp, dest)
            entry['size'] = n
            logger.info(f'已下载文件: {dest} ({n} bytes)')
        except Exception as e:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            logger.warning(f'下载文件失败 msg={msg_id} key={spec["key"]}: {e}')
            entry['error'] = str(e)
            return entry

    entry['path'] = str(dest)
    prep = files.prepare_downloaded_file(dest)
    for field in ('kind', 'parsed_text', 'extracted_dir', 'entries', 'extracted_images', 'truncated', 'note', 'error'):
        if field in prep:
            entry[field] = prep[field]
    return entry


def cleanup_media(
    account_id: str = None,
    retention_days: int = 7,
    clear_all: bool = False,
    now: float = None,
) -> dict:
    """安全清理指定账号 media 目录下的过期或全部缓存文件（绝不跟随软链接，绝不越界）。"""
    result = {'removed_files': 0, 'removed_dirs': 0, 'freed_bytes': 0}
    base = media_dir(account_id)
    if not base.exists() or base.is_symlink() or not base.is_dir():
        return result
    if not clear_all and retention_days <= 0:
        return result

    now_ts = float(now if now is not None else time.time())
    cutoff = now_ts - retention_days * 86400
    base_resolved = base.resolve()

    for root, dirnames, filenames in os.walk(base, topdown=False, followlinks=False):
        root_p = Path(root)
        try:
            if not root_p.resolve().is_relative_to(base_resolved):
                continue
        except OSError:
            continue

        for fname in filenames:
            fp = root_p / fname
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                if clear_all or st.st_mtime < cutoff:
                    try:
                        fp.unlink(missing_ok=True)
                        result['removed_files'] += 1
                    except OSError:
                        pass
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if clear_all or st.st_mtime < cutoff:
                try:
                    fp.unlink()
                    result['removed_files'] += 1
                    result['freed_bytes'] += st.st_size
                except OSError:
                    pass

        for dname in dirnames:
            dp = root_p / dname
            try:
                if dp.is_symlink():
                    continue
                if not dp.resolve().is_relative_to(base_resolved):
                    continue
                if not any(dp.iterdir()):
                    dp.rmdir()
                    result['removed_dirs'] += 1
            except OSError:
                pass

    return result


def media_disk_usage(account_id: str = None) -> dict:
    """统计指定账号 media 目录下的文件数与总字节数（不跟随软链接）。"""
    base = media_dir(account_id)
    if not base.exists() or base.is_symlink() or not base.is_dir():
        return {'files': 0, 'bytes': 0}
    total_files = 0
    total_bytes = 0
    for root, _, filenames in os.walk(base, followlinks=False):
        root_p = Path(root)
        for fname in filenames:
            try:
                st = os.lstat(root_p / fname)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total_files += 1
                total_bytes += st.st_size
    return {'files': total_files, 'bytes': total_bytes}


def download_message_resource(auth: LarkAuth, msg: dict, out_path: str=None):
    key = extract_resource_key(msg.get('msg_type', 0), msg.get('content_data') or {})
    if not key:
        raise ValueError('该消息没有可下载的资源')
    url = message_resource_url(msg['msg_id'], key, msg['chat_id'], host=auth.region.file_host)
    logger.info(f'下载资源: {url}')
    return download(auth, url, out_path)


# ---- 上传(发图片、文件前先上传拿到 key) ----
# 接口在文件主机上,带登录 cookie,请求和响应是 lark.pan 里的 protobuf:
#   图片: POST /api/image,表单字段 image,响应的 key 是图片 key
#   文件: /upload/create 拿到 uploadId(就是文件 key) -> 逐块 /upload/part -> /upload/complete
UPLOAD_PART_SIZE = 4 * 1024 * 1024
MAX_UPLOAD = 100 * 1024 * 1024
_KEY = re.compile(r'[\w\-.]{1,200}')


class UploadError(Exception):
    pass


def _pan():
    from .proto.gateway import _lark_all
    return _lark_all().pan


def _post(auth: LarkAuth, path: str, what: str, content_type: str = '', **kwargs) -> bytes:
    headers = {'origin': auth.region.web_origin, 'referer': auth.region.web_origin + '/',
               'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36'}
    if content_type:
        headers['content-type'] = content_type
    try:
        r = requests.post(auth.region.file_host + path, cookies=auth.cookies, headers=headers, timeout=120, **kwargs)
    except requests.RequestException as e:
        raise UploadError(f'{what}失败: {e}') from e
    if r.status_code != 200:
        raise UploadError(f'{what}失败: HTTP {r.status_code}')
    return r.content


def upload_image(auth: LarkAuth, path: str) -> str:
    """上传一张图片,返回图片 key。"""
    data = Path(path).read_bytes()
    if len(data) > MAX_UPLOAD:
        raise UploadError('图片太大')
    mime = mimetypes.guess_type(path)[0] or 'application/octet-stream'
    resp = _pan().PutFileResponse.FromString(_post(auth, '/api/image', '上传图片', files={'image': (Path(path).name, data, mime)}))
    if not _KEY.fullmatch(resp.key or ''):
        raise UploadError('上传图片失败: 响应里没有图片 key')
    return resp.key


def upload_file(auth: LarkAuth, path: str) -> dict:
    """分块上传一个文件,返回 {'key', 'name', 'size', 'mime'}。"""
    p = Path(path)
    size = p.stat().st_size
    if size <= 0:
        raise UploadError('不能上传空文件')
    if size > MAX_UPLOAD:
        raise UploadError('文件太大(上限 100MB)')
    name, mime = p.name, mimetypes.guess_type(path)[0] or ''
    pan = _pan()
    created = pan.CreateFileUploadResponse.FromString(_post(
        auth, '/upload/create', '创建上传', 'application/x-protobuf',
        data=pan.CreateFileUploadRequest(fileType=1, fileName=name, fileSize=size).SerializeToString()))
    upload_id = created.uploadId
    if not _KEY.fullmatch(upload_id or ''):
        raise UploadError('创建上传失败: 响应里没有 uploadId')
    complete = pan.CompleteFileUploadRequest(uploadId=upload_id, fileType=1, fileName=name, mime=mime)
    with p.open('rb') as f:
        part_id = 0
        while True:
            chunk = f.read(UPLOAD_PART_SIZE)
            if not chunk:
                break
            part_id += 1
            part = pan.UploadFilePartResponse.FromString(_post(
                auth, '/upload/part', f'上传第 {part_id} 块', 'application/octet-stream',
                params={'upload_id': upload_id, 'part_id': part_id}, data=chunk))
            crc = zlib.crc32(chunk)
            if part.partId != part_id or part.crc32 != crc:
                raise UploadError(f'上传第 {part_id} 块失败: 校验和不一致')
            complete.partToCrc32[part_id] = crc
    result = pan.CompleteFileUploadResponse.FromString(_post(
        auth, '/upload/complete', '完成上传', 'application/x-protobuf', data=complete.SerializeToString()))
    if result.code != 0:
        raise UploadError(f'完成上传失败: code={result.code}')
    return {'key': upload_id, 'name': name, 'size': size, 'mime': mime}
