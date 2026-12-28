"""安全、确定性的本地文件、压缩包与常见办公文档预处理模块。

职责：
1. 非 UTF-8 文本/日志/CSV/代码文件自动转存为 UTF-8（<stem>.utf8.txt）
2. DOCX / XLSX / XLSM / XLS / PDF 提取纯文本（<stem>.parsed.txt）
3. ZIP / TAR / GZ / RAR / 7Z 安全解压（防 Zip Slip、防软链/硬链、防 Zip Bomb）
   并自动解析压缩包内的办公文档、非 UTF-8 文本，以及收集其中的图片供 Agent 视觉查看
"""
import gzip
import os
import re
import shutil
import stat
import subprocess
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from loguru import logger

TEXT_EXTS = {
    '.txt', '.log', '.csv', '.tsv', '.json', '.jsonl', '.xml', '.yaml', '.yml',
    '.md', '.ini', '.cfg', '.conf', '.html', '.htm', '.sql', '.py', '.js',
    '.ts', '.tsx', '.go', '.java', '.sh', '.bat', '.ps1', '.properties',
}
IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp'}
BINARY_EXTS = {'.exe', '.msi', '.dll', '.so', '.dmg', '.iso', '.bin'}
DOC_EXTS = {'.docx', '.xlsx', '.xlsm', '.xls', '.pdf'}
ARCHIVE_TEXT_EXTS = {'.txt', '.log', '.csv'}
TAR_MULTI_EXTS = ('.tar.gz', '.tar.bz2', '.tar.xz')
TAR_SINGLE_EXTS = {'.tar', '.tgz', '.tbz2', '.txz'}

MAX_UTF8_CHECK_BYTES = 256 * 1024
MAX_TEXT_CONVERT_BYTES = 512 * 1024
MAX_PARSED_TEXT_BYTES = 200 * 1024
MAX_SHEET_ROWS = 500
MAX_SHEET_SCAN_ROWS = 5000
MAX_PDF_PAGES = 100
MAX_DOCX_XML_BYTES = 20 * 1024 * 1024
MAX_ENTRIES = 60
MAX_ARCHIVE_AUTO_PARSE = 10
MAX_ARCHIVE_IMAGES = 5
MAX_EXTRACTED_IMAGE_BYTES = 20 * 1024 * 1024
EXT_TOOL_TIMEOUT = 30

W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
_WIN_DRIVE_RE = re.compile(r'^[A-Za-z]:')


def _empty_result(kind: str = 'other') -> dict:
    return {
        'kind': kind,
        'parsed_text': '',
        'extracted_dir': '',
        'entries': [],
        'extracted_images': [],
        'truncated': False,
        'note': '',
        'error': '',
    }


def _append_note(res: dict, msg: str):
    msg = (msg or '').strip()
    if not msg:
        return
    if res['note']:
        res['note'] += '；' + msg
    else:
        res['note'] = msg


def _truncate_utf8(text: str, max_bytes: int) -> tuple:
    encoded = text.encode('utf-8')
    if len(encoded) <= max_bytes:
        return text, False
    return encoded[:max_bytes].decode('utf-8', errors='ignore'), True


def _atomic_write_text(dest: Path, text: str):
    tmp = dest.with_name(dest.name + '.tmp')
    try:
        tmp.write_text(text, encoding='utf-8')
        os.replace(tmp, dest)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _archive_stem(path: Path) -> str:
    lower = path.name.lower()
    for multi in TAR_MULTI_EXTS:
        if lower.endswith(multi):
            return path.name[:-len(multi)] or 'archive'
    return path.stem or 'archive'


def _is_valid_utf8(path: Path) -> bool:
    with open(path, 'rb') as fp:
        sample = fp.read(MAX_UTF8_CHECK_BYTES)
    if not sample:
        return True
    if sample.startswith((b'\xff\xfe', b'\xfe\xff')):
        return False
    try:
        sample.decode('utf-8')
        return True
    except UnicodeDecodeError as e:
        if len(sample) == MAX_UTF8_CHECK_BYTES and e.start >= len(sample) - 4:
            try:
                sample[:e.start].decode('utf-8')
                return True
            except UnicodeDecodeError:
                return False
        return False


def _decode_non_utf8(raw: bytes, was_truncated: bool) -> str:
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        data = raw[:-1] if (was_truncated and len(raw) % 2 == 1) else raw
        try:
            return data.decode('utf-16')
        except UnicodeDecodeError:
            return data.decode('utf-16', errors='replace')
    if len(raw) >= 4:
        head = raw[:512]
        half = max(1, len(head) // 2)
        even_zeros = sum(1 for b in head[0::2] if b == 0)
        odd_zeros = sum(1 for b in head[1::2] if b == 0)
        if odd_zeros / half > 0.6 and even_zeros / half < 0.1:
            data = raw[:-1] if (was_truncated and len(raw) % 2 == 1) else raw
            try:
                return data.decode('utf-16-le')
            except UnicodeDecodeError:
                pass
        if even_zeros / half > 0.6 and odd_zeros / half < 0.1:
            data = raw[:-1] if (was_truncated and len(raw) % 2 == 1) else raw
            try:
                return data.decode('utf-16-be')
            except UnicodeDecodeError:
                pass
    for enc in ('gb18030', 'gbk'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError as e:
            if was_truncated and e.start >= len(raw) - 4:
                try:
                    return raw[:e.start].decode(enc)
                except UnicodeDecodeError:
                    continue
    return raw.decode('gb18030', errors='replace')


def _process_text(path: Path, res: dict):
    res['kind'] = 'text'
    if _is_valid_utf8(path):
        return
    file_size = path.stat().st_size
    was_truncated = file_size > MAX_TEXT_CONVERT_BYTES
    with open(path, 'rb') as fp:
        raw = fp.read(MAX_TEXT_CONVERT_BYTES)
    text = _decode_non_utf8(raw, was_truncated)
    text, utf8_cut = _truncate_utf8(text, MAX_TEXT_CONVERT_BYTES)
    out = path.parent / f'{path.stem}.utf8.txt'
    _atomic_write_text(out, text)
    res['parsed_text'] = str(out)
    res['truncated'] = bool(was_truncated or utf8_cut)
    _append_note(res, '已从非 UTF-8 编码转为 UTF-8 文本')


def _docx_paragraph_text(p_elem) -> str:
    parts = []
    t_tag = f'{{{W_NS}}}t'
    tab_tag = f'{{{W_NS}}}tab'
    br_tag = f'{{{W_NS}}}br'
    cr_tag = f'{{{W_NS}}}cr'
    for elem in p_elem.iter():
        if elem.tag == t_tag and elem.text:
            parts.append(elem.text)
        elif elem.tag == tab_tag:
            parts.append('\t')
        elif elem.tag in (br_tag, cr_tag):
            parts.append('\n')
    return ''.join(parts).strip()


def _docx_walk_block(elem, lines: list):
    p_tag = f'{{{W_NS}}}p'
    tbl_tag = f'{{{W_NS}}}tbl'
    tr_tag = f'{{{W_NS}}}tr'
    tc_tag = f'{{{W_NS}}}tc'
    sdt_tag = f'{{{W_NS}}}sdt'
    sdt_content_tag = f'{{{W_NS}}}sdtContent'
    if elem.tag == p_tag:
        text = _docx_paragraph_text(elem)
        if text:
            lines.append(text)
    elif elem.tag == tbl_tag:
        for tr in elem.findall(tr_tag):
            row_cells = []
            for tc in tr.findall(tc_tag):
                cell_parts = []
                for p in tc.iter(p_tag):
                    pt = _docx_paragraph_text(p)
                    if pt:
                        cell_parts.append(pt)
                row_cells.append(' '.join(cell_parts))
            if any(row_cells):
                lines.append(' | '.join(row_cells))
    elif elem.tag == sdt_tag:
        content = elem.find(sdt_content_tag)
        if content is not None:
            for child in content:
                _docx_walk_block(child, lines)


def _process_docx(path: Path, res: dict):
    res['kind'] = 'docx'
    with zipfile.ZipFile(path, 'r') as zf:
        if 'word/document.xml' not in zf.namelist():
            res['error'] = '无效 DOCX 文件：缺少 word/document.xml'
            return
        chunks = []
        total = 0
        with zf.open('word/document.xml', 'r') as fp:
            while True:
                chunk = fp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOCX_XML_BYTES:
                    res['error'] = 'DOCX 正文 XML 过大，已跳过解析'
                    res['truncated'] = True
                    return
                chunks.append(chunk)
    xml_bytes = b''.join(chunks)
    root = ET.fromstring(xml_bytes)
    body = root.find(f'{{{W_NS}}}body')
    lines = []
    container = body if body is not None else root
    for child in container:
        _docx_walk_block(child, lines)
    text = '\n'.join(lines).strip()
    if not text:
        _append_note(res, 'DOCX 未提取到可识别正文文本')
        return
    text, cut = _truncate_utf8(text, MAX_PARSED_TEXT_BYTES)
    out = path.parent / f'{path.stem}.parsed.txt'
    _atomic_write_text(out, text)
    res['parsed_text'] = str(out)
    res['truncated'] = cut


def _format_cell(val) -> str:
    if val is None:
        return ''
    return str(val).replace('\t', ' ').replace('\r', ' ').replace('\n', ' ').strip()


def _process_xlsx(path: Path, res: dict):
    res['kind'] = 'xlsx'
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    lines = []
    byte_count = 0
    truncated = False
    try:
        for name in wb.sheetnames:
            header = f'=== Sheet: {name} ==='
            h_bytes = len(header.encode('utf-8')) + 1
            if byte_count + h_bytes > MAX_PARSED_TEXT_BYTES:
                truncated = True
                break
            lines.append(header)
            byte_count += h_bytes
            ws = wb[name]
            emitted = 0
            scanned = 0
            for row in ws.iter_rows(values_only=True):
                scanned += 1
                if scanned > MAX_SHEET_SCAN_ROWS:
                    truncated = True
                    break
                cells = [_format_cell(c) for c in row]
                if not any(cells):
                    continue
                if emitted >= MAX_SHEET_ROWS:
                    truncated = True
                    break
                while cells and cells[-1] == '':
                    cells.pop()
                line = '\t'.join(cells)
                l_bytes = len(line.encode('utf-8')) + 1
                if byte_count + l_bytes > MAX_PARSED_TEXT_BYTES:
                    truncated = True
                    break
                lines.append(line)
                byte_count += l_bytes
                emitted += 1
            if truncated and byte_count >= MAX_PARSED_TEXT_BYTES:
                break
    finally:
        wb.close()

    text = '\n'.join(lines).strip()
    if not text:
        _append_note(res, '表格未提取到文本内容')
        return
    text, cut = _truncate_utf8(text, MAX_PARSED_TEXT_BYTES)
    out = path.parent / f'{path.stem}.parsed.txt'
    _atomic_write_text(out, text)
    res['parsed_text'] = str(out)
    res['truncated'] = bool(truncated or cut)


def _process_xls(path: Path, res: dict):
    res['kind'] = 'xls'
    import xlrd

    wb = xlrd.open_workbook(str(path))
    lines = []
    byte_count = 0
    truncated = False
    try:
        for sheet in wb.sheets():
            header = f'=== Sheet: {sheet.name} ==='
            h_bytes = len(header.encode('utf-8')) + 1
            if byte_count + h_bytes > MAX_PARSED_TEXT_BYTES:
                truncated = True
                break
            lines.append(header)
            byte_count += h_bytes
            emitted = 0
            for rx in range(sheet.nrows):
                if rx >= MAX_SHEET_SCAN_ROWS:
                    truncated = True
                    break
                cells = [_format_cell(sheet.cell_value(rx, cx)) for cx in range(sheet.ncols)]
                if not any(cells):
                    continue
                if emitted >= MAX_SHEET_ROWS:
                    truncated = True
                    break
                while cells and cells[-1] == '':
                    cells.pop()
                line = '\t'.join(cells)
                l_bytes = len(line.encode('utf-8')) + 1
                if byte_count + l_bytes > MAX_PARSED_TEXT_BYTES:
                    truncated = True
                    break
                lines.append(line)
                byte_count += l_bytes
                emitted += 1
            if truncated and byte_count >= MAX_PARSED_TEXT_BYTES:
                break
    finally:
        if hasattr(wb, 'release_resources'):
            wb.release_resources()

    text = '\n'.join(lines).strip()
    if not text:
        _append_note(res, 'XLS 表格未提取到文本内容')
        return
    text, cut = _truncate_utf8(text, MAX_PARSED_TEXT_BYTES)
    out = path.parent / f'{path.stem}.parsed.txt'
    _atomic_write_text(out, text)
    res['parsed_text'] = str(out)
    res['truncated'] = bool(truncated or cut)


def _process_pdf(path: Path, res: dict):
    res['kind'] = 'pdf'
    from pypdf import PdfReader

    parts = []
    byte_count = 0
    truncated = False
    with open(path, 'rb') as fp:
        reader = PdfReader(fp)
        if reader.is_encrypted:
            try:
                ok = reader.decrypt('')
                if not ok:
                    _append_note(res, 'PDF 已加密，无法自动提取文本')
                    return
            except Exception:
                _append_note(res, 'PDF 已加密，无法自动提取文本')
                return
        total_pages = len(reader.pages)
        if total_pages > MAX_PDF_PAGES:
            truncated = True
        for idx, page in enumerate(reader.pages[:MAX_PDF_PAGES], 1):
            page_text = (page.extract_text() or '').strip()
            if not page_text:
                continue
            block = f'--- Page {idx} ---\n{page_text}'
            b_len = len(block.encode('utf-8')) + 2
            if byte_count + b_len > MAX_PARSED_TEXT_BYTES:
                rem = MAX_PARSED_TEXT_BYTES - byte_count
                if rem > 64:
                    clipped, _ = _truncate_utf8(block, rem)
                    parts.append(clipped)
                truncated = True
                break
            parts.append(block)
            byte_count += b_len

    text = '\n\n'.join(parts).strip()
    if not text:
        _append_note(res, 'PDF 未提取到正文文本（可能是扫描件图片）')
        res['truncated'] = truncated
        return
    text, cut = _truncate_utf8(text, MAX_PARSED_TEXT_BYTES)
    out = path.parent / f'{path.stem}.parsed.txt'
    _atomic_write_text(out, text)
    res['parsed_text'] = str(out)
    res['truncated'] = bool(truncated or cut)


def _safe_rel_path(raw_name: str, extract_dir: Path):
    """校验归档内成员路径，严格拦截绝对路径、盘符、.. 越界及中间软链接。"""
    if not raw_name or '\x00' in raw_name:
        return None
    norm = raw_name.replace('\\', '/')
    if norm.startswith('/') or norm.startswith('~') or _WIN_DRIVE_RE.match(norm):
        return None
    parts = []
    for seg in norm.split('/'):
        if seg == '' or seg == '.':
            continue
        if seg == '..' or ':' in seg:
            return None
        parts.append(seg)
    if not parts:
        return None
    rel = Path(*parts)
    base_resolved = extract_dir.resolve()
    target = extract_dir / rel
    try:
        target_resolved = target.resolve()
    except OSError:
        return None
    if target_resolved == base_resolved or not target_resolved.is_relative_to(base_resolved):
        return None
    cur = extract_dir
    for seg in parts[:-1]:
        cur = cur / seg
        if cur.is_symlink():
            return None
    return rel


def _decode_zip_filename(info: zipfile.ZipInfo) -> str:
    if info.flag_bits & 0x800:
        return info.filename
    raw = info.filename.encode('cp437', errors='ignore')
    for enc in ('utf-8', 'gb18030'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return info.filename


def _stream_copy_limited(src, target: Path, remaining: int) -> tuple:
    """按字节流上限拷贝到目标文件，超限时删除半截文件并返回 (written, hit_limit)。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    hit_limit = False
    try:
        with open(target, 'wb') as dst:
            while True:
                to_read = min(65536, remaining - written + 1)
                if to_read <= 0:
                    hit_limit = True
                    break
                chunk = src.read(to_read)
                if not chunk:
                    break
                if written + len(chunk) > remaining:
                    hit_limit = True
                    break
                dst.write(chunk)
                written += len(chunk)
    except Exception:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if hit_limit:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        return 0, True
    return written, False


def _post_process_extracted(extract_dir: Path, extracted: list, res: dict, unsafe_skipped: int = 0):
    res['extracted_dir'] = str(extract_dir)
    entries = []
    seen_entries = set()
    for rel_str, _ in extracted:
        if len(entries) >= MAX_ENTRIES:
            break
        if rel_str not in seen_entries:
            seen_entries.add(rel_str)
            entries.append(rel_str)

    extracted_images = []
    for rel_str, fp in extracted:
        if len(extracted_images) >= MAX_ARCHIVE_IMAGES:
            break
        if fp.suffix.lower() in IMAGE_EXTS and fp.is_file():
            try:
                sz = fp.stat().st_size
            except OSError:
                continue
            if 0 < sz <= MAX_EXTRACTED_IMAGE_BYTES:
                extracted_images.append({
                    'path': str(fp),
                    'name': fp.name,
                    'alt': rel_str,
                    'size': sz,
                    'key': '',
                    'width': 0,
                    'height': 0,
                })

    # 办公文档优先于普通文本，避免大量 UTF-8 文本挤占自动解析名额
    doc_candidates = [(rel, fp) for rel, fp in extracted if fp.suffix.lower() in DOC_EXTS]
    text_candidates = [(rel, fp) for rel, fp in extracted if fp.suffix.lower() in ARCHIVE_TEXT_EXTS]
    parsed_count = 0
    for _, fp in (doc_candidates + text_candidates[:40]):
        if parsed_count >= MAX_ARCHIVE_AUTO_PARSE:
            break
        if not fp.is_file():
            continue
        sub = prepare_downloaded_file(fp)
        if sub.get('parsed_text'):
            parsed_count += 1
            try:
                p_rel = Path(sub['parsed_text']).relative_to(extract_dir).as_posix()
            except ValueError:
                p_rel = Path(sub['parsed_text']).name
            if p_rel not in seen_entries and len(entries) < MAX_ENTRIES:
                seen_entries.add(p_rel)
                entries.append(p_rel)

    res['entries'] = entries
    res['extracted_images'] = extracted_images
    if unsafe_skipped:
        _append_note(res, f'已拦截 {unsafe_skipped} 个不安全压缩包路径或符号链接')
    if res['truncated']:
        _append_note(res, '压缩包内容超过安全解压上限，已截断')
    if parsed_count:
        _append_note(res, f'已自动解析压缩包内 {parsed_count} 个文档/非 UTF-8 文本')


def _process_zip(path: Path, res: dict, max_extract_bytes: int, max_extract_files: int):
    res['kind'] = 'archive'
    extract_dir = path.parent / f'{_archive_stem(path)}_extracted'
    extract_dir.mkdir(parents=True, exist_ok=True)
    extracted = []
    total_bytes = 0
    unsafe_skipped = 0

    with zipfile.ZipFile(path, 'r') as zf:
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK or mode in (stat.S_IFIFO, stat.S_IFCHR, stat.S_IFBLK, stat.S_IFSOCK):
                unsafe_skipped += 1
                continue
            decoded_name = _decode_zip_filename(info)
            if info.is_dir():
                if _safe_rel_path(decoded_name.rstrip('/'), extract_dir) is None and decoded_name.strip('/\\'):
                    unsafe_skipped += 1
                continue
            rel = _safe_rel_path(decoded_name, extract_dir)
            if rel is None:
                unsafe_skipped += 1
                continue
            if len(extracted) >= max_extract_files:
                res['truncated'] = True
                break
            remaining = max_extract_bytes - total_bytes
            if remaining <= 0:
                res['truncated'] = True
                break
            target = extract_dir / rel
            with zf.open(info, 'r') as src:
                written, hit_limit = _stream_copy_limited(src, target, remaining)
            if hit_limit:
                res['truncated'] = True
                break
            total_bytes += written
            extracted.append((rel.as_posix(), target))

    _post_process_extracted(extract_dir, extracted, res, unsafe_skipped=unsafe_skipped)


def _process_tar(path: Path, res: dict, max_extract_bytes: int, max_extract_files: int):
    res['kind'] = 'archive'
    extract_dir = path.parent / f'{_archive_stem(path)}_extracted'
    extract_dir.mkdir(parents=True, exist_ok=True)
    extracted = []
    total_bytes = 0
    unsafe_skipped = 0

    with tarfile.open(str(path), mode='r:*') as tf:
        for member in tf:
            if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo() or member.isdev():
                unsafe_skipped += 1
                continue
            if member.isdir():
                if member.name.strip('/\\.') and _safe_rel_path(member.name.rstrip('/'), extract_dir) is None:
                    unsafe_skipped += 1
                continue
            if not member.isfile():
                continue
            rel = _safe_rel_path(member.name, extract_dir)
            if rel is None:
                unsafe_skipped += 1
                continue
            if len(extracted) >= max_extract_files:
                res['truncated'] = True
                break
            remaining = max_extract_bytes - total_bytes
            if remaining <= 0:
                res['truncated'] = True
                break
            src = tf.extractfile(member)
            if src is None:
                continue
            target = extract_dir / rel
            with src:
                written, hit_limit = _stream_copy_limited(src, target, remaining)
            if hit_limit:
                res['truncated'] = True
                break
            total_bytes += written
            extracted.append((rel.as_posix(), target))

    _post_process_extracted(extract_dir, extracted, res, unsafe_skipped=unsafe_skipped)


def _process_gz(path: Path, res: dict, max_extract_bytes: int):
    res['kind'] = 'archive'
    extract_dir = path.parent / f'{_archive_stem(path)}_extracted'
    extract_dir.mkdir(parents=True, exist_ok=True)
    inner_name = path.stem or 'content'
    rel = _safe_rel_path(inner_name, extract_dir) or Path('content')
    target = extract_dir / rel
    extracted = []
    with gzip.open(path, 'rb') as src:
        _, hit_limit = _stream_copy_limited(src, target, max_extract_bytes)
    if hit_limit:
        res['truncated'] = True
    else:
        extracted.append((rel.as_posix(), target))
    _post_process_extracted(extract_dir, extracted, res)


def _find_external_extractor(ext: str):
    candidates = ['7z', '7za'] if ext == '.7z' else ['7z', '7za', 'unrar']
    for name in candidates:
        found = shutil.which(name)
        if found:
            return name, found
    for win_path in (r'C:\Program Files\7-Zip\7z.exe', r'C:\Program Files (x86)\7-Zip\7z.exe'):
        if os.path.isfile(win_path):
            return '7z', win_path
    return '', ''


def _check_7z_listing_safe(tool_path: str, path: Path, extract_dir: Path) -> bool:
    """对 7z 归档做提取前列表预检，提前拦截路径穿越或符号链接条目。"""
    try:
        proc = subprocess.run(
            [tool_path, 'l', '-slt', '-p', str(path)],
            capture_output=True,
            timeout=15,
            creationflags=NO_WINDOW,
        )
    except Exception:
        return True
    if proc.returncode != 0:
        return True
    text = (proc.stdout or b'').decode('utf-8', errors='replace')
    in_entries = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith('----------'):
            in_entries = True
            continue
        if not in_entries:
            continue
        if s.startswith('Path = '):
            member_path = s[7:].strip()
            if member_path and _safe_rel_path(member_path, extract_dir) is None:
                return False
        elif s.startswith('Symbolic Link = ') and s[16:].strip():
            return False
    return True


def _process_external_archive(path: Path, ext: str, res: dict, max_extract_bytes: int, max_extract_files: int):
    res['kind'] = 'archive'
    tool_kind, tool_path = _find_external_extractor(ext)
    if not tool_path:
        _append_note(res, '已保存原文件（本机未安装 7z/unrar，暂无法自动解压）')
        return
    extract_dir = path.parent / f'{_archive_stem(path)}_extracted'
    extract_dir.mkdir(parents=True, exist_ok=True)
    if tool_kind in ('7z', '7za'):
        if not _check_7z_listing_safe(tool_path, path, extract_dir):
            shutil.rmtree(extract_dir, ignore_errors=True)
            _append_note(res, '压缩包包含不安全路径或符号链接，已拒绝自动解压')
            return
        cmd = [tool_path, 'x', '-y', '-p', f'-o{extract_dir}', str(path)]
    else:
        cmd = [tool_path, 'x', '-o+', '-p-', str(path), str(extract_dir) + os.sep]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=EXT_TOOL_TIMEOUT,
            creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        shutil.rmtree(extract_dir, ignore_errors=True)
        res['error'] = f'解压超时（>{EXT_TOOL_TIMEOUT}s），已中止'
        return
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b'').decode('utf-8', errors='replace').strip()
        shutil.rmtree(extract_dir, ignore_errors=True)
        res['error'] = f'外部解压失败: {err[-300:] or proc.returncode}'
        return

    extracted = []
    total_bytes = 0
    unsafe_skipped = 0
    over_limit = False
    base_resolved = extract_dir.resolve()
    for root, dirs, files in os.walk(extract_dir, topdown=True, followlinks=False):
        root_p = Path(root)
        # 移除目录软链接，禁止遍历
        for d in list(dirs):
            dp = root_p / d
            if dp.is_symlink():
                dirs.remove(d)
                unsafe_skipped += 1
                try:
                    dp.unlink(missing_ok=True)
                except OSError:
                    pass
        for fname in files:
            fp = root_p / fname
            if fp.is_symlink():
                unsafe_skipped += 1
                try:
                    fp.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            try:
                resolved = fp.resolve()
                if not resolved.is_relative_to(base_resolved):
                    unsafe_skipped += 1
                    fp.unlink(missing_ok=True)
                    continue
                sz = os.lstat(fp).st_size
            except OSError:
                continue
            if len(extracted) >= max_extract_files or total_bytes + sz > max_extract_bytes:
                over_limit = True
                break
            total_bytes += sz
            rel_str = fp.relative_to(extract_dir).as_posix()
            extracted.append((rel_str, fp))
        if over_limit:
            break

    if over_limit:
        shutil.rmtree(extract_dir, ignore_errors=True)
        res['truncated'] = True
        _append_note(res, '压缩包解压结果超过安全上限，已清理解压目录')
        return
    _post_process_extracted(extract_dir, extracted, res, unsafe_skipped=unsafe_skipped)


def prepare_downloaded_file(
    path: Path,
    max_extract_bytes: int = 200 * 1024 * 1024,
    max_extract_files: int = 200,
) -> dict:
    """对已下载到本地的文件进行安全预处理（编码转换 / 文档提取 / 安全解压）。"""
    p = Path(path)
    res = _empty_result()
    if not p.is_file():
        res['error'] = f'文件不存在: {p}'
        return res

    lower = p.name.lower()
    ext = p.suffix.lower()

    try:
        if ext in BINARY_EXTS:
            res['kind'] = 'binary'
            _append_note(res, '二进制可执行/镜像文件，仅保存原文件')
            return res
        if ext in IMAGE_EXTS:
            res['kind'] = 'image'
            sz = p.stat().st_size
            if 0 < sz <= MAX_EXTRACTED_IMAGE_BYTES:
                res['extracted_images'] = [{
                    'path': str(p),
                    'name': p.name,
                    'alt': p.name,
                    'size': sz,
                    'key': '',
                    'width': 0,
                    'height': 0,
                }]
            return res
        if any(lower.endswith(m) for m in TAR_MULTI_EXTS) or ext in TAR_SINGLE_EXTS:
            _process_tar(p, res, max_extract_bytes=max_extract_bytes, max_extract_files=max_extract_files)
            return res
        if ext == '.gz':
            _process_gz(p, res, max_extract_bytes=max_extract_bytes)
            return res
        if ext == '.zip':
            _process_zip(p, res, max_extract_bytes=max_extract_bytes, max_extract_files=max_extract_files)
            return res
        if ext in ('.rar', '.7z'):
            _process_external_archive(p, ext, res, max_extract_bytes=max_extract_bytes, max_extract_files=max_extract_files)
            return res
        if ext == '.docx':
            _process_docx(p, res)
            return res
        if ext in ('.xlsx', '.xlsm'):
            _process_xlsx(p, res)
            return res
        if ext == '.xls':
            _process_xls(p, res)
            return res
        if ext == '.pdf':
            _process_pdf(p, res)
            return res
        if ext in TEXT_EXTS:
            _process_text(p, res)
            return res
        res['kind'] = 'other'
        return res
    except Exception as e:
        logger.warning(f'预处理文件失败 {p}: {e}')
        res['error'] = str(e)
        return res
