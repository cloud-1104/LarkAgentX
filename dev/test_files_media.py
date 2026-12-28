"""文件附件自动下载、文档解析、压缩包安全解压、媒体缓存清理与 Web API 离线回归测试。

运行:
  .venv\\Scripts\\python.exe -W default -m unittest -v dev.test_desktop_reply dev.test_office_features dev.test_ssh_security dev.test_files_media

全部测试严格离线：使用独立临时目录 (LARKX_HOME)、禁止加载本机 .env (LARKX_NO_DOTENV=1)、
Mock HTTP 下载响应与虚构数据，绝不访问飞书网络或本机真实账号目录。
"""
import argparse
import asyncio
import contextlib
import gc
import gzip
import io
import json
import os
import stat
import tarfile
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

# 在导入 larkx 之前禁止加载本地 .env，确保与本机配置完全隔离
os.environ['LARKX_NO_DOTENV'] = '1'

import openpyxl

from larkx import accounts, cli, config, files, media
from larkx.agent.backend import AgyBackend, ClaudeCodeBackend
from larkx.agent.dispatcher import AgentDispatcher, SEND_HELP, _merge_messages, build_xml_message
from larkx.auth import LarkAuth
from larkx.listener import Listener
from larkx.region import get_region
from larkx.storage import Storage
from larkx.web import create_app, updater
from larkx.web.manager import Manager


# =====================================================================
# 测试辅助工具：ASGI 客户端、假 HTTP 响应与测试文件生成器
# =====================================================================
class _AsgiResponse:
    """轻量 ASGI 响应对象。"""

    def __init__(self, status_code: int, headers: list, body: bytes):
        self.status_code = status_code
        self.headers = {k.decode('latin-1').lower(): v.decode('latin-1') for k, v in headers}
        self.content = body

    @property
    def text(self) -> str:
        return self.content.decode('utf-8', errors='replace')

    def json(self):
        return json.loads(self.text)


class _AsgiClient:
    """不依赖 httpx 的进程内 FastAPI ASGI 客户端。"""

    def __init__(self, app, host: str = '127.0.0.1'):
        self.app = app
        self.host = host

    def request(self, method: str, path: str, json_body=None, headers: dict = None) -> _AsgiResponse:
        async def _call():
            raw_path, _, query = path.partition('?')
            body = b''
            hdrs = [(b'host', self.host.encode('latin-1'))]
            if json_body is not None:
                body = json.dumps(json_body, ensure_ascii=False).encode('utf-8')
                hdrs.append((b'content-type', b'application/json'))
                hdrs.append((b'content-length', str(len(body)).encode('latin-1')))
            for k, v in (headers or {}).items():
                hdrs.append((k.lower().encode('latin-1'), str(v).encode('latin-1')))

            scope = {
                'type': 'http',
                'asgi': {'version': '3.0', 'spec_version': '2.3'},
                'http_version': '1.1',
                'method': method.upper(),
                'scheme': 'http',
                'path': raw_path,
                'raw_path': raw_path.encode('utf-8'),
                'query_string': query.encode('utf-8'),
                'root_path': '',
                'headers': hdrs,
                'client': ('127.0.0.1', 50000),
                'server': (self.host, 80),
            }
            sent = False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {'type': 'http.request', 'body': body, 'more_body': False}
                return {'type': 'http.disconnect'}

            status_code = 500
            resp_headers = []
            chunks = []

            async def send(message):
                nonlocal status_code, resp_headers
                if message['type'] == 'http.response.start':
                    status_code = message['status']
                    resp_headers = list(message.get('headers') or [])
                elif message['type'] == 'http.response.body':
                    chunks.append(message.get('body') or b'')

            await self.app(scope, receive, send)
            return _AsgiResponse(status_code, resp_headers, b''.join(chunks))

        return asyncio.run(_call())

    def get(self, path: str, **kw) -> _AsgiResponse:
        return self.request('GET', path, **kw)

    def post(self, path: str, json=None, **kw) -> _AsgiResponse:
        return self.request('POST', path, json_body=json, **kw)

    def put(self, path: str, json=None, **kw) -> _AsgiResponse:
        return self.request('PUT', path, json_body=json, **kw)


class _FakeHttpResponse:
    """模拟 requests.get(..., stream=True) 的上下文响应对象。"""

    def __init__(self, chunks: list, content_type: str = 'application/octet-stream',
                 content_length: str = None, status_code: int = 200):
        self._chunks = list(chunks)
        self.status_code = status_code
        self.headers = {'content-type': content_type}
        if content_length is not None:
            self.headers['content-length'] = str(content_length)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f'HTTP {self.status_code}')

    def iter_content(self, chunk_size=65536):
        for c in self._chunks:
            yield c


def _make_fake_auth(account_id: str = 'default'):
    return argparse.Namespace(
        account_id=account_id,
        cookies={'session': 'fake_demo_cookie'},
        region=get_region('feishu'),
        user_id='u_demo_me',
    )


def _minimal_png_bytes() -> bytes:
    """最小合法 PNG 头 + IHDR + IEND 字节，供图片识别与解压测试使用。"""
    return (
        b'\x89PNG\r\n\x1a\n'
        b'\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde'
        b'\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01\xe2!\xbc3'
        b'\x00\x00\x00\x00IEND\xaeB`\x82'
    )


def _create_sample_docx(dest: Path, paragraphs: list = None, table_rows: list = None) -> Path:
    """在本地生成包含段落与表格的真实 OOXML .docx 文件。"""
    paragraphs = paragraphs or ['项目进度周报：核心模块已完成联调。', '第二段说明：请核对下表指标。']
    table_rows = table_rows or [
        ['指标项', '目标值', '当前值'],
        ['接口可用性', '99.95%', '99.99%'],
        ['平均耗时', '120ms', '85ms'],
    ]
    w_ns = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    p_xml = ''.join(f'<w:p><w:r><w:t>{p}</w:t></w:r></w:p>' for p in paragraphs)
    tr_xml = ''
    for row in table_rows:
        cells = ''.join(f'<w:tc><w:p><w:r><w:t>{c}</w:t></w:r></w:p></w:tc>' for c in row)
        tr_xml += f'<w:tr>{cells}</w:tr>'
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{w_ns}"><w:body>{p_xml}<w:tbl>{tr_xml}</w:tbl></w:body></w:document>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        '</Relationships>'
    )
    with zipfile.ZipFile(dest, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('[Content_Types].xml', content_types.encode('utf-8'))
        zf.writestr('_rels/.rels', rels.encode('utf-8'))
        zf.writestr('word/document.xml', doc_xml.encode('utf-8'))
    return dest


def _create_sample_xlsx(dest: Path) -> Path:
    """使用 openpyxl 生成含 2 个工作表、中文表头与数值的真实 .xlsx 文件。"""
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = '销售汇总'
    ws1.append(['区域', '订单数', '成交额'])
    ws1.append(['华东区', 128, 98500])
    ws1.append(['华南区', 96, 74200])

    ws2 = wb.create_sheet('研发缺陷')
    ws2.append(['模块', '严重级别', '数量'])
    ws2.append(['附件解析', 'P1', 0])
    ws2.append(['缓存清理', 'P2', 2])

    wb.save(str(dest))
    wb.close()
    return dest


def _create_minimal_pdf(dest: Path, lines: list = None) -> Path:
    """生成带合法交叉引用表的最小单页 PDF 1.4，确保 pypdf 可无警告解析正文。"""
    lines = lines or ['Hello LarkAgentX PDF Parser', 'Release Audit 2026 OK']
    stream_cmds = ['BT', '/F1 12 Tf', '72 720 Td']
    for idx, line in enumerate(lines):
        escaped = line.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
        if idx > 0:
            stream_cmds.append('0 -18 Td')
        stream_cmds.append(f'({escaped}) Tj')
    stream_cmds.append('ET')
    stream_data = ('\n'.join(stream_cmds) + '\n').encode('ascii')

    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] '
        b'/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        b'<< /Length ' + str(len(stream_data)).encode('ascii') + b' >>\nstream\n' + stream_data + b'endstream',
    ]

    buf = bytearray(b'%PDF-1.4\n')
    offsets = [0]
    for idx, obj in enumerate(objects, 1):
        offsets.append(len(buf))
        buf.extend(f'{idx} 0 obj\n'.encode('ascii'))
        buf.extend(obj)
        buf.extend(b'\nendobj\n')

    xref_pos = len(buf)
    buf.extend(f'xref\n0 {len(objects) + 1}\n'.encode('ascii'))
    buf.extend(b'0000000000 65535 f \n')
    for off in offsets[1:]:
        buf.extend(f'{off:010d} 00000 n \n'.encode('ascii'))
    buf.extend(
        f'trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n'.encode('ascii')
    )
    dest.write_bytes(bytes(buf))
    return dest


class IsolatedFilesTestCase(unittest.TestCase):
    """为每个测试隔离 LARKX_HOME，并在 teardown 时彻底释放 SQLite 与 Manager 资源。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='larkx_files_test_')
        self.home = Path(self._tmp.name)
        self._storages = []
        self._managers = []

        clean_env = {k: v for k, v in os.environ.items() if not k.startswith('LARKX_')}
        clean_env['LARKX_HOME'] = str(self.home)
        clean_env['LARKX_NO_DOTENV'] = '1'
        self._env_patch = patch.dict(os.environ, clean_env, clear=True)
        self._env_patch.start()

        db_path = self.home / 'messages.db'
        self._patches = [
            patch.object(config, 'DATA_DIR', self.home),
            patch.object(config, 'CREDENTIALS_PATH', self.home / 'credentials.json'),
            patch.object(config, 'DB_DEFAULT_PATH', db_path),
            patch.dict(config.DEFAULTS, {'storage_url': f'sqlite:///{db_path}'}),
            patch.object(updater, 'DATA_DIR', self.home),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for mgr in reversed(self._managers):
            try:
                asyncio.run(mgr.shutdown())
            except Exception:
                pass
        self._managers.clear()
        for st in reversed(self._storages):
            try:
                st.close()
            except Exception:
                pass
        self._storages.clear()
        gc.collect()
        for p in reversed(self._patches):
            p.stop()
        self._env_patch.stop()
        self._tmp.cleanup()

    def make_storage(self, account_id: str = None) -> Storage:
        st = Storage(account_id=account_id)
        self._storages.append(st)
        return st

    def make_manager_and_client(self):
        mgr = Manager()
        self._managers.append(mgr)
        app = create_app(token='', autostart=False, manager=mgr)
        return mgr, _AsgiClient(app)


# =====================================================================
# 1. 文本 / 日志编码识别与 UTF-8 转换
# =====================================================================
class TextEncodingTests(IsolatedFilesTestCase):
    def test_gbk_and_gb18030_txt_and_log_convert_to_utf8(self):
        work = self.home / 'enc'
        work.mkdir()

        # GBK 中文 .txt
        txt_content = '故障排查记录：订单服务在 14:20 出现连接池告警，已恢复。'
        gbk_txt = work / 'incident_gbk.txt'
        gbk_txt.write_bytes(txt_content.encode('gbk'))

        res_txt = files.prepare_downloaded_file(gbk_txt)
        self.assertEqual(res_txt['kind'], 'text')
        self.assertEqual(res_txt['error'], '')
        self.assertTrue(res_txt['parsed_text'].endswith('incident_gbk.utf8.txt'))
        self.assertIn('UTF-8', res_txt['note'])
        self.assertEqual(Path(res_txt['parsed_text']).read_text(encoding='utf-8'), txt_content)

        # GB18030 中文 .log
        log_content = '[ERROR] 2026-12-28 网关超时：下游库存节点响应慢（编号 008）\n'
        gb18030_log = work / 'gateway.log'
        gb18030_log.write_bytes(log_content.encode('gb18030'))

        res_log = files.prepare_downloaded_file(gb18030_log)
        self.assertEqual(res_log['kind'], 'text')
        self.assertTrue(res_log['parsed_text'].endswith('gateway.utf8.txt'))
        self.assertEqual(Path(res_log['parsed_text']).read_text(encoding='utf-8'), log_content)

        # UTF-16 BOM 文本也能自动转换
        u16_content = 'UTF16 测试日志：系统巡检正常。'
        u16_txt = work / 'audit_u16.txt'
        u16_txt.write_bytes(u16_content.encode('utf-16'))
        res_u16 = files.prepare_downloaded_file(u16_txt)
        self.assertEqual(res_u16['kind'], 'text')
        self.assertTrue(res_u16['parsed_text'].endswith('audit_u16.utf8.txt'))
        self.assertEqual(Path(res_u16['parsed_text']).read_text(encoding='utf-8'), u16_content)

    def test_utf8_txt_skips_redundant_copy_and_binary_is_untouched(self):
        work = self.home / 'utf8'
        work.mkdir()

        utf8_txt = work / 'notes.txt'
        utf8_txt.write_text('正常 UTF-8 中文说明文档，无需重复转存。', encoding='utf-8')
        res = files.prepare_downloaded_file(utf8_txt)
        self.assertEqual(res['kind'], 'text')
        self.assertEqual(res['parsed_text'], '')
        self.assertEqual(res['error'], '')
        self.assertFalse((work / 'notes.utf8.txt').exists())

        bin_file = work / 'installer.exe'
        bin_file.write_bytes(b'MZ\x90\x00fake_binary_payload')
        res_bin = files.prepare_downloaded_file(bin_file)
        self.assertEqual(res_bin['kind'], 'binary')
        self.assertEqual(res_bin['parsed_text'], '')
        self.assertEqual(res_bin['extracted_dir'], '')


# =====================================================================
# 2. 常见办公文档解析 (DOCX / XLSX / PDF)
# =====================================================================
class OfficeDocumentParsingTests(IsolatedFilesTestCase):
    def test_docx_extracts_paragraphs_and_table_cells(self):
        docx_path = _create_sample_docx(self.home / 'weekly_report.docx')
        res = files.prepare_downloaded_file(docx_path)
        self.assertEqual(res['kind'], 'docx')
        self.assertEqual(res['error'], '')
        self.assertTrue(res['parsed_text'].endswith('weekly_report.parsed.txt'))
        parsed = Path(res['parsed_text']).read_text(encoding='utf-8')
        self.assertIn('项目进度周报：核心模块已完成联调。', parsed)
        self.assertIn('第二段说明：请核对下表指标。', parsed)
        self.assertIn('指标项 | 目标值 | 当前值', parsed)
        self.assertIn('接口可用性 | 99.95% | 99.99%', parsed)
        self.assertIn('平均耗时 | 120ms | 85ms', parsed)

    def test_xlsx_extracts_multiple_sheets_with_chinese_headers_and_numbers(self):
        xlsx_path = _create_sample_xlsx(self.home / 'metrics.xlsx')
        res = files.prepare_downloaded_file(xlsx_path)
        self.assertEqual(res['kind'], 'xlsx')
        self.assertEqual(res['error'], '')
        self.assertTrue(res['parsed_text'].endswith('metrics.parsed.txt'))
        parsed = Path(res['parsed_text']).read_text(encoding='utf-8')
        self.assertIn('=== Sheet: 销售汇总 ===', parsed)
        self.assertIn('区域\t订单数\t成交额', parsed)
        self.assertIn('华东区\t128\t98500', parsed)
        self.assertIn('华南区\t96\t74200', parsed)
        self.assertIn('=== Sheet: 研发缺陷 ===', parsed)
        self.assertIn('模块\t严重级别\t数量', parsed)
        self.assertIn('缓存清理\tP2\t2', parsed)
        # 确认 openpyxl 句柄已正确关闭（Windows 下可立即删除原文件）
        xlsx_path.unlink()
        self.assertFalse(xlsx_path.exists())

    def test_pdf_extracts_text_via_pypdf(self):
        pdf_path = _create_minimal_pdf(
            self.home / 'architecture.pdf',
            lines=['LarkAgentX Offline PDF Test', 'Document Extraction Verified 100%'],
        )
        res = files.prepare_downloaded_file(pdf_path)
        self.assertEqual(res['kind'], 'pdf')
        self.assertEqual(res['error'], '')
        self.assertTrue(res['parsed_text'].endswith('architecture.parsed.txt'))
        parsed = Path(res['parsed_text']).read_text(encoding='utf-8')
        self.assertIn('--- Page 1 ---', parsed)
        self.assertIn('LarkAgentX Offline PDF Test', parsed)
        self.assertIn('Document Extraction Verified 100%', parsed)


# =====================================================================
# 3. 压缩包安全解压：GBK 文件名、文档/图片提取、Zip Slip 与 Zip Bomb 防护
# =====================================================================
class ArchiveSecurityTests(IsolatedFilesTestCase):
    def test_zip_gbk_filename_nested_docx_txt_and_png(self):
        work = self.home / 'zip_rich'
        work.mkdir()
        inner_docx = _create_sample_docx(
            work / 'src_spec.docx',
            paragraphs=['压缩包内设计方案：支持自动提取。'],
            table_rows=[['模块', '状态'], ['归档解析', '通过']],
        )
        zip_path = work / 'bundle.zip'
        with zipfile.ZipFile(zip_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            # 1) 构造真实 Windows 风格未置 UTF-8 标志(0x800)的 GBK 中文文件名条目
            gbk_name = '中文日志/排查说明.txt'
            gbk_bytes = gbk_name.encode('gb18030')
            placeholder = ('A' * (len(gbk_bytes) - 4)) + '.txt'
            zf.writestr(placeholder, '压缩包内 GBK 日志正文：服务重启耗时 3 秒。'.encode('gbk'))

            # 2) 普通 UTF-8 文本
            zf.writestr('readme.txt', 'README: 常规 UTF-8 文件'.encode('utf-8'))

            # 3) 嵌套 DOCX 文档
            zf.write(inner_docx, arcname='docs/design.docx')

            # 4) 截图 PNG
            zf.writestr('screens/error_shot.png', _minimal_png_bytes())

        # 将 ZIP 本地文件头与中央目录中的等长 ASCII 占位文件名替换为原始 GBK 字节（flag_bits 无 0x800）
        raw_zip = zip_path.read_bytes()
        placeholder_bytes = placeholder.encode('ascii')
        self.assertEqual(raw_zip.count(placeholder_bytes), 2)
        zip_path.write_bytes(raw_zip.replace(placeholder_bytes, gbk_bytes))

        # 确认构造出的归档确实不带 UTF-8 标志位
        with zipfile.ZipFile(zip_path, 'r') as verify_zf:
            first_info = verify_zf.infolist()[0]
            self.assertEqual(first_info.flag_bits & 0x800, 0)

        res = files.prepare_downloaded_file(zip_path)
        self.assertEqual(res['kind'], 'archive')
        self.assertEqual(res['error'], '')
        self.assertFalse(res['truncated'])
        extract_dir = Path(res['extracted_dir'])
        self.assertTrue(extract_dir.is_dir())

        # 验证 GBK 中文文件名正确解码并落盘，且 GBK 文本已自动转为 .utf8.txt
        self.assertIn('中文日志/排查说明.txt', res['entries'])
        self.assertIn('中文日志/排查说明.utf8.txt', res['entries'])
        decoded_file = extract_dir / '中文日志' / '排查说明.txt'
        self.assertTrue(decoded_file.is_file())
        utf8_copy = extract_dir / '中文日志' / '排查说明.utf8.txt'
        self.assertTrue(utf8_copy.is_file())
        self.assertIn('服务重启耗时 3 秒', utf8_copy.read_text(encoding='utf-8'))

        # 验证嵌套 DOCX 已自动提取 .parsed.txt
        self.assertIn('docs/design.docx', res['entries'])
        self.assertIn('docs/design.parsed.txt', res['entries'])
        parsed_docx = extract_dir / 'docs' / 'design.parsed.txt'
        self.assertTrue(parsed_docx.is_file())
        docx_text = parsed_docx.read_text(encoding='utf-8')
        self.assertIn('压缩包内设计方案：支持自动提取。', docx_text)
        self.assertIn('归档解析 | 通过', docx_text)

        # 验证 extracted_images 包含 PNG 截图
        self.assertEqual(len(res['extracted_images']), 1)
        img = res['extracted_images'][0]
        self.assertEqual(img['name'], 'error_shot.png')
        self.assertTrue(Path(img['path']).is_file())
        self.assertEqual(img['size'], len(_minimal_png_bytes()))

    def test_zip_slip_and_symlink_blocked_for_zip_and_tar_gz(self):
        sandbox = self.home / 'outer' / 'inner'
        sandbox.mkdir(parents=True)
        outside_evil = self.home / 'evil.txt'
        parent_evil = self.home / 'outer' / 'evil.txt'

        # 1) 恶意 ZIP: ../../evil.txt, /etc/evil, 盘符路径, 软链接, 加一个合法文件
        mal_zip = sandbox / 'slip.zip'
        with zipfile.ZipFile(mal_zip, 'w') as zf:
            zf.writestr('../../evil.txt', b'ESCAPED_ZIP_REL')
            zf.writestr('/etc/evil', b'ESCAPED_ZIP_ABS')
            zf.writestr('C:/Windows/evil.txt', b'ESCAPED_ZIP_DRIVE')
            sym = zipfile.ZipInfo('link_to_secret')
            sym.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(sym, b'/etc/passwd')
            zf.writestr('safe/hello.txt', b'safe content')

        res_zip = files.prepare_downloaded_file(mal_zip)
        self.assertEqual(res_zip['kind'], 'archive')
        self.assertEqual(res_zip['entries'], ['safe/hello.txt'])
        self.assertIn('已拦截', res_zip['note'])
        self.assertFalse(outside_evil.exists())
        self.assertFalse(parent_evil.exists())
        self.assertFalse((sandbox / 'evil.txt').exists())
        self.assertFalse((Path(res_zip['extracted_dir']) / 'link_to_secret').exists())
        self.assertTrue((Path(res_zip['extracted_dir']) / 'safe' / 'hello.txt').is_file())

        # 2) 恶意 TAR.GZ: ../../evil.txt, /etc/evil, 软链接, 硬链接, 加一个合法文件
        mal_tgz = sandbox / 'slip.tar.gz'
        with tarfile.open(mal_tgz, 'w:gz') as tf:
            for bad_name, payload in (('../../evil.txt', b'ESCAPED_TAR_REL'), ('/etc/evil', b'ESCAPED_TAR_ABS')):
                ti = tarfile.TarInfo(name=bad_name)
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))

            sym_ti = tarfile.TarInfo(name='bad_symlink')
            sym_ti.type = tarfile.SYMTYPE
            sym_ti.linkname = '/etc/passwd'
            tf.addfile(sym_ti)

            lnk_ti = tarfile.TarInfo(name='bad_hardlink')
            lnk_ti.type = tarfile.LNKTYPE
            lnk_ti.linkname = '/etc/passwd'
            tf.addfile(lnk_ti)

            ok_bytes = b'tar safe file'
            ok_ti = tarfile.TarInfo(name='ok/data.txt')
            ok_ti.size = len(ok_bytes)
            tf.addfile(ok_ti, io.BytesIO(ok_bytes))

        res_tar = files.prepare_downloaded_file(mal_tgz)
        self.assertEqual(res_tar['kind'], 'archive')
        self.assertEqual(res_tar['entries'], ['ok/data.txt'])
        self.assertIn('已拦截', res_tar['note'])
        self.assertFalse(outside_evil.exists())
        self.assertFalse(parent_evil.exists())
        self.assertFalse((sandbox / 'evil.txt').exists())
        self.assertFalse((Path(res_tar['extracted_dir']) / 'bad_symlink').exists())
        self.assertFalse((Path(res_tar['extracted_dir']) / 'bad_hardlink').exists())
        self.assertTrue((Path(res_tar['extracted_dir']) / 'ok' / 'data.txt').is_file())

    def test_zip_bomb_byte_limit_and_file_count_limit(self):
        work = self.home / 'bomb'
        work.mkdir()

        # Case A: 超过 max_extract_bytes (1024 字节)
        bomb_bytes_zip = work / 'bomb_bytes.zip'
        with zipfile.ZipFile(bomb_bytes_zip, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('small.txt', b'S' * 400)
            zf.writestr('huge.txt', b'A' * 50000)

        res_b = files.prepare_downloaded_file(bomb_bytes_zip, max_extract_bytes=1024, max_extract_files=50)
        self.assertTrue(res_b['truncated'])
        self.assertEqual(res_b['entries'], ['small.txt'])
        ex_dir_b = Path(res_b['extracted_dir'])
        total_written = sum(p.stat().st_size for p in ex_dir_b.rglob('*') if p.is_file())
        self.assertLessEqual(total_written, 1024)
        self.assertFalse((ex_dir_b / 'huge.txt').exists())

        # Case B: 超过 max_extract_files (5 个文件)
        bomb_files_zip = work / 'bomb_files.zip'
        with zipfile.ZipFile(bomb_files_zip, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            for i in range(12):
                zf.writestr(f'f_{i:02d}.txt', f'line {i}'.encode('utf-8'))

        res_f = files.prepare_downloaded_file(bomb_files_zip, max_extract_bytes=1024 * 1024, max_extract_files=5)
        self.assertTrue(res_f['truncated'])
        self.assertEqual(len(res_f['entries']), 5)
        ex_dir_f = Path(res_f['extracted_dir'])
        extracted_files = [p for p in ex_dir_f.rglob('*') if p.is_file()]
        self.assertEqual(len(extracted_files), 5)

        # Case C: 单文件 .gz 超过 max_extract_bytes 也能安全截断并删除半截文件
        bomb_gz = work / 'expand.log.gz'
        with gzip.open(bomb_gz, 'wb') as gz:
            gz.write(b'Z' * 10000)
        res_gz = files.prepare_downloaded_file(bomb_gz, max_extract_bytes=512)
        self.assertTrue(res_gz['truncated'])
        self.assertEqual(res_gz['entries'], [])
        ex_dir_gz = Path(res_gz['extracted_dir'])
        self.assertEqual([p for p in ex_dir_gz.rglob('*') if p.is_file()], [])


# =====================================================================
# 4. 100 MB 文件下载上限与流式超限保护
# =====================================================================
class FileDownloadLimitTests(IsolatedFilesTestCase):
    def test_over_100mb_metadata_fast_fails_without_http_request(self):
        auth = _make_fake_auth('acct_dl')
        msg = {
            'msg_id': 'm_huge_1',
            'chat_id': 'c_dl',
            'msg_type': 3,
            'content_data': {
                'key': 'k1',
                'name': 'huge.zip',
                'size': 101 * 1024 * 1024,
            },
        }
        with patch.object(media.requests, 'get') as mock_get:
            info = media.download_message_file(auth, msg, account_id='acct_dl')

        mock_get.assert_not_called()
        self.assertEqual(info['path'], '')
        self.assertIn('100 MB', info['error'])
        self.assertIn('超过', info['error'])

    def test_streaming_download_exceeding_max_bytes_cleans_up_tmp(self):
        auth = _make_fake_auth('acct_dl2')
        msg = {
            'msg_id': 'm_stream_big',
            'chat_id': 'c_stream',
            'msg_type': 3,
            'content_data': {
                'key': 'k_stream',
                'name': 'misreported.log',
                'size': 128,  # 服务端元数据谎报很小，实际流超出上限
            },
        }
        fake_resp = _FakeHttpResponse(chunks=[b'X' * 1024, b'Y' * 1024, b'Z' * 1024])
        with patch.object(media.requests, 'get', return_value=fake_resp) as mock_get:
            info = media.download_message_file(auth, msg, account_id='acct_dl2', max_bytes=2048)

        mock_get.assert_called_once()
        self.assertEqual(info['path'], '')
        self.assertIn('文件过大', info['error'])
        files_dir = media.media_dir('acct_dl2', 'c_stream') / 'files'
        self.assertEqual(list(files_dir.glob('*')), [])

    def test_normal_download_auto_parses_and_reuses_cache(self):
        auth = _make_fake_auth('acct_dl3')
        payload = '下载自动转码测试：接口返回 200 正常。'.encode('gbk')
        msg = {
            'msg_id': 'm_ok_gbk',
            'chat_id': 'c_ok',
            'msg_type': 3,
            'content_data': {'key': 'k_ok', 'name': 'server.log', 'size': len(payload)},
        }
        fake_resp = _FakeHttpResponse(chunks=[payload], content_length=str(len(payload)))
        with patch.object(media.requests, 'get', return_value=fake_resp) as mock_get:
            info1 = media.download_message_file(auth, msg, account_id='acct_dl3')
            info2 = media.download_message_file(auth, msg, account_id='acct_dl3')

        # 第二次命中本地已有非空文件，不再发起 HTTP 请求
        mock_get.assert_called_once()
        self.assertEqual(info1['error'], '')
        self.assertTrue(Path(info1['path']).is_file())
        self.assertTrue(Path(info1['parsed_text']).is_file())
        self.assertIn('接口返回 200 正常', Path(info1['parsed_text']).read_text(encoding='utf-8'))
        self.assertEqual(info2['path'], info1['path'])


# =====================================================================
# 5. 定时媒体缓存清理与磁盘占用统计
# =====================================================================
class MediaRetentionCleanupTests(IsolatedFilesTestCase):
    def test_cleanup_media_retention_and_clear_all_preserves_account_files(self):
        acct = 'acct_clean'
        acct_home = accounts.home_of(acct)
        acct_home.mkdir(parents=True, exist_ok=True)
        account_json = acct_home / 'account.json'
        account_json.write_text('{"name": "demo"}', encoding='utf-8')

        now = 1_800_000_000.0
        old_mtime = now - 10 * 86400
        fresh_mtime = now - 2 * 86400
        # 故意把 account.json 也设成 20 天前，验证绝不会误删 media/ 之外的文件
        os.utime(account_json, (now - 20 * 86400, now - 20 * 86400))

        chat1_files = media.media_dir(acct, 'chat1') / 'files'
        chat1_files.mkdir(parents=True, exist_ok=True)
        old_f1 = chat1_files / 'old_a.log'
        old_f1.write_bytes(b'O' * 1200)
        os.utime(old_f1, (old_mtime, old_mtime))

        fresh_f1 = chat1_files / 'fresh_b.log'
        fresh_f1.write_bytes(b'F' * 800)
        os.utime(fresh_f1, (fresh_mtime, fresh_mtime))

        old_only_dir = media.media_dir(acct, 'chat_old') / 'files' / 'bundle_extracted'
        old_only_dir.mkdir(parents=True, exist_ok=True)
        old_f2 = old_only_dir / 'expired.txt'
        old_f2.write_bytes(b'E' * 500)
        os.utime(old_f2, (old_mtime, old_mtime))

        usage_before = media.media_disk_usage(acct)
        self.assertEqual(usage_before, {'files': 3, 'bytes': 2500})

        # retention_days=0 且 clear_all=False 时不删除任何文件
        noop = media.cleanup_media(acct, retention_days=0, clear_all=False, now=now)
        self.assertEqual(noop, {'removed_files': 0, 'removed_dirs': 0, 'freed_bytes': 0})

        # retention_days=7: 删除 10 天前的 2 个文件以及变空的 3 级目录，保留新鲜文件与 account.json
        res7 = media.cleanup_media(acct, retention_days=7, clear_all=False, now=now)
        self.assertEqual(res7['removed_files'], 2)
        self.assertEqual(res7['freed_bytes'], 1700)
        self.assertEqual(res7['removed_dirs'], 3)  # bundle_extracted, files, chat_old
        self.assertFalse(old_f1.exists())
        self.assertFalse(old_f2.exists())
        self.assertFalse((media.media_dir(acct, 'chat_old')).exists())
        self.assertTrue(fresh_f1.is_file())
        self.assertTrue(account_json.is_file())
        self.assertEqual(media.media_disk_usage(acct), {'files': 1, 'bytes': 800})

        # clear_all=True: 清空剩余全部媒体文件，同时保持 account.json 完好
        res_all = media.cleanup_media(acct, retention_days=7, clear_all=True, now=now)
        self.assertEqual(res_all['removed_files'], 1)
        self.assertEqual(res_all['freed_bytes'], 800)
        self.assertGreaterEqual(res_all['removed_dirs'], 2)
        self.assertFalse(fresh_f1.exists())
        self.assertTrue(account_json.is_file())
        self.assertEqual(media.media_disk_usage(acct), {'files': 0, 'bytes': 0})


# =====================================================================
# 6. Dispatcher、Backend、Listener 与 CLI 集成测试
# =====================================================================
class DispatcherBackendCliIntegrationTests(IsolatedFilesTestCase):
    def test_merge_messages_and_xml_rendering_for_files(self):
        f1 = {
            'key': 'k_doc',
            'name': '方案.docx',
            'size': 12345,
            'kind': 'docx',
            'path': '/tmp/m1_方案.docx',
            'parsed_text': '/tmp/m1_方案.parsed.txt',
        }
        f2 = {
            'key': 'k_zip',
            'name': 'logs.zip',
            'size': 54321,
            'kind': 'archive',
            'path': '/tmp/m2_logs.zip',
            'extracted_dir': '/tmp/m2_logs_extracted',
            'entries': ['app.log', 'sub/err.txt'],
            'note': '已自动解析压缩包内 1 个文档/非 UTF-8 文本',
        }
        merged = _merge_messages([
            {'msg_id': 'm1', 'chat_id': 'c1', 'from_id': 'u1', 'content': '发你方案', 'create_time': 1700000001, '_files': [f1]},
            {'msg_id': 'm2', 'chat_id': 'c1', 'from_id': 'u1', 'content': '再补个日志包', 'create_time': 1700000002, '_files': [f1, f2]},
        ])
        self.assertEqual(len(merged['_files']), 2)

        xml = build_xml_message(merged)
        self.assertIn('<messages count="2">', xml)
        self.assertIn('<files>', xml)
        self.assertIn('name="方案.docx"', xml)
        self.assertIn('path="/tmp/m1_方案.docx"', xml)
        self.assertIn('parsed_text="/tmp/m1_方案.parsed.txt"', xml)
        self.assertIn('extracted_dir="/tmp/m2_logs_extracted"', xml)
        self.assertIn('<entry>app.log</entry>', xml)
        self.assertIn('<entry>sub/err.txt</entry>', xml)
        self.assertIn('</files>', xml)

        # 单条消息 XML 同样正确渲染 <files>
        single_xml = build_xml_message({
            'msg_id': 'm3', 'chat_id': 'c1', 'from_id': 'u1',
            'content': '[文件] logs.zip', 'create_time': 1700000003,
            '_files': [f2],
        })
        self.assertIn('<message>', single_xml)
        self.assertIn('extracted_dir="/tmp/m2_logs_extracted"', single_xml)
        self.assertIn('<entry>sub/err.txt</entry>', single_xml)

    def test_allowed_dirs_block_and_backend_add_dir_and_handle_message_extra_dirs(self):
        workspace = self.home / 'workspace'
        workspace.mkdir()
        file_dir = media.media_dir('acct_int', 'c_int') / 'files'
        extracted_dir = file_dir / 'pack_extracted'
        extracted_dir.mkdir(parents=True)
        sample_file = file_dir / 'm1_pack.zip'
        sample_file.write_bytes(b'PK\x05\x06' + b'\x00' * 18)
        parsed_file = extracted_dir / 'doc.parsed.txt'
        parsed_file.write_text('正文内容', encoding='utf-8')

        # 1) ClaudeCodeBackend & AgyBackend build_args 包含 --add-dir
        st = self.make_storage('acct_int')
        cfg = config.load_config({'allowed_dirs': [str(workspace)], 'workdir': str(workspace)})
        claude = ClaudeCodeBackend(storage=st, cfg=cfg, account_id='acct_int')
        agy = AgyBackend(storage=st, cfg=cfg, account_id='acct_int')
        sess = {'id': 'sid-demo-1', 'started': False}

        claude_args = claude.build_args(sess, extra_dirs=[str(file_dir), str(extracted_dir), str(file_dir)])
        agy_args = agy.build_args(sess, extra_dirs=[str(file_dir), str(extracted_dir)])

        for args in (claude_args, agy_args):
            pairs = [(args[i], args[i + 1]) for i in range(len(args) - 1) if args[i] == '--add-dir']
            mounted = [p[1] for p in pairs]
            self.assertIn(os.path.abspath(str(file_dir)), mounted)
            self.assertIn(os.path.abspath(str(extracted_dir)), mounted)
            self.assertEqual(len(mounted), 2)

        # 2) _allowed_dirs_block 授权当前会话媒体目录、附件目录及解压目录
        captured = {}

        class _CapturingBackend:
            async def run(self, session_key, prompt, chat_id='', anchor='', images=None,
                          extra_dirs=None, extra_env=None, on_proc=None):
                captured['prompt'] = prompt
                captured['extra_dirs'] = list(extra_dirs or [])
                return 'done'

            def session_started(self, session_key):
                return True

            def last_result(self, session_key):
                return {'status': 'success', 'error': ''}

        async def reply_fn(*a, **kw):
            return 'm_reply'

        disp = AgentDispatcher(_CapturingBackend(), reply_fn, cfg=cfg, account_id='acct_int', storage=st)
        msg = {
            'msg_id': 'm_int_1',
            'chat_id': 'c_int',
            'chat_type': 2,
            'from_id': 'u_peer',
            'content': '[文件] pack.zip',
            'create_time': int(time.time()),
            '_files': [{
                'name': 'pack.zip',
                'size': 22,
                'kind': 'archive',
                'path': str(sample_file),
                'parsed_text': str(parsed_file),
                'extracted_dir': str(extracted_dir),
                'entries': ['doc.parsed.txt'],
            }],
        }
        block = disp._allowed_dirs_block(msg)
        self.assertIn(str(media.media_dir('acct_int', 'c_int')), block)
        self.assertIn(str(file_dir), block)
        self.assertIn(str(extracted_dir), block)
        self.assertIn('lark download', SEND_HELP)

        asyncio.run(disp.handle_message('c_int:', msg))
        self.assertIn(os.path.abspath(str(file_dir)), captured['extra_dirs'])
        self.assertIn(os.path.abspath(str(extracted_dir)), captured['extra_dirs'])
        self.assertIn(os.path.abspath(str(media.media_dir('acct_int', 'c_int'))), captured['extra_dirs'])
        self.assertIn('parsed_text', captured['prompt'])

    def test_listener_prepare_images_and_periodic_cleanup(self):
        # 1) _prepare_images 下载 ZIP 附件并把解压出的 PNG 附加进 msg['_images']
        work = self.home / 'listener_zip'
        work.mkdir()
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, 'w') as zf:
            zf.writestr('shot.png', _minimal_png_bytes())
            zf.writestr('info.txt', '压缩包说明'.encode('gbk'))
        zip_bytes = zip_buf.getvalue()

        cfg = config.load_config({'file_auto_download': True, 'file_max_mb': 10, 'media_retention_days': 7})
        lst = Listener(account_id='acct_lst', agent=False, cfg=cfg)
        lst._auth = _make_fake_auth('acct_lst')

        msg = {
            'msg_id': 'm_lst_1',
            'chat_id': 'c_lst',
            'msg_type': 3,
            'content_data': {'key': 'k_zip', 'name': 'shots.zip', 'size': len(zip_bytes)},
        }
        fake_resp = _FakeHttpResponse(chunks=[zip_bytes], content_length=str(len(zip_bytes)))
        with patch.object(media.requests, 'get', return_value=fake_resp):
            asyncio.run(lst._prepare_images(msg))

        self.assertEqual(len(msg.get('_files') or []), 1)
        self.assertEqual(msg['_files'][0]['kind'], 'archive')
        self.assertEqual(len(msg.get('_images') or []), 1)
        self.assertTrue(Path(msg['_images'][0]['path']).name == 'shot.png')

        # 2) file_auto_download=False 时不下载 FILE 附件
        lst.cfg['file_auto_download'] = False
        msg2 = {
            'msg_id': 'm_lst_2',
            'chat_id': 'c_lst',
            'msg_type': 3,
            'content_data': {'key': 'k_zip2', 'name': 'skip.zip', 'size': 100},
        }
        with patch.object(media.requests, 'get') as mock_get:
            asyncio.run(lst._prepare_images(msg2))
        mock_get.assert_not_called()
        self.assertNotIn('_files', msg2)

        # 3) _maybe_cleanup_media 在满足启动延迟后执行过期清理
        old_file = media.media_dir('acct_lst', 'c_old') / 'files' / 'expired.log'
        old_file.parent.mkdir(parents=True, exist_ok=True)
        old_file.write_bytes(b'expired')
        old_t = time.time() - 10 * 86400
        os.utime(old_file, (old_t, old_t))
        asyncio.run(lst._maybe_cleanup_media(started_at=time.time() - lst.CLEANUP_INITIAL_DELAY - 5))
        self.assertFalse(old_file.exists())

    def test_cli_download_without_out_downloads_and_auto_parses_into_media_dir(self):
        acct = 'acct_cli'
        docx_src = _create_sample_docx(
            self.home / 'cli_src.docx',
            paragraphs=['CLI 下载自动解析测试段落。'],
            table_rows=[['列A', '列B'], ['值1', '值2']],
        )
        docx_bytes = docx_src.read_bytes()

        st = self.make_storage(acct)
        st.save_message(
            {
                'msg_id': 'm_cli_doc',
                'chat_id': 'c_cli',
                'msg_type': 3,
                'msg_type_name': 'FILE',
                'from_id': 'u_peer',
                'content': '[文件] 方案评审.docx',
                'content_data': {'key': 'file_v3_cli_1', 'name': '方案评审.docx', 'size': len(docx_bytes)},
                'create_time': int(time.time()),
            },
            sender_name='同事甲',
            chat_name='测试群',
            direction='in',
        )

        args = argparse.Namespace(
            account=acct,
            msg_id='m_cli_doc',
            key=None,
            chat=None,
            index=1,
            out='',
        )
        fake_resp = _FakeHttpResponse(chunks=[docx_bytes], content_length=str(len(docx_bytes)))
        buf = io.StringIO()
        with patch.object(LarkAuth, 'require_valid', return_value=None), \
                patch.object(media.requests, 'get', return_value=fake_resp), \
                contextlib.redirect_stdout(buf):
            rc = cli.cmd_download(args)

        self.assertEqual(rc, 0)
        output = buf.getvalue()
        expected_dir = media.media_dir(acct, 'c_cli') / 'files'
        expected_file = expected_dir / 'm_cli_doc_方案评审.docx'
        expected_parsed = expected_dir / 'm_cli_doc_方案评审.parsed.txt'
        self.assertTrue(expected_file.is_file())
        self.assertTrue(expected_parsed.is_file())
        self.assertIn(str(expected_file), output)
        self.assertIn(str(expected_parsed), output)
        parsed_text = expected_parsed.read_text(encoding='utf-8')
        self.assertIn('CLI 下载自动解析测试段落。', parsed_text)
        self.assertIn('值1 | 值2', parsed_text)


# =====================================================================
# 7. 配置环境变量解析与 ASGI Web API 冒烟测试
# =====================================================================
class ConfigAndWebApiTests(IsolatedFilesTestCase):
    def test_config_defaults_and_env_parsing(self):
        cfg = config.load_config()
        self.assertIs(cfg['file_auto_download'], True)
        self.assertEqual(cfg['file_max_mb'], 100)
        self.assertEqual(cfg['media_retention_days'], 7)

        with patch.dict(os.environ, {
            'LARKX_FILE_AUTO_DOWNLOAD': 'false',
            'LARKX_FILE_MAX_MB': '250',
            'LARKX_MEDIA_RETENTION_DAYS': '0',
        }):
            cfg2 = config.load_config()
        self.assertIs(cfg2['file_auto_download'], False)
        self.assertEqual(cfg2['file_max_mb'], 250)
        self.assertEqual(cfg2['media_retention_days'], 0)

    def test_settings_and_media_usage_and_cleanup_endpoints(self):
        _, client = self.make_manager_and_client()
        created = client.post('/api/accounts', json={'name': '附件测试号', 'region': 'feishu'})
        self.assertEqual(created.status_code, 200)
        acct_id = created.json()['id']

        # 1) 默认设置检查
        r_get = client.get(f'/api/accounts/{acct_id}/settings')
        self.assertEqual(r_get.status_code, 200)
        settings = r_get.json()
        self.assertIs(settings['file_auto_download'], True)
        self.assertEqual(settings['file_max_mb'], 100)
        self.assertEqual(settings['media_retention_days'], 7)

        # 2) 保存新值（包含 media_retention_days=0 边界）并持久回读
        updated_payload = {
            **settings,
            'file_auto_download': False,
            'file_max_mb': 256,
            'media_retention_days': 0,
        }
        r_put = client.put(f'/api/accounts/{acct_id}/settings', json=updated_payload)
        self.assertEqual(r_put.status_code, 200)
        settings2 = client.get(f'/api/accounts/{acct_id}/settings').json()
        self.assertIs(settings2['file_auto_download'], False)
        self.assertEqual(settings2['file_max_mb'], 256)
        self.assertEqual(settings2['media_retention_days'], 0)

        # 3) 超出范围参数必须返回 422
        for bad_patch in (
            {'file_max_mb': 0},
            {'file_max_mb': 501},
            {'media_retention_days': -1},
            {'media_retention_days': 366},
        ):
            with self.subTest(bad_patch=bad_patch):
                bad = client.put(f'/api/accounts/{acct_id}/settings', json={**settings2, **bad_patch})
                self.assertEqual(bad.status_code, 422, f'预期 422，实际 {bad.status_code}: {bad.text}')

        # 恢复 retention_days=7 用于验证过期清理接口
        r_put7 = client.put(f'/api/accounts/{acct_id}/settings', json={**settings2, 'media_retention_days': 7})
        self.assertEqual(r_put7.status_code, 200)

        # 4) 构造过期与新鲜媒体文件 + account.json
        files_dir = media.media_dir(acct_id, 'chat_api') / 'files'
        files_dir.mkdir(parents=True, exist_ok=True)
        old_f = files_dir / 'expired.txt'
        old_f.write_bytes(b'A' * 600)
        old_t = time.time() - 10 * 86400
        os.utime(old_f, (old_t, old_t))
        fresh_f = files_dir / 'fresh.txt'
        fresh_f.write_bytes(b'B' * 400)
        account_json = accounts.home_of(acct_id) / 'account.json'
        self.assertTrue(account_json.is_file())

        r_usage = client.get(f'/api/accounts/{acct_id}/media/usage')
        self.assertEqual(r_usage.status_code, 200)
        self.assertEqual(r_usage.json(), {'files': 2, 'bytes': 1000})

        # 5) POST /media/cleanup clear_all=False 只清过期文件
        r_clean_exp = client.post(f'/api/accounts/{acct_id}/media/cleanup', json={'clear_all': False})
        self.assertEqual(r_clean_exp.status_code, 200)
        self.assertEqual(r_clean_exp.json(), {
            'removed_files': 1,
            'removed_dirs': 0,
            'freed_bytes': 600,
            'remaining_files': 1,
            'remaining_bytes': 400,
        })
        self.assertFalse(old_f.exists())
        self.assertTrue(fresh_f.is_file())
        self.assertTrue(account_json.is_file())

        # 6) POST /media/cleanup clear_all=True 清空全部媒体并保留 account.json
        r_clean_all = client.post(f'/api/accounts/{acct_id}/media/cleanup', json={'clear_all': True})
        self.assertEqual(r_clean_all.status_code, 200)
        body_all = r_clean_all.json()
        self.assertEqual(body_all['removed_files'], 1)
        self.assertEqual(body_all['freed_bytes'], 400)
        self.assertEqual(body_all['remaining_files'], 0)
        self.assertEqual(body_all['remaining_bytes'], 0)
        self.assertFalse(fresh_f.exists())
        self.assertTrue(account_json.is_file())

        # 7) 不存在的账号返回 404
        self.assertEqual(client.get('/api/accounts/nonexistent99/media/usage').status_code, 404)
        self.assertEqual(client.post('/api/accounts/nonexistent99/media/cleanup', json={'clear_all': False}).status_code, 404)


if __name__ == '__main__':
    unittest.main()
