"""办公增强与桌面自更新离线回归测试。

运行: .venv\\Scripts\\python.exe -m unittest dev.test_desktop_reply dev.test_office_features

全部测试仅使用临时目录(LARKX_HOME)与虚构文本，不读取本机 .env，不访问飞书或 GitHub 网络接口。
"""
import argparse
import asyncio
import contextlib
import gc
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

# 在导入 larkx 之前禁止加载本地 .env，确保测试与本机配置完全隔离
os.environ['LARKX_NO_DOTENV'] = '1'

from sqlalchemy import inspect as sa_inspect

from larkx import accounts, cli, config, memory, reports
from larkx.agent.antiloop import LoopGuard
from larkx.agent.dispatcher import INSTRUCTIONS, AgentDispatcher, _merge_messages, build_xml_message
from larkx.auth import LarkAuth
from larkx.client import LarkClient
from larkx.listener import Listener
from larkx.storage import Storage
from larkx.storage.models import AgentRun
from larkx.web import create_app, updater
from larkx.web.manager import Manager
from larkx.web.schemas import SettingsIn


class _AsgiResponse:
    """轻量 ASGI 响应对象，与 httpx/TestClient 响应接口兼容。"""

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
    """不依赖 httpx 的进程内 FastAPI ASGI 测试客户端，完整覆盖中间件/路由/校验/异常处理。"""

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

    def delete(self, path: str, **kw) -> _AsgiResponse:
        return self.request('DELETE', path, **kw)


class FakeAsyncBackend:
    """用于 AgentDispatcher 离线测试的轻量异步假后端。"""

    def __init__(self, reply_text: str = '', delay: float = 0.0, block_event: asyncio.Event = None,
                 result_status: str = 'success', result_error: str = ''):
        self.reply_text = reply_text
        self.delay = delay
        self.block_event = block_event
        self.result_status = result_status
        self.result_error = result_error
        self.calls = []
        self.reset_keys = []
        self.started_keys = set()
        self.cancelled_count = 0

    async def run(self, session_key: str, prompt: str, chat_id: str = '', anchor: str = '',
                  images: list = None, extra_env: dict = None, on_proc=None) -> str:
        self.calls.append({
            'session_key': session_key,
            'prompt': prompt,
            'chat_id': chat_id,
            'anchor': anchor,
            'images': list(images or []),
            'extra_env': dict(extra_env or {}),
        })
        if on_proc:
            on_proc(argparse.Namespace(pid=42424))
        try:
            if self.block_event is not None:
                await self.block_event.wait()
            elif self.delay > 0:
                await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled_count += 1
            raise
        self.started_keys.add(session_key)
        if callable(self.reply_text):
            return self.reply_text(session_key, prompt)
        return self.reply_text

    def reset_session(self, session_key: str):
        self.reset_keys.append(session_key)
        self.started_keys.discard(session_key)

    def session_started(self, session_key: str) -> bool:
        return session_key in self.started_keys

    def last_result(self, session_key: str) -> dict:
        return {'status': self.result_status, 'error': self.result_error}


class IsolatedTestCase(unittest.TestCase):
    """为每个测试创建独立的临时 LARKX_HOME 并自动清理 SQLite 句柄。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='larkx_office_test_')
        self.home = Path(self._tmp.name)
        self._storages = []
        self._managers = []

        # 清理宿主环境中的 LARKX_* 变量，避免污染测试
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

    def make_storage(self, url: str = None, account_id: str = None) -> Storage:
        st = Storage(url=url, account_id=account_id)
        self._storages.append(st)
        return st

    def base_cfg(self, **overrides) -> dict:
        cfg = config.load_config()
        cfg['coalesce_seconds'] = 0
        cfg['coalesce_max_seconds'] = 0
        cfg.update(overrides)
        return cfg

    @staticmethod
    async def _wait_until(predicate, timeout: float = 3.0, interval: float = 0.02):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            await asyncio.sleep(interval)
        return bool(predicate())


# =====================================================================
# 1. 旧版数据库迁移
# =====================================================================
class LegacyDbMigrationTests(IsolatedTestCase):
    def test_tasks_table_legacy_migration_and_runs(self):
        db_file = self.home / 'legacy.db'
        conn = sqlite3.connect(str(db_file))
        try:
            conn.execute(
                """
                CREATE TABLE tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id VARCHAR(32) NOT NULL,
                    anchor VARCHAR(32) DEFAULT '',
                    kind VARCHAR(8) NOT NULL,
                    run_at BIGINT DEFAULT 0,
                    daily_at VARCHAR(5) DEFAULT '',
                    content TEXT NOT NULL,
                    created_by VARCHAR(8) DEFAULT 'user',
                    created_at DATETIME
                )
                """
            )
            conn.execute(
                "INSERT INTO tasks (chat_id, anchor, kind, run_at, daily_at, content, created_by) "
                "VALUES ('c_legacy', '', 'daily', 1800000000, '09:30', '提醒查看模拟周会纪要', 'user')"
            )
            conn.commit()
        finally:
            conn.close()

        st = self.make_storage(url=f'sqlite:///{db_file}')
        cols = {c['name'] for c in sa_inspect(st.engine).get_columns('tasks')}
        for expected in ('last_run_at', 'last_status', 'last_error', 'last_duration_ms', 'run_count'):
            self.assertIn(expected, cols)

        # 再次执行迁移应幂等
        st._ensure_migrations()

        tasks_rows = st.task_list()
        self.assertEqual(len(tasks_rows), 1)
        t = tasks_rows[0]
        self.assertEqual(t.content, '提醒查看模拟周会纪要')
        self.assertEqual(t.run_count, 0)
        self.assertEqual(t.last_status, '')

        run_id = st.task_run_start(t)
        self.assertGreater(run_id, 0)
        st.task_run_finish(run_id, 'success', output_preview='模拟任务执行完毕')

        updated = st.task_list()[0]
        self.assertEqual(updated.run_count, 1)
        self.assertEqual(updated.last_status, 'success')
        self.assertGreater(updated.last_run_at, 0)

        runs = st.task_runs_list(task_id=t.id)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].status, 'success')
        self.assertEqual(runs[0].output_preview, '模拟任务执行完毕')


# =====================================================================
# 2. 消息合并处理 (Coalescing)
# =====================================================================
class MessageCoalescingTests(IsolatedTestCase):
    def test_same_sender_merges_three_messages_and_images(self):
        async def scenario():
            st = self.make_storage()
            img1 = self.home / 'shot_a.png'
            img2 = self.home / 'shot_b.png'
            img1.write_bytes(b'PNG_FAKE_1')
            img2.write_bytes(b'PNG_FAKE_2')

            backend = FakeAsyncBackend(reply_text='ok')
            replies = []

            async def reply_fn(chat_id, text, root_id=None, quote_id=None):
                replies.append((chat_id, text, root_id))
                return 'm_reply'

            cfg = self.base_cfg(coalesce_seconds=0.2, coalesce_max_seconds=0.6)
            disp = AgentDispatcher(backend, reply_fn, cfg=cfg, storage=st)
            try:
                now = int(time.time())
                for i, (txt, imgs) in enumerate([
                    ('第一句：请帮我查一下接口文档', [{'path': str(img1), 'key': 'k1'}]),
                    ('第二句：重点看鉴权字段', [{'path': str(img2), 'key': 'k2'}]),
                    ('第三句：顺便给个示例', [{'path': str(img1), 'key': 'k1'}]),  # 重复图片应去重
                ], 1):
                    await disp.submit(
                        {
                            'msg_id': f'm_{i}',
                            'chat_id': 'c_coal',
                            'chat_type': 2,
                            'chat_type_name': 'group',
                            'anchor': '',
                            'from_id': 'u_alice',
                            'content': txt,
                            'create_time': now + i,
                            '_images': imgs,
                        },
                        chat_name='研发讨论组',
                        sender_name='林测试',
                        my_user_id='u_me',
                    )
                    await asyncio.sleep(0.05)

                ok = await self._wait_until(lambda: len(backend.calls) == 1 and disp.stats()['busy'] == 0, timeout=2.5)
                self.assertTrue(ok, f'预期合并为 1 次调用，实际: {len(backend.calls)}')
                await asyncio.sleep(0.35)
                self.assertEqual(len(backend.calls), 1)
                call = backend.calls[0]
                self.assertIn('<messages count="3">', call['prompt'])
                self.assertIn('第一句：请帮我查一下接口文档', call['prompt'])
                self.assertIn('第二句：重点看鉴权字段', call['prompt'])
                self.assertIn('第三句：顺便给个示例', call['prompt'])
                self.assertEqual(call['images'], [str(img1), str(img2)])
            finally:
                await disp.shutdown()

        asyncio.run(scenario())

    def test_different_senders_do_not_merge(self):
        async def scenario():
            st = self.make_storage()
            backend = FakeAsyncBackend(reply_text='ok')

            async def reply_fn(*a, **kw):
                return 'm_r'

            cfg = self.base_cfg(coalesce_seconds=0.2, coalesce_max_seconds=0.6)
            disp = AgentDispatcher(backend, reply_fn, cfg=cfg, storage=st)
            try:
                now = int(time.time())
                await disp.submit(
                    {'msg_id': 'ms1', 'chat_id': 'c_sep', 'chat_type': 2, 'from_id': 'u_a', 'content': '甲的提问', 'create_time': now},
                    chat_name='产品群', sender_name='用户甲', my_user_id='u_me',
                )
                await disp.submit(
                    {'msg_id': 'ms2', 'chat_id': 'c_sep', 'chat_type': 2, 'from_id': 'u_b', 'content': '乙的提问', 'create_time': now + 1},
                    chat_name='产品群', sender_name='用户乙', my_user_id='u_me',
                )
                ok = await self._wait_until(lambda: len(backend.calls) == 2 and disp.stats()['busy'] == 0, timeout=2.5)
                self.assertTrue(ok, f'预期两位发送者产生 2 次独立调用，实际: {len(backend.calls)}')
                prompts = [c['prompt'] for c in backend.calls]
                self.assertTrue(any('甲的提问' in p and '乙的提问' not in p for p in prompts))
                self.assertTrue(any('乙的提问' in p and '甲的提问' not in p for p in prompts))
                self.assertFalse(any('<messages count=' in p for p in prompts))
            finally:
                await disp.shutdown()

        asyncio.run(scenario())

    def test_stop_command_cancels_buffered_messages(self):
        async def scenario():
            st = self.make_storage()
            backend = FakeAsyncBackend(reply_text='ok')
            replies = []

            async def reply_fn(chat_id, text, root_id=None, quote_id=None):
                replies.append((chat_id, text, root_id))
                return 'm_stop_ack'

            cfg = self.base_cfg(coalesce_seconds=0.2, coalesce_max_seconds=0.6)
            disp = AgentDispatcher(backend, reply_fn, cfg=cfg, storage=st)
            try:
                now = int(time.time())
                await disp.submit(
                    {'msg_id': 'mb1', 'chat_id': 'c_stop', 'chat_type': 2, 'from_id': 'u_a', 'content': '待取消消息1', 'create_time': now},
                    chat_name='测试群', sender_name='用户甲', my_user_id='u_me',
                )
                await disp.submit(
                    {'msg_id': 'mb2', 'chat_id': 'c_stop', 'chat_type': 2, 'from_id': 'u_a', 'content': '待取消消息2', 'create_time': now + 1},
                    chat_name='测试群', sender_name='用户甲', my_user_id='u_me',
                )
                self.assertEqual(disp.stats()['coalescing'], 2)

                # 本人发送 /stop 取消缓冲中的消息
                await disp.submit(
                    {'msg_id': 'mb_stop', 'chat_id': 'c_stop', 'chat_type': 2, 'from_id': 'u_me', 'content': '/stop', 'create_time': now + 2},
                    chat_name='测试群', sender_name='我', my_user_id='u_me',
                )
                self.assertEqual(disp.stats()['coalescing'], 0)
                await asyncio.sleep(0.35)
                self.assertEqual(len(backend.calls), 0)
                self.assertEqual(len(replies), 1)
                self.assertIn('清空了 2 条排队消息', replies[0][1])
            finally:
                await disp.shutdown()

        asyncio.run(scenario())


# =====================================================================
# 3. 人工接管与回复前检查 (Human Takeover & Assist Mode)
# =====================================================================
class HumanTakeoverAndAssistTests(IsolatedTestCase):
    def test_human_first_interrupts_inflight_drains_pauses_and_skips(self):
        async def scenario():
            st = self.make_storage()
            gate = asyncio.Event()
            backend = FakeAsyncBackend(reply_text='slow', block_event=gate)

            async def reply_fn(*a, **kw):
                return 'm_r'

            cfg = self.base_cfg(takeover_mode='human_first', takeover_pause_minutes=15)
            disp = AgentDispatcher(backend, reply_fn, cfg=cfg, storage=st)
            try:
                now = int(time.time())
                await disp.submit(
                    {'msg_id': 'ht1', 'chat_id': 'c_takeover', 'chat_type': 1, 'from_id': 'u_peer', 'content': '第一条问题', 'create_time': now},
                    chat_name='王同学', sender_name='王同学', my_user_id='u_me',
                )
                await disp.submit(
                    {'msg_id': 'ht2', 'chat_id': 'c_takeover', 'chat_type': 1, 'from_id': 'u_peer', 'content': '第二条排队问题', 'create_time': now + 1},
                    chat_name='王同学', sender_name='王同学', my_user_id='u_me',
                )
                self.assertTrue(await self._wait_until(lambda: disp.stats()['busy'] == 1 and disp.stats()['queued'] == 1))

                res = disp.notify_human_reply('c_takeover', ts=now + 2)
                self.assertEqual(res['interrupted'], 1)
                self.assertEqual(res['drained'], 1)
                self.assertEqual(res['paused_minutes'], 15)

                self.assertTrue(await self._wait_until(lambda: disp.stats()['busy'] == 0 and backend.cancelled_count == 1))
                self.assertTrue(st.takeover_is_paused('c_takeover'))

                # 暂停期间后续消息应被跳过，不再触发 backend
                calls_before = len(backend.calls)
                await disp.submit(
                    {'msg_id': 'ht3', 'chat_id': 'c_takeover', 'chat_type': 1, 'from_id': 'u_peer', 'content': '暂停期间新消息', 'create_time': now + 5},
                    chat_name='王同学', sender_name='王同学', my_user_id='u_me',
                )
                await asyncio.sleep(0.1)
                self.assertEqual(len(backend.calls), calls_before)
            finally:
                gate.set()
                await disp.shutdown()

        asyncio.run(scenario())

    def test_pre_reply_human_check_aborts_cli_send(self):
        st = self.make_storage()
        accounts.save_settings('default', {'takeover_mode': 'human_first', 'pre_reply_human_check': True})
        trigger_ts = int(time.time()) - 20

        # 场景 A: 触发时间后本人已人工回复（非 agent_sent）
        st.save_message(
            {'msg_id': 'm_agent_echo', 'chat_id': 'c_chk1', 'from_id': 'u_me', 'content': 'Agent 之前发的', 'create_time': trigger_ts + 2},
            sender_name='我', chat_name='客户群', direction='out',
        )
        st.mark_agent_sent('m_agent_echo', 'c_chk1')
        # 仅有 agent_sent 消息时不应误判为人工介入
        self.assertFalse(st.has_human_reply_after('c_chk1', trigger_ts))

        st.save_message(
            {'msg_id': 'm_human_1', 'chat_id': 'c_chk1', 'from_id': 'u_me', 'content': '我来直接跟进', 'create_time': trigger_ts + 5},
            sender_name='我', chat_name='客户群', direction='out',
        )
        run_id_a = st.agent_run_start('c_chk1:', 'c_chk1', '客户群', '', 'u_peer', '客户甲', ['m_in1'], '请确认报价')
        self.assertTrue(st.has_human_reply_after('c_chk1', trigger_ts))

        args_a = argparse.Namespace(
            account=None, chat_id='c_chk1', text=['这是 AI 拟好的回复'], root=None, quote=None,
            markdown=True, mention=[], image=[], file=[], force=False,
        )
        buf = io.StringIO()
        with patch.dict(os.environ, {
            'LARKX_AGENT': '1',
            'LARKX_RUN_ID': str(run_id_a),
            'LARKX_TRIGGER_TIME': str(trigger_ts),
        }), patch.object(cli, 'LarkClient') as mock_client, contextlib.redirect_stdout(buf):
            rc = cli.cmd_send(args_a)

        self.assertEqual(rc, 0)
        mock_client.assert_not_called()
        self.assertIn('已取消发送', buf.getvalue())
        with st.Session() as s:
            self.assertEqual(s.get(AgentRun, run_id_a).status, 'skipped_human')

        # 场景 B: 会话已被手动暂停接管
        st.takeover_set_pause('c_chk2', 10, reason='测试手动暂停')
        run_id_b = st.agent_run_start('c_chk2:', 'c_chk2', '暂停群', '', 'u_peer', '客户乙', ['m_in2'], '进度如何')
        args_b = argparse.Namespace(
            account=None, chat_id='c_chk2', text=['自动回复文本'], root=None, quote=None,
            markdown=False, mention=[], image=[], file=[], force=False,
        )
        with patch.dict(os.environ, {
            'LARKX_AGENT': '1',
            'LARKX_RUN_ID': str(run_id_b),
            'LARKX_TRIGGER_TIME': str(trigger_ts),
        }), patch.object(cli, 'LarkClient') as mock_client, contextlib.redirect_stdout(io.StringIO()):
            rc_b = cli.cmd_send(args_b)

        self.assertEqual(rc_b, 0)
        mock_client.assert_not_called()
        with st.Session() as s:
            self.assertEqual(s.get(AgentRun, run_id_b).status, 'skipped_human')

    def test_assist_mode_saves_reply_draft_and_marks_agent_run_draft(self):
        st = self.make_storage()
        st.update_chat_name('c_assist', '法务评审群', 2)
        accounts.save_settings('default', {'takeover_mode': 'assist', 'pre_reply_human_check': True})
        run_id = st.agent_run_start('c_assist:', 'c_assist', '法务评审群', '', 'u_law', '赵法务', ['m_a1'], '请确认合同第3条')

        args = argparse.Namespace(
            account=None, chat_id='c_assist', text=['合同第3条我们已按最新模板修订，请审阅。'],
            root='r_topic', quote='m_a1', markdown=True, mention=['20001:赵法务'],
            image=[], file=[], force=False,
        )
        out = io.StringIO()
        with patch.dict(os.environ, {
            'LARKX_AGENT': '1',
            'LARKX_RUN_ID': str(run_id),
            'LARKX_TRIGGER_TIME': str(int(time.time()) - 5),
            'LARKX_TRIGGER_SENDER': '赵法务',
            'LARKX_TRIGGER_PREVIEW': '请确认合同第3条',
        }), patch.object(cli, 'LarkClient') as mock_client, contextlib.redirect_stdout(out):
            rc = cli.cmd_send(args)

        self.assertEqual(rc, 0)
        mock_client.assert_not_called()
        self.assertIn('已保存回复草稿', out.getvalue())

        drafts = st.draft_list(status='pending', chat_id='c_assist')
        self.assertEqual(len(drafts), 1)
        d = drafts[0]
        self.assertEqual(d.content, '合同第3条我们已按最新模板修订，请审阅。')
        self.assertEqual(d.chat_name, '法务评审群')
        self.assertEqual(d.anchor, 'r_topic')
        self.assertEqual(d.quote_id, 'm_a1')
        self.assertEqual(d.markdown, 1)
        self.assertEqual(json.loads(d.mentions_json), [{'user_id': '20001', 'name': '赵法务'}])
        self.assertEqual(d.trigger_sender, '赵法务')

        # agent_run_finish(status='success') 不应覆盖已记录的 draft 终态
        st.agent_run_finish(run_id, status='success', duration_ms=420)
        with st.Session() as s:
            row = s.get(AgentRun, run_id)
            self.assertEqual(row.status, 'draft')


# =====================================================================
# 4. 防 AI 互相无限回复熔断 (LoopGuard)
# =====================================================================
class AntiLoopGuardTests(IsolatedTestCase):
    def test_ai_marker_detection(self):
        cfg = self.base_cfg(
            anti_loop_enabled=True,
            anti_loop_ai_markers=['数字分身', '🤖', 'AutoBotX'],
            reply_signature='—— 小蓝分身',
        )
        guard = LoopGuard(cfg)
        self.assertTrue(guard.is_likely_ai({'content': '您好，我是张三的数字分身'}))
        self.assertTrue(guard.is_likely_ai({'content': '🤖 已为您记录需求'}))
        self.assertTrue(guard.is_likely_ai({'content': '来自 AutoBotX 的同步消息'}))
        self.assertTrue(guard.is_likely_ai({'content': '收到\n\n—— 小蓝分身'}))
        self.assertTrue(guard.is_likely_ai({'content': '普通文本', 'is_bot': True}))
        self.assertFalse(guard.is_likely_ai({'content': '下午两点会议室302碰一下方案'}))

    def test_ai_marker_bot_boundaries_and_no_false_positives(self):
        expected_defaults = ['数字分身', 'AI助理', 'AI 助理', 'AI助手', 'AI 助手', 'AI回复', '-bot', '🤖']
        self.assertEqual(config.DEFAULTS['anti_loop_ai_markers'], expected_defaults)
        self.assertEqual(SettingsIn(agent_backend='claude').anti_loop_ai_markers, expected_defaults)

        default_guard = LoopGuard(self.base_cfg(anti_loop_enabled=True))
        for text in (
            '好的，已处理\nAI回复',
            '已收到，稍后反馈\n某人-bot',
            '已收到，稍后反馈\nAlice-Bot',
            '已处理完毕\n\n某人Bot',
            '已处理完毕\n\nHelperBot',
            '已处理完毕\n小助手 bot',
            '已处理 —— 某人Bot',
            '收到 -- HelperBot',
        ):
            with self.subTest(positive=text):
                self.assertTrue(default_guard.is_likely_ai({'content': text}), f'应识别为 AI: {text!r}')

        # 包含短 ASCII marker "bot" 与自定义 marker 时，也不能误伤普通英文单词
        strict_guard = LoopGuard(self.base_cfg(
            anti_loop_enabled=True,
            anti_loop_ai_markers=[*expected_defaults, 'bot', 'CustomBotRelay'],
        ))
        self.assertTrue(strict_guard.is_likely_ai({'content': '来自 CustomBotRelay 的同步消息'}))
        self.assertTrue(strict_guard.is_likely_ai({'content': '这是 bot 自动回复'}))

        for safe_text in (
            '请看页面 bottom 位置的按钮',
            '前端页面用 bootstrap 搭好了',
            '测试服务器需要 reboot 一下',
            '那个 robot 定时任务跑完了吗',
            '帮我检查一下 robot',
            '请把 margin-bottom 改成 12px',
            '说明 -- 请看页面 bottom 并 reboot robot',
            '需求同步 —— 请确认 email 和 main 分支',
        ):
            with self.subTest(negative=safe_text):
                self.assertFalse(default_guard.is_likely_ai({'content': safe_text}), f'默认规则误伤: {safe_text!r}')
                self.assertFalse(strict_guard.is_likely_ai({'content': safe_text}), f'含 bot 词时误伤: {safe_text!r}')

    def test_default_instructions_context_and_redlines(self):
        self.assertIn('lark messages', INSTRUCTIONS)
        self.assertIn('--limit 15', INSTRUCTIONS)
        self.assertIn('主动追问', INSTRUCTIONS)
        self.assertIn('复现步骤', INSTRUCTIONS)
        self.assertIn('<chat_rules>', INSTRUCTIONS)
        self.assertIn('不重复', INSTRUCTIONS)
        self.assertIn('高危操作', INSTRUCTIONS)
        self.assertIn('排期', INSTRUCTIONS)
        self.assertIn('不可逆', INSTRUCTIONS)
        self.assertIn('编造', INSTRUCTIONS)
        self.assertIn('客服', INSTRUCTIONS)
        self.assertIn('非技术', INSTRUCTIONS)
        self.assertIn('大白话', INSTRUCTIONS)
        self.assertIn('黑话', INSTRUCTIONS)
        self.assertIn('话术', INSTRUCTIONS)

    def test_courtesy_echo_suppression(self):
        guard = LoopGuard(self.base_cfg(anti_loop_enabled=True))
        t0 = 1_700_000_000.0
        guard.record_reply('c_loop', 'u_bot', now=t0)

        for phrase in ('收到', '谢谢！', '好的', '收到\n\n—— 数字分身'):
            allowed, reason = guard.check(
                {'chat_id': 'c_loop', 'from_id': 'u_bot', 'content': phrase},
                now=t0 + 20,
            )
            self.assertFalse(allowed, f'客套词 {phrase!r} 应被拦截')
            self.assertIn('客套', reason)

        # 超过 90 秒窗口后，非客套长消息允许通过
        allowed, _ = guard.check(
            {'chat_id': 'c_loop', 'from_id': 'u_bot', 'content': '请帮我确认发布窗口具体时间点'},
            now=t0 + 120,
        )
        self.assertTrue(allowed)

    def test_consecutive_ai_turn_cap_and_reset_chat(self):
        guard = LoopGuard(self.base_cfg(
            anti_loop_enabled=True,
            anti_loop_max_turns=3,
            anti_loop_window_seconds=300,
            anti_loop_cooldown_seconds=600,
        ))
        t0 = 1_700_000_000.0
        for i in range(3):
            guard.record_reply('c_ai', 'u_ai', now=t0 + i * 20)

        allowed, reason = guard.check(
            {'chat_id': 'c_ai', 'from_id': 'u_ai', 'content': '🤖 继续讨论下一个细节'},
            now=t0 + 70,
        )
        self.assertFalse(allowed)
        self.assertIn('熔断', reason)

        blocks = guard.active_blocks(now=t0 + 75)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]['scope'], 'pair')
        self.assertEqual(blocks[0]['chat_id'], 'c_ai')

        # 冷却期内连普通消息也被拦
        allowed_cd, _ = guard.check(
            {'chat_id': 'c_ai', 'from_id': 'u_ai', 'content': '再次发消息'},
            now=t0 + 100,
        )
        self.assertFalse(allowed_cd)

        # reset_chat 清空计数与冷却
        guard.reset_chat('c_ai')
        self.assertEqual(guard.active_blocks(now=t0 + 100), [])
        allowed_after, _ = guard.check(
            {'chat_id': 'c_ai', 'from_id': 'u_ai', 'content': '🤖 人工重置后再聊'},
            now=t0 + 101,
        )
        self.assertTrue(allowed_after)

    def test_unsigned_rapid_pingpong_and_chat_storm_cap(self):
        # 1) 无署名高频乒乓 (pingpong_limit = max_turns + 2 = 4)
        guard = LoopGuard(self.base_cfg(
            anti_loop_enabled=True,
            anti_loop_max_turns=2,
            anti_loop_window_seconds=300,
            anti_loop_cooldown_seconds=600,
            anti_loop_chat_max_replies=10,
        ))
        t0 = 1_700_001_000.0
        for i in range(4):
            guard.record_reply('c_pp', 'u_unsigned', now=t0 + i * 15)
        allowed, reason = guard.check(
            {'chat_id': 'c_pp', 'from_id': 'u_unsigned', 'content': '这里还有个无署名补充问题'},
            now=t0 + 65,
        )
        self.assertFalse(allowed)
        self.assertIn('高频互聊熔断', reason)

        # 2) 单群多 AI 风暴封顶
        guard_storm = LoopGuard(self.base_cfg(
            anti_loop_enabled=True,
            anti_loop_max_turns=5,
            anti_loop_window_seconds=300,
            anti_loop_cooldown_seconds=600,
            anti_loop_chat_max_replies=4,
        ))
        for i in range(4):
            guard_storm.record_reply('c_storm', f'u_peer_{i}', now=t0 + i * 10)
        allowed_storm, reason_storm = guard_storm.check(
            {'chat_id': 'c_storm', 'from_id': 'u_peer_new', 'content': '新成员提问'},
            now=t0 + 50,
        )
        self.assertFalse(allowed_storm)
        self.assertIn('群聊风暴熔断', reason_storm)
        chat_blocks = [b for b in guard_storm.active_blocks(now=t0 + 55) if b['scope'] == 'chat']
        self.assertEqual(len(chat_blocks), 1)
        self.assertEqual(chat_blocks[0]['chat_id'], 'c_storm')

    def test_dispatcher_records_skipped_loop_event(self):
        async def scenario():
            st = self.make_storage()
            backend = FakeAsyncBackend(reply_text='ok')

            async def reply_fn(*a, **kw):
                return 'm_r'

            cfg = self.base_cfg(anti_loop_enabled=True, anti_loop_max_turns=1, anti_loop_cooldown_seconds=300)
            disp = AgentDispatcher(backend, reply_fn, cfg=cfg, storage=st)
            try:
                now = int(time.time())
                disp.loop_guard.record_reply('c_disp_loop', 'u_other_ai', now=now - 5)
                await disp.submit(
                    {'msg_id': 'mloop1', 'chat_id': 'c_disp_loop', 'chat_type': 2, 'from_id': 'u_other_ai', 'content': '🤖 你好，再确认一下', 'create_time': now},
                    chat_name='机器人群', sender_name='对方分身', my_user_id='u_me',
                )
                await asyncio.sleep(0.05)
                self.assertEqual(len(backend.calls), 0)
                stats = st.agent_run_stats(now - 60)
                self.assertEqual(stats['skipped_loop'], 1)
            finally:
                await disp.shutdown()

        asyncio.run(scenario())


# =====================================================================
# 5. 分层长期记忆与严格防串群隔离
# =====================================================================
class ScopedMemoryTests(IsolatedTestCase):
    def test_crud_limits_legacy_and_strict_isolation(self):
        acct = 'default'
        # 兼容旧版根目录 memory.md
        legacy_file = accounts.home_of(acct) / 'memory.md'
        legacy_file.write_text('旧版偏好：回复尽量简洁\n§\n工作时区：UTC+8\n', encoding='utf-8')
        self.assertEqual(memory.entries(acct, 'personal'), ['旧版偏好：回复尽量简洁', '工作时区：UTC+8'])

        # personal / chat / project CRUD
        memory.add(acct, '个人常用语言：Python 与 TypeScript', scope='personal')
        memory.edit(acct, 2, '工作时区：东八区', scope='personal')
        self.assertEqual(memory.entries(acct, 'personal')[1], '工作时区：东八区')
        memory.remove(acct, 1, scope='personal')
        self.assertEqual(len(memory.entries(acct, 'personal')), 2)

        # per-scope 字数上限校验 (chat=1500, personal=2000, project=2000)
        with self.assertRaises(memory.MemoryEditError):
            memory.add(acct, 'P' * 2001, scope='personal')
        memory.add(acct, '群聊C1内部约定：每周三发布预发环境', scope='chat', target='c1')
        with self.assertRaises(memory.MemoryEditError):
            memory.add(acct, 'A' * 1500, scope='chat', target='c1')
        memory.add(acct, '群聊C2机密预算：本季度上限 80 万', scope='chat', target='c2')

        # 项目创建与会话绑定
        p1 = memory.create_project(acct, '星云项目', description='核心平台升级', chats=['c1'])
        p2 = memory.create_project(acct, '海王星项目', description='独立保密探索', chats=['c2'])
        memory.add(acct, '星云项目规范：接口统一返回 trace_id', scope='project', target=p1['id'])
        with self.assertRaises(memory.MemoryEditError):
            memory.add(acct, 'X' * 2000, scope='project', target=p1['id'])
        memory.add(acct, '海王星机密代号：NEPTUNE-999', scope='project', target=p2['id'])

        # 严格隔离校验: c1 可见 personal + c1 + P1，绝对不能出现 c2 或 P2 的内容
        block_c1 = memory.prompt_block(acct, chat_id='c1')
        self.assertIn('个人常用语言：Python 与 TypeScript', block_c1)
        self.assertIn('群聊C1内部约定：每周三发布预发环境', block_c1)
        self.assertIn('星云项目规范：接口统一返回 trace_id', block_c1)
        self.assertNotIn('群聊C2机密预算', block_c1)
        self.assertNotIn('NEPTUNE-999', block_c1)

        # 通过 set_chat_projects 切换绑定后隔离立即生效
        memory.set_chat_projects(acct, 'c1', [])
        block_c1_unbound = memory.prompt_block(acct, chat_id='c1')
        self.assertNotIn('星云项目规范', block_c1_unbound)

        # 群聊记忆清单与项目删除
        chat_mems = memory.list_chat_memories(acct)
        self.assertEqual({m['chat_id'] for m in chat_mems}, {'c1', 'c2'})
        self.assertTrue(memory.delete_project(acct, p2['id']))
        self.assertEqual([p['id'] for p in memory.list_projects(acct)], [p1['id']])

    def test_cli_cmd_memory_chat_and_project_scopes(self):
        acct = 'default'
        proj = memory.create_project(acct, 'CLI测试项目')
        with contextlib.redirect_stdout(io.StringIO()):
            rc1 = cli.cmd_memory(argparse.Namespace(
                account=acct, action='add', scope='chat', chat='c_cli', project='', args=['CLI群聊记忆一条'],
            ))
            rc2 = cli.cmd_memory(argparse.Namespace(
                account=acct, action='add', scope='project', chat='', project=proj['id'], args=['CLI项目记忆一条'],
            ))
            rc3 = cli.cmd_memory(argparse.Namespace(
                account=acct, action='edit', scope='chat', chat='c_cli', project='', args=['1', 'CLI群聊记忆已修改'],
            ))
        self.assertEqual((rc1, rc2, rc3), (0, 0, 0))
        self.assertEqual(memory.entries(acct, 'chat', 'c_cli'), ['CLI群聊记忆已修改'])
        self.assertEqual(memory.entries(acct, 'project', proj['id']), ['CLI项目记忆一条'])

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc4 = cli.cmd_memory(argparse.Namespace(
                account=acct, action='list', scope='project', chat='', project=proj['id'], args=[],
            ))
        self.assertEqual(rc4, 0)
        self.assertIn('CLI项目记忆一条', out.getvalue())


# =====================================================================
# 6. 每日回顾与工作简报
# =====================================================================
class DailyReviewAndBriefingTests(IsolatedTestCase):
    def test_parse_daily_briefing_json_and_fallback(self):
        payload = {
            'summary': '今天完成了订单模块联调，推进了发布检查清单。',
            'important_items': [{'level': 'high', 'chat': '核心研发群', 'chat_id': 'c1', 'title': '周四封板', 'detail': '下午6点前合并'}],
            'followups': [{'who': '测试同学', 'chat': '核心研发群', 'chat_id': 'c1', 'content': '确认回归用例结果'}],
        }
        raw = f'回顾整理完成。\n<daily_briefing>\n```json\n{json.dumps(payload, ensure_ascii=False)}\n```\n</daily_briefing>'
        parsed = memory.parse_daily_briefing(raw)
        self.assertEqual(parsed['summary'], payload['summary'])
        self.assertEqual(len(parsed['important_items']), 1)
        self.assertEqual(parsed['followups'][0]['who'], '测试同学')

        plain = memory.parse_daily_briefing('今天主要处理了两项线上排查，没有额外阻塞。')
        self.assertEqual(plain['summary'], '今天主要处理了两项线上排查，没有额外阻塞。')
        self.assertEqual(plain['important_items'], [])
        self.assertEqual(plain['followups'], [])
        self.assertEqual(memory.parse_daily_briefing(''), {})

    def test_dispatcher_enqueue_review_persists_briefing(self):
        async def scenario():
            st = self.make_storage()
            briefing_json = json.dumps({
                'summary': '今日重点同步了需求排期与灰度计划。',
                'important_items': [{'level': 'medium', 'chat': '产品群', 'chat_id': 'c_p', 'title': '灰度时间', 'detail': '明早10点'}],
                'followups': [{'who': '陈产品', 'chat': '产品群', 'chat_id': 'c_p', 'content': '补齐埋点文档'}],
            }, ensure_ascii=False)
            backend = FakeAsyncBackend(reply_text=f'<daily_briefing>{briefing_json}</daily_briefing>')

            async def reply_fn(*a, **kw):
                return 'm_r'

            disp = AgentDispatcher(backend, reply_fn, cfg=self.base_cfg(memory_enabled=True), storage=st)
            try:
                started = await disp.enqueue_review('## 产品群 (chat_id=c_p)\n陈产品: 明早10点灰度', stats={'messages': 12, 'chats': 2})
                self.assertTrue(started)
                self.assertTrue(await self._wait_until(lambda: st.briefing_latest() is not None))
                row = st.briefing_latest()
                self.assertEqual(row.summary, '今日重点同步了需求排期与灰度计划。')
                self.assertEqual(json.loads(row.important_items_json)[0]['title'], '灰度时间')
                self.assertEqual(json.loads(row.followups_json)[0]['who'], '陈产品')
                self.assertEqual(json.loads(row.stats_json), {'messages': 12, 'chats': 2})
            finally:
                await disp.shutdown()

        asyncio.run(scenario())


# =====================================================================
# 7. 定时任务执行历史
# =====================================================================
class ScheduledTaskRunsTests(IsolatedTestCase):
    def test_task_run_lifecycle_and_expired_recording(self):
        st = self.make_storage()
        st.update_chat_name('c_task', '运维值班群', 2)
        t1_id = st.task_add('c_task', '', 'daily', '发送巡检摘要', run_at=int(time.time()) + 300, daily_at='09:00')
        t2_id = st.task_add('c_task', '', 'once', '一次性提醒', run_at=int(time.time()) - 7200)
        tasks_by_id = {t.id: t for t in st.task_list()}

        run1 = st.task_run_start(tasks_by_id[t1_id])
        st.task_run_finish(run1, 'failed', error='模拟子进程异常', output_preview='stderr...')
        t1_after_fail = next(t for t in st.task_list() if t.id == t1_id)
        self.assertEqual(t1_after_fail.run_count, 1)
        self.assertEqual(t1_after_fail.last_status, 'failed')
        self.assertEqual(t1_after_fail.last_error, '模拟子进程异常')

        run2 = st.task_run_start(t1_after_fail)
        st.task_run_finish(run2, 'success', output_preview='巡检正常')
        t1_after_ok = next(t for t in st.task_list() if t.id == t1_id)
        self.assertEqual(t1_after_ok.run_count, 2)
        self.assertEqual(t1_after_ok.last_status, 'success')
        self.assertEqual(t1_after_ok.last_error, '')

        st.task_run_record_expired(tasks_by_id[t2_id])

        t1_runs = st.task_runs_list(task_id=t1_id)
        self.assertEqual([r.status for r in t1_runs], ['success', 'failed'])
        self.assertEqual(t1_runs[0].chat_name, '运维值班群')

        all_runs = st.task_runs_list(limit=10)
        self.assertEqual(len(all_runs), 3)
        self.assertIn('expired', [r.status for r in all_runs])


# =====================================================================
# 8. 智能待办中心
# =====================================================================
class SmartTodoCenterTests(IsolatedTestCase):
    def test_todo_storage_dedup_states_reminders_and_counts(self):
        st = self.make_storage()
        st.update_chat_name('c_todo', '项目协同群', 2)
        now = int(time.time())

        # Agent 创建的同标题同群待办自动去重
        a1 = st.todo_add('核对接口错误码清单', source_chat_id='c_todo', status='pending_confirm', created_by='agent')
        a2 = st.todo_add('核对接口错误码清单', source_chat_id='c_todo', status='pending_confirm', created_by='agent')
        self.assertEqual(a1.id, a2.id)
        self.assertEqual(a1.source_chat_name, '项目协同群')

        # 确认 -> 延期 -> 完成 -> 忽略
        confirmed = st.todo_update(a1.id, status='open', due_at=now - 60, due_text='刚才')
        self.assertEqual(confirmed.status, 'open')

        due_list = st.todo_due_unreminded(now=now)
        self.assertEqual([x.id for x in due_list], [a1.id])
        st.todo_mark_reminded(a1.id)
        self.assertEqual(st.todo_due_unreminded(now=now), [])

        # 延期并设置新截止时间会重置 reminded
        snoozed = st.todo_update(a1.id, status='snoozed', due_at=now + 10)
        self.assertEqual(snoozed.status, 'snoozed')
        self.assertEqual(snoozed.reminded, 0)
        self.assertEqual([x.id for x in st.todo_due_unreminded(now=now + 20)], [a1.id])

        done = st.todo_update(a1.id, status='done')
        self.assertGreater(done.completed_at, 0)

        # 新增一条逾期未完成与一条忽略，核对统计
        t_over = st.todo_add('补交测试报告', due_at=now - 120, status='open', created_by='user')
        t_ign = st.todo_add('无关闲聊项', status='pending_confirm', created_by='agent')
        st.todo_update(t_ign.id, status='ignored')

        counts = st.todo_counts()
        self.assertEqual(counts.get('done'), 1)
        self.assertEqual(counts.get('open'), 1)
        self.assertEqual(counts.get('ignored'), 1)
        self.assertEqual(counts.get('overdue'), 1)
        self.assertTrue(st.todo_delete(t_over.id))

    def test_parse_extracted_todos_and_cli_cmd_todo(self):
        raw = (
            '提取完成：\n<todos>\n'
            '[{"title":"整理压测结果","detail":"对比 QPS","role":"assigned_to_me","priority":"high","due_text":"明天下午","chat_id":"c1","sender":"孙工"},'
            '{"title":"","detail":"应跳过空标题"}]\n</todos>'
        )
        items = reports.parse_extracted_todos(raw)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['title'], '整理压测结果')
        self.assertEqual(reports.parse_extracted_todos('没有待办内容'), [])

        with contextlib.redirect_stdout(io.StringIO()):
            rc_add = cli.cmd_todo(argparse.Namespace(
                account=None, action='add', args=['准备演示脚本'], detail='包含三个场景',
                role='my_commitment', priority='high', due='', due_in='2h',
                chat='c_demo', msg='m_1', sender='周同学', pending=True,
            ))
        self.assertEqual(rc_add, 0)
        st = self.make_storage()
        rows = st.todo_list()
        self.assertEqual(len(rows), 1)
        tid = rows[0].id
        self.assertEqual(rows[0].status, 'pending_confirm')
        self.assertGreater(rows[0].due_at, int(time.time()))

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_todo(argparse.Namespace(account=None, action='open', args=[str(tid)])), 0)
            self.assertEqual(cli.cmd_todo(argparse.Namespace(account=None, action='done', args=[str(tid)])), 0)
            self.assertEqual(cli.cmd_todo(argparse.Namespace(account=None, action='ignore', args=[str(tid)])), 0)
            self.assertEqual(cli.cmd_todo(argparse.Namespace(account=None, action='rm', args=[str(tid)])), 0)
        self.assertEqual(st.todo_list(), [])

    def test_dispatcher_enqueue_todo_extract_persists_pending_todos(self):
        async def scenario():
            st = self.make_storage()
            extracted = (
                '<todos>[{"title":"回复财务对账单","detail":"确认 12 月明细","role":"assigned_to_me",'
                '"priority":"high","due_text":"周五前","chat_id":"c_fin","sender":"财务同学"}]</todos>'
            )
            backend = FakeAsyncBackend(reply_text=extracted)

            async def reply_fn(*a, **kw):
                return 'm_r'

            disp = AgentDispatcher(backend, reply_fn, cfg=self.base_cfg(), storage=st)
            try:
                ok = await disp.enqueue_todo_extract('## 财务群 (chat_id=c_fin)\n财务同学: 请周五前回复对账单')
                self.assertTrue(ok)
                self.assertTrue(await self._wait_until(lambda: len(st.todo_list(status='pending_confirm')) == 1))
                row = st.todo_list(status='pending_confirm')[0]
                self.assertEqual(row.title, '回复财务对账单')
                self.assertEqual(row.created_by, 'agent')
                self.assertEqual(row.source_chat_id, 'c_fin')
            finally:
                await disp.shutdown()

        asyncio.run(scenario())


# =====================================================================
# 9. 自动工作日报 / 周报
# =====================================================================
class AutoWorkReportsTests(IsolatedTestCase):
    def _init_temp_git_repo(self) -> Path:
        repo = self.home / 'demo_repo'
        repo.mkdir()
        git_env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
        cmds = [
            ['git', '-C', str(repo), 'init'],
            ['git', '-C', str(repo), 'config', 'user.name', 'Test Developer'],
            ['git', '-C', str(repo), 'config', 'user.email', 'dev@example.test'],
            ['git', '-C', str(repo), 'config', 'commit.gpgsign', 'false'],
        ]
        for cmd in cmds:
            r = subprocess.run(cmd, capture_output=True, text=True, env=git_env, timeout=10)
            self.assertEqual(r.returncode, 0, r.stderr)
        (repo / 'feature.txt').write_text('fictional module v1\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(repo), 'add', 'feature.txt'], check=True, capture_output=True, env=git_env, timeout=10)
        subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'feat: add fictional analytics view'], check=True, capture_output=True, env=git_env, timeout=10)
        return repo

    def test_git_commits_context_parsing_fallback_and_dispatcher_report(self):
        repo = self._init_temp_git_repo()
        now_dt = datetime.now()
        commits = reports.collect_git_commits([str(repo)], now_dt - timedelta(hours=2), now_dt + timedelta(minutes=5))
        self.assertTrue(any('feat: add fictional analytics view' in c['subject'] for c in commits), commits)
        self.assertEqual(commits[0]['repo'], 'demo_repo')

        st = self.make_storage()
        now_ts = int(time.time())
        st.save_message(
            {'msg_id': 'mr1', 'chat_id': 'c_rep', 'chat_type': 2, 'from_id': 'u_peer', 'content': '今天同步一下版本交付时间', 'create_time': now_ts - 60},
            sender_name='李经理', chat_name='交付群', direction='in',
        )
        t_done = st.todo_add('完成接口联调', source_chat_id='c_rep', status='open')
        st.todo_update(t_done.id, status='done')
        st.todo_add('跟进灰度监控', source_chat_id='c_rep', status='open', due_text='明天')
        st.briefing_add(now_dt.strftime('%Y-%m-%d'), '联调进展顺利。')

        cfg = self.base_cfg(report_git_repos=[str(repo)])
        ctx = reports.collect_report_context(st, cfg, my_user_id='u_me', kind='daily', now=now_dt)
        self.assertEqual(ctx['kind'], 'daily')
        self.assertEqual(ctx['evidence']['message_count'], 1)
        self.assertTrue(len(ctx['evidence']['commits']) >= 1)
        self.assertEqual(len(ctx['evidence']['done_todos']), 1)
        self.assertEqual(len(ctx['evidence']['open_todos']), 1)
        self.assertIn('feat: add fictional analytics view', ctx['context_text'])

        self.assertEqual(
            reports.parse_work_report('前置说明\n<work_report>\n### 今日工作总结\n1. 完成联调\n</work_report>'),
            '### 今日工作总结\n1. 完成联调',
        )
        self.assertEqual(reports.parse_work_report('纯文本日报'), '纯文本日报')

        fallback = reports.build_fallback_report(ctx['title'], ctx['evidence'])
        self.assertIn('feat: add fictional analytics view', fallback)
        self.assertIn('完成接口联调', fallback)
        self.assertIn('跟进灰度监控', fallback)

        async def run_report():
            backend = FakeAsyncBackend(reply_text='<work_report>### 今日工作总结\n1. 提交 analytics view</work_report>')
            notified = []

            async def reply_fn(*a, **kw):
                return 'm_r'

            disp = AgentDispatcher(backend, reply_fn, cfg=cfg, storage=st)

            async def on_ready(row):
                notified.append(row.id)

            disp.on_report_ready = on_ready
            try:
                prompt = reports.build_report_prompt('daily', ctx['title'], ctx['context_text'])
                ok = await disp.enqueue_report('daily', ctx['period_key'], ctx['title'], prompt, ctx['evidence'], notify_self=True)
                self.assertTrue(ok)
                self.assertTrue(await self._wait_until(lambda: len(st.report_list(kind='daily')) == 1))
                saved = st.report_list(kind='daily')[0]
                self.assertEqual(saved.status, 'draft')
                self.assertIn('提交 analytics view', saved.content)
                self.assertEqual(notified, [saved.id])
            finally:
                await disp.shutdown()

        asyncio.run(run_report())


# =====================================================================
# 10. 概览统计、实时状态与疑似漏回检测
# =====================================================================
class OverviewAnalyticsAndLiveStatusTests(IsolatedTestCase):
    def test_live_status_stuck_detection_and_interrupt(self):
        async def scenario():
            st = self.make_storage()
            gate = asyncio.Event()
            backend = FakeAsyncBackend(reply_text='done', block_event=gate)

            async def reply_fn(*a, **kw):
                return 'm_r'

            cfg = self.base_cfg(stuck_threshold_seconds=30)
            disp = AgentDispatcher(backend, reply_fn, cfg=cfg, storage=st)
            try:
                now = int(time.time())
                await disp.submit(
                    {'msg_id': 'ml1', 'chat_id': 'c_live', 'chat_type': 2, 'from_id': 'u_p', 'content': '帮我排查测试日志', 'create_time': now},
                    chat_name='研发群', sender_name='吴工', my_user_id='u_me',
                )
                self.assertTrue(await self._wait_until(lambda: disp.stats()['busy'] == 1))
                live1 = disp.live_status()
                self.assertEqual(live1['busy'], 1)
                self.assertEqual(live1['stuck'], 0)
                self.assertEqual(len(live1['active']), 1)
                self.assertEqual(live1['active'][0]['stage'], 'running')
                self.assertFalse(live1['active'][0]['stuck'])

                # 模拟已运行超过阈值，验证 stuck=True
                skey = live1['active'][0]['session_key']
                disp.workers[skey].current_meta['started_at'] = time.time() - 45
                live2 = disp.live_status()
                self.assertEqual(live2['stuck'], 1)
                self.assertTrue(live2['active'][0]['stuck'])
                self.assertGreaterEqual(live2['active'][0]['elapsed_sec'], 44)

                res = disp.interrupt_session(skey)
                self.assertTrue(res['stopped'])
                self.assertTrue(await self._wait_until(lambda: disp.stats()['busy'] == 0))
            finally:
                gate.set()
                await disp.shutdown()

        asyncio.run(scenario())

    def test_agent_run_stats_send_failures_and_suspected_missed(self):
        st = self.make_storage()
        now = int(time.time())
        since = now - 3600

        # 执行统计
        r1 = st.agent_run_start('c1:', 'c1', '群1', '', 'u1', '甲', ['m1'], '问题1')
        st.agent_run_finish(r1, 'success', duration_ms=1000)
        r2 = st.agent_run_start('c2:', 'c2', '群2', '', 'u2', '乙', ['m2'], '问题2')
        st.agent_run_finish(r2, 'success', duration_ms=3000)
        r3 = st.agent_run_start('c_fail:', 'c_fail', '故障群', '', 'u3', '丙', ['m_fail'], '紧急报错')
        st.agent_run_finish(r3, 'failed', duration_ms=500, error='后端返回错误')
        st.agent_run_record_event('c4:', 'c4', '群4', '', 'u4', '丁', ['m4'], '跳过', status='skipped_human')
        st.agent_run_record_event('c5:', 'c5', '群5', '', 'u5', '戊', ['m5'], '互聊', status='skipped_loop')

        stats = st.agent_run_stats(since)
        self.assertEqual(stats['total'], 5)
        self.assertEqual(stats['avg_duration_ms'], 2000)
        self.assertEqual(stats['p95_duration_ms'], 3000)
        self.assertEqual(stats['failed'], 1)
        self.assertEqual(stats['skipped_human'], 1)
        self.assertEqual(stats['skipped_loop'], 1)

        # 发送失败记录
        st.update_chat_name('c_fail', '故障群', 2)
        fid = st.send_failure_add('c_fail', '网络超时', content_preview='尝试回复', source='agent')
        fails = st.send_failures_list(since_ts=since)
        self.assertEqual(len(fails), 1)
        self.assertEqual(fails[0].id, fid)
        self.assertEqual(fails[0].chat_name, '故障群')
        self.assertTrue(st.send_failure_remove(fid))

        # 疑似漏回检测: 失败 run + 未回复私聊; 已回复私聊不计入; dismiss 后消失
        st.save_message(
            {'msg_id': 'm_dm_unreplied', 'chat_id': 'c_dm1', 'chat_type': 1, 'from_id': 'u_dm1', 'content': '请问今天有空沟通吗', 'create_time': now - 300},
            sender_name='郑同事', chat_name='郑同事', direction='in',
        )
        st.save_message(
            {'msg_id': 'm_dm_replied_in', 'chat_id': 'c_dm2', 'chat_type': 1, 'from_id': 'u_dm2', 'content': '已收到材料', 'create_time': now - 300},
            sender_name='冯同事', chat_name='冯同事', direction='in',
        )
        st.save_message(
            {'msg_id': 'm_dm_replied_out', 'chat_id': 'c_dm2', 'chat_type': 1, 'from_id': 'u_me', 'content': '好的收到', 'create_time': now - 100},
            sender_name='我', chat_name='冯同事', direction='out',
        )

        missed = st.suspected_missed_messages(since_ts=since, grace_seconds=120)
        missed_ids = {m['msg_id']: m for m in missed}
        self.assertIn('m_fail', missed_ids)
        self.assertEqual(missed_ids['m_fail']['reason'], '处理失败')
        self.assertIn('m_dm_unreplied', missed_ids)
        self.assertEqual(missed_ids['m_dm_unreplied']['reason'], '私聊未回复')
        self.assertNotIn('m_dm_replied_in', missed_ids)

        st.missed_dismiss('m_dm_unreplied', 'c_dm1')
        missed_after = st.suspected_missed_messages(since_ts=since, grace_seconds=120)
        self.assertNotIn('m_dm_unreplied', {m['msg_id'] for m in missed_after})


# =====================================================================
# 11. Windows 桌面版一键更新 (larkx/web/updater.py)
# =====================================================================
class DesktopUpdaterTests(IsolatedTestCase):
    def test_validate_url_and_pe_header(self):
        updater._validate_url('https://github.com/org/repo/releases/download/v2.2.0/LarkAgentX.exe')
        updater._validate_url('https://objects.githubusercontent.com/github-production-release-asset/foo.exe')
        for bad in (
            'http://github.com/org/repo/releases/download/v2.2.0/LarkAgentX.exe',
            'https://evil.example.com/LarkAgentX.exe',
            'file:///C:/Windows/System32/calc.exe',
            '',
        ):
            with self.assertRaises(ValueError, msg=f'应拒绝 URL: {bad}'):
                updater._validate_url(bad)

        html_file = self.home / 'proxy.exe'
        html_file.write_bytes(b'<!DOCTYPE html><html>blocked</html>')
        self.assertFalse(updater._is_valid_pe(html_file))

        pe_file = self.home / 'valid.exe'
        pe_file.write_bytes(b'MZ' + b'\x90' * 128)
        self.assertTrue(updater._is_valid_pe(pe_file))

    def test_streaming_download_success_and_non_pe_rejection(self):
        def _fake_resp(chunks: list):
            total = sum(len(c) for c in chunks)
            resp = MagicMock()
            resp.headers = {'Content-Length': str(total)}
            resp.raise_for_status = MagicMock()
            resp.iter_content = MagicMock(return_value=iter(chunks))
            resp.__enter__ = MagicMock(return_value=resp)
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        # 1) 有效 PE 流式下载 -> ready & 100%
        mgr = updater.UpdateManager()
        chunks = [b'MZ' + b'\x00' * 1022, b'\x01' * 1024]
        with patch.object(updater.requests, 'get', return_value=_fake_resp(chunks)):
            snap0 = mgr.start_download(
                'https://github.com/org/repo/releases/download/v9.9.9/LarkAgentX-9.9.9.exe',
                'LarkAgentX-9.9.9.exe',
                '9.9.9',
            )
            self.assertIn(snap0['state'], ('downloading', 'ready'))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and mgr.snapshot()['state'] == 'downloading':
                time.sleep(0.02)

        snap = mgr.snapshot()
        self.assertEqual(snap['state'], 'ready')
        self.assertEqual(snap['percent'], 100)
        self.assertEqual(snap['downloaded_bytes'], 2048)
        self.assertEqual(snap['total_bytes'], 2048)
        self.assertTrue(Path(snap['downloaded_path']).is_file())

        # 2) 非 PE（如代理返回的 HTML）-> error
        mgr_bad = updater.UpdateManager()
        with patch.object(updater.requests, 'get', return_value=_fake_resp([b'<html>Access Denied</html>'])):
            mgr_bad.start_download(
                'https://github.com/org/repo/releases/download/v9.9.8/LarkAgentX-9.9.8.exe',
                'LarkAgentX-9.9.8.exe',
                '9.9.8',
            )
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and mgr_bad.snapshot()['state'] == 'downloading':
                time.sleep(0.02)

        bad_snap = mgr_bad.snapshot()
        self.assertEqual(bad_snap['state'], 'error')
        self.assertIn('不是有效的 Windows 可执行程序', bad_snap['error'])

    def test_build_apply_script_contents(self):
        script = updater.build_apply_script(
            old_pid=12345,
            src_exe=Path(r'C:\Users\demo\.larkx\updates\LarkAgentX-2.2.0.exe'),
            dst_exe=Path(r'C:\Apps\LarkAgentX-2.2.0.exe'),
            script_path=Path(r'C:\Users\demo\.larkx\updates\apply_update_12345.ps1'),
        )
        self.assertIn('$oldPid = 12345', script)
        self.assertIn('Get-Process -Id $oldPid', script)
        self.assertIn('Copy-Item -LiteralPath $src -Destination $dst -Force', script)
        self.assertIn('Start-Process -FilePath $launch', script)
        self.assertIn('Remove-Item -LiteralPath $self -Force', script)


# =====================================================================
# 12. Web API FastAPI 离线冒烟测试 (全端点联调)
# =====================================================================
class WebApiSmokeTests(IsolatedTestCase):
    def _make_app_client(self):
        exit_called = []
        mgr = Manager()
        self._managers.append(mgr)
        app = create_app(token='', autostart=False, manager=mgr, on_exit=lambda: exit_called.append(True))
        self.assertIsNotNone(mgr.updater._exit_callback)
        return mgr, _AsgiClient(app), exit_called

    def test_web_api_all_office_endpoints(self):
        mgr, client, _ = self._make_app_client()

        # 非回环 Host 应被安全中间件拦截
        self.assertEqual(_AsgiClient(client.app, host='evil.example').get('/api/meta').status_code, 403)

        # 1) /api/update 与 /api/update/status (mock GitHub API，绝不外连)
        fake_gh = MagicMock()
        fake_gh.status_code = 200
        fake_gh.raise_for_status = MagicMock()
        fake_gh.json = MagicMock(return_value={
            'tag_name': 'v9.9.9',
            'html_url': 'https://github.com/org/repo/releases/tag/v9.9.9',
            'body': '测试发布说明',
            'published_at': '2026-12-28T00:00:00Z',
            'assets': [{'name': 'LarkAgentX-9.9.9.exe', 'browser_download_url': 'https://github.com/org/repo/releases/download/v9.9.9/LarkAgentX-9.9.9.exe'}],
        })
        with patch('requests.get', return_value=fake_gh):
            r_upd = client.get('/api/update?refresh=true')
        self.assertEqual(r_upd.status_code, 200, r_upd.text)
        upd_data = r_upd.json()
        self.assertTrue(upd_data['has_update'])
        self.assertEqual(upd_data['self_update']['state'], 'idle')
        self.assertEqual(client.get('/api/update/status').json()['state'], 'idle')

        # /api/update/download (mock 流式下载有效 PE)
        fake_dl = MagicMock()
        fake_dl.headers = {'Content-Length': '2048'}
        fake_dl.raise_for_status = MagicMock()
        fake_dl.iter_content = MagicMock(return_value=iter([b'MZ' + b'\x00' * 2046]))
        fake_dl.__enter__ = MagicMock(return_value=fake_dl)
        fake_dl.__exit__ = MagicMock(return_value=False)
        with patch.object(updater.requests, 'get', return_value=fake_dl):
            r_dl = client.post('/api/update/download')
            self.assertEqual(r_dl.status_code, 200, r_dl.text)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and client.get('/api/update/status').json()['state'] == 'downloading':
                time.sleep(0.02)
        self.assertEqual(client.get('/api/update/status').json()['state'], 'ready')

        # 2) 创建测试账号并准备种子数据
        r_acc = client.post('/api/accounts', json={'name': '办公测试号', 'region': 'feishu'})
        self.assertEqual(r_acc.status_code, 200, r_acc.text)
        acct_id = r_acc.json()['id']
        st = mgr.storage(acct_id)
        now = int(time.time())
        st.update_chat_name('c_api', '架构评审群', 2)
        st.save_message(
            {'msg_id': 'm_grp_1', 'chat_id': 'c_api', 'chat_type': 2, 'from_id': 'u_peer', 'content': '请确认周四上线清单', 'create_time': now - 300},
            sender_name='陈架构', chat_name='架构评审群', direction='in',
        )
        st.save_message(
            {'msg_id': 'm_missed_dm', 'chat_id': 'c_dm_miss', 'chat_type': 1, 'from_id': 'u_dm', 'content': '有空回一下合同问题吗', 'create_time': now - 400},
            sender_name='林同事', chat_name='林同事', direction='in',
        )

        # 3) /settings (读取 + 更新 + 非法目录校验)
        r_set = client.get(f'/api/accounts/{acct_id}/settings')
        self.assertEqual(r_set.status_code, 200)
        settings_body = r_set.json()
        for key in ('coalesce_seconds', 'coalesce_max_seconds', 'takeover_mode', 'takeover_pause_minutes',
                    'pre_reply_human_check', 'anti_loop_enabled', 'stuck_threshold_seconds',
                    'daily_report_at', 'weekly_report_day', 'weekly_report_at', 'report_send_self', 'report_git_repos'):
            self.assertIn(key, settings_body)

        repo_dir = self.home / 'valid_repo_dir'
        repo_dir.mkdir()
        settings_body.update({
            'coalesce_seconds': 3,
            'coalesce_max_seconds': 15,
            'takeover_mode': 'assist',
            'takeover_pause_minutes': 12,
            'stuck_threshold_seconds': 90,
            'daily_report_at': '18:30',
            'report_git_repos': [str(repo_dir)],
        })
        self.assertEqual(client.put(f'/api/accounts/{acct_id}/settings', json=settings_body).status_code, 200)
        saved_set = client.get(f'/api/accounts/{acct_id}/settings').json()
        self.assertEqual(saved_set['coalesce_seconds'], 3)
        self.assertEqual(saved_set['takeover_mode'], 'assist')
        self.assertEqual(saved_set['report_git_repos'], [str(repo_dir)])

        bad_set = {**settings_body, 'report_git_repos': [str(self.home / 'no_such_dir')]}
        self.assertEqual(client.put(f'/api/accounts/{acct_id}/settings', json=bad_set).status_code, 400)

        # 4) /memory & /memory/projects & /chats/{cid}/projects
        r_proj = client.post(f'/api/accounts/{acct_id}/memory/projects', json={
            'name': '飞跃计划', 'description': 'API 测试项目', 'chats': ['c_api'],
        })
        self.assertEqual(r_proj.status_code, 200, r_proj.text)
        proj_id = r_proj.json()['id']
        self.assertEqual(len(client.get(f'/api/accounts/{acct_id}/memory/projects').json()), 1)
        self.assertEqual(
            client.put(f'/api/accounts/{acct_id}/memory/projects/{proj_id}', json={'description': '已更新描述'}).json()['description'],
            '已更新描述',
        )

        self.assertEqual(client.post(f'/api/accounts/{acct_id}/memory', json={'text': '个人偏好条目', 'scope': 'personal'}).status_code, 200)
        self.assertEqual(client.post(f'/api/accounts/{acct_id}/memory', json={'text': '群内发布规范', 'scope': 'chat', 'target': 'c_api'}).status_code, 200)
        self.assertEqual(client.post(f'/api/accounts/{acct_id}/memory', json={'text': '项目里程碑V2', 'scope': 'project', 'target': proj_id}).status_code, 200)

        r_mem_chat = client.get(f'/api/accounts/{acct_id}/memory?scope=chat&target=c_api')
        self.assertEqual(r_mem_chat.status_code, 200)
        mem_chat_data = r_mem_chat.json()
        self.assertEqual(mem_chat_data['entries'], ['群内发布规范'])
        self.assertEqual(mem_chat_data['chat_memories'][0]['chat_name'], '架构评审群')

        self.assertEqual(
            client.put(f'/api/accounts/{acct_id}/memory/1', json={'text': '群内发布规范(改)', 'scope': 'chat', 'target': 'c_api'}).json()['entries'],
            ['群内发布规范(改)'],
        )
        self.assertEqual(client.delete(f'/api/accounts/{acct_id}/memory/1?scope=chat&target=c_api').json()['entries'], [])

        r_bind = client.put(f'/api/accounts/{acct_id}/chats/c_api/projects', json={'project_ids': [proj_id]})
        self.assertEqual(r_bind.status_code, 200)
        self.assertEqual(r_bind.json()['project_ids'], [proj_id])

        # 5) /briefings
        st.briefing_add('2026-12-28', '测试简报摘要', important_items=[{'level': 'high', 'chat': '架构评审群', 'chat_id': 'c_api', 'title': '封板', 'detail': '18:00'}])
        r_br = client.get(f'/api/accounts/{acct_id}/briefings?limit=14')
        self.assertEqual(r_br.status_code, 200)
        self.assertEqual(len(r_br.json()), 1)
        self.assertEqual(r_br.json()[0]['summary'], '测试简报摘要')

        # 6) /todos
        r_td = client.post(f'/api/accounts/{acct_id}/todos', json={
            'title': '审阅上线脚本', 'source_chat_id': 'c_api', 'role': 'assigned_to_me', 'priority': 'high', 'status': 'open',
        })
        self.assertEqual(r_td.status_code, 200, r_td.text)
        todo_id = r_td.json()['id']
        r_td_list = client.get(f'/api/accounts/{acct_id}/todos?status=all&role=all')
        self.assertEqual(r_td_list.status_code, 200)
        self.assertEqual(len(r_td_list.json()['items']), 1)
        self.assertEqual(r_td_list.json()['counts'].get('open'), 1)
        self.assertEqual(client.put(f'/api/accounts/{acct_id}/todos/{todo_id}', json={'status': 'done'}).json()['status'], 'done')
        self.assertEqual(client.delete(f'/api/accounts/{acct_id}/todos/{todo_id}').status_code, 200)

        # 7) /reports (离线同步降级生成 + 编辑 + mock 发送 + 删除)
        r_gen = client.post(f'/api/accounts/{acct_id}/reports/generate', json={'kind': 'daily'})
        self.assertEqual(r_gen.status_code, 200, r_gen.text)
        gen_data = r_gen.json()
        self.assertEqual(gen_data['mode'], 'sync')
        rep_id = gen_data['report']['id']
        self.assertEqual(len(client.get(f'/api/accounts/{acct_id}/reports?kind=daily').json()), 1)
        self.assertEqual(
            client.put(f'/api/accounts/{acct_id}/reports/{rep_id}', json={'title': '修订后日报', 'content': '### 今日进展\n- 完成联调'}).json()['title'],
            '修订后日报',
        )

        fake_client = MagicMock()
        fake_client.auth = argparse.Namespace(user_id='u_me')
        fake_client.send = MagicMock(return_value='m_sent_001')
        with patch.object(mgr, 'api_client', return_value=fake_client):
            r_rep_send = client.post(f'/api/accounts/{acct_id}/reports/{rep_id}/send', json={'chat_id': 'c_api'})
        self.assertEqual(r_rep_send.status_code, 200, r_rep_send.text)
        self.assertEqual(r_rep_send.json()['report']['status'], 'sent')
        self.assertEqual(client.delete(f'/api/accounts/{acct_id}/reports/{rep_id}').status_code, 200)

        # 8) /drafts (列表 + 编辑 + mock 发送 + 丢弃)
        d1_id = st.draft_add('c_api', '初始草稿内容', markdown=True, trigger_sender='陈架构', trigger_preview='上线清单')
        d2_id = st.draft_add('c_api', '待丢弃草稿', markdown=False)
        self.assertEqual(len(client.get(f'/api/accounts/{acct_id}/drafts?status=pending&chat_id=c_api').json()), 2)
        self.assertEqual(
            client.put(f'/api/accounts/{acct_id}/drafts/{d1_id}', json={'content': '人工微调后的草稿'}).json()['content'],
            '人工微调后的草稿',
        )
        with patch.object(mgr, 'api_client', return_value=fake_client):
            r_ds = client.post(f'/api/accounts/{acct_id}/drafts/{d1_id}/send', json={})
        self.assertEqual(r_ds.status_code, 200, r_ds.text)
        self.assertEqual(r_ds.json()['draft']['status'], 'sent')
        self.assertEqual(client.delete(f'/api/accounts/{acct_id}/drafts/{d2_id}').status_code, 200)

        # 9) /tasks & /tasks/runs
        tid = st.task_add('c_api', '', 'daily', '发送测试巡检', run_at=now + 600, daily_at='09:00')
        t_row = st.task_list()[0]
        tr_id = st.task_run_start(t_row)
        st.task_run_finish(tr_id, 'success', output_preview='巡检通过')
        r_tasks = client.get(f'/api/accounts/{acct_id}/tasks')
        self.assertEqual(r_tasks.status_code, 200)
        self.assertEqual(r_tasks.json()[0]['run_count'], 1)
        self.assertEqual(r_tasks.json()[0]['last_status'], 'success')
        r_runs = client.get(f'/api/accounts/{acct_id}/tasks/runs?task_id={tid}&limit=20')
        self.assertEqual(r_runs.status_code, 200)
        self.assertEqual(len(r_runs.json()), 1)
        self.assertEqual(r_runs.json()[0]['status'], 'success')

        # 10) /chats/{cid}/takeover & enriched /chats
        r_tk_put = client.put(f'/api/accounts/{acct_id}/chats/c_api/takeover', json={'pause_minutes': 10, 'reason': '手动接管中'})
        self.assertEqual(r_tk_put.status_code, 200)
        self.assertTrue(r_tk_put.json()['paused'])
        r_tk_get = client.get(f'/api/accounts/{acct_id}/chats/c_api/takeover')
        self.assertEqual(r_tk_get.status_code, 200)
        self.assertGreater(r_tk_get.json()['remaining_sec'], 0)

        r_chats = client.get(f'/api/accounts/{acct_id}/chats')
        self.assertEqual(r_chats.status_code, 200)
        c_api_item = next(c for c in r_chats.json() if c['chat_id'] == 'c_api')
        self.assertTrue(c_api_item['takeover']['paused'])
        self.assertEqual(c_api_item['project_ids'], [proj_id])

        # 11) /overview, /missed/dismiss, /send-failures, /sessions/interrupt, /antiloop/reset
        fid = st.send_failure_add('c_api', '测试网络错误', content_preview='发送测试', source='web')
        r_ov = client.get(f'/api/accounts/{acct_id}/overview')
        self.assertEqual(r_ov.status_code, 200, r_ov.text)
        ov = r_ov.json()
        self.assertIn('metrics', ov)
        self.assertIn('live', ov)
        self.assertEqual(ov['metrics']['send_failures_7d'], 1)
        self.assertEqual(ov['latest_briefing']['summary'], '测试简报摘要')
        self.assertTrue(any(t['chat_id'] == 'c_api' for t in ov['takeovers']))
        self.assertTrue(any(m['msg_id'] == 'm_missed_dm' for m in ov['missed']))

        r_dis = client.post(f'/api/accounts/{acct_id}/missed/dismiss', json={'msg_id': 'm_missed_dm', 'chat_id': 'c_dm_miss'})
        self.assertEqual(r_dis.status_code, 200)
        ov2 = client.get(f'/api/accounts/{acct_id}/overview').json()
        self.assertFalse(any(m['msg_id'] == 'm_missed_dm' for m in ov2['missed']))

        self.assertEqual(client.delete(f'/api/accounts/{acct_id}/send-failures/{fid}').status_code, 200)
        self.assertEqual(client.post(f'/api/accounts/{acct_id}/sessions/interrupt', json={'session_key': 'c_api:'}).status_code, 200)
        self.assertEqual(client.post(f'/api/accounts/{acct_id}/antiloop/c_api/reset').status_code, 200)
        self.assertEqual(client.delete(f'/api/accounts/{acct_id}/memory/projects/{proj_id}').status_code, 200)


# =====================================================================
# 13. 主动发起私聊 / 自聊对象解析与会话列表自动回填
# =====================================================================
class P2PPeerResolutionTests(IsolatedTestCase):
    def _make_stub_client(self, my_user_id: str = 'u_me') -> LarkClient:
        c = LarkClient.__new__(LarkClient)
        c.auth = argparse.Namespace(user_id=my_user_id)
        c.log = MagicMock()
        return c

    def test_client_get_p2p_peer_normal_self_and_errors(self):
        client = self._make_stub_client('u_me')

        # 1) 普通私聊 key="u_peer:u_me" 与反转顺序 "u_me:u_peer2"
        with patch.object(client, 'get_chat_info', return_value={'type': 1, 'key': 'u_peer:u_me', 'userCount': 2}), \
             patch.object(client, 'get_user_name', return_value='林同事') as mock_name:
            self.assertEqual(client.get_p2p_peer('c_p2p_1'), ('u_peer', '林同事'))
            mock_name.assert_called_once_with('u_peer', 'c_p2p_1')

        with patch.object(client, 'get_chat_info', return_value={'type': 1, 'key': 'u_me:u_peer2', 'userCount': 2}), \
             patch.object(client, 'get_user_name', return_value='王同学') as mock_name2:
            self.assertEqual(client.get_p2p_peer('c_p2p_2'), ('u_peer2', '王同学'))
            mock_name2.assert_called_once_with('u_peer2', 'c_p2p_2')

        # 2) 自聊会话 key="u_me:u_me" 自动追加「（自己）」且不重复追加
        with patch.object(client, 'get_chat_info', return_value={'type': 1, 'key': 'u_me:u_me', 'userCount': 1}), \
             patch.object(client, 'get_user_name', return_value='测试本人'):
            self.assertEqual(client.get_p2p_peer('c_self'), ('u_me', '测试本人（自己）'))

        with patch.object(client, 'get_chat_info', return_value={'type': 1, 'key': 'u_me:u_me', 'userCount': 1}), \
             patch.object(client, 'get_user_name', return_value='测试本人（自己）'):
            self.assertEqual(client.get_p2p_peer('c_self'), ('u_me', '测试本人（自己）'))

        # 3) 查询失败或异常时返回 ('', '')
        with patch.object(client, 'get_chat_info', return_value=None):
            self.assertEqual(client.get_p2p_peer('c_missing'), ('', ''))

        with patch.object(client, 'get_chat_info', side_effect=RuntimeError('offline')):
            self.assertEqual(client.get_p2p_peer('c_err'), ('', ''))

    def test_manager_chats_backfills_unnamed_outgoing_p2p_and_caches(self):
        mgr = Manager()
        self._managers.append(mgr)
        app = create_app(token='', autostart=False, manager=mgr)
        http = _AsgiClient(app)

        acc = mgr.create('私聊测试号', 'feishu')
        acct_id = acc['id']
        auth = LarkAuth(acct_id)
        auth.user_id = 'u_me'
        auth.save()

        st = mgr.storage(acct_id)
        st.save_message(
            {
                'msg_id': 'm_out_first',
                'chat_id': 'c_p2p_out',
                'chat_type': 1,
                'from_id': 'u_me',
                'content': '你好，发一条主动私聊测试消息',
                'create_time': int(time.time()) - 30,
                'position': 1,
            },
            sender_name='测试本人',
            chat_name='',
            direction='out',
        )
        # 回填前本地确实既无会话名也无 peer_id
        self.assertEqual(st.get_chat_name('c_p2p_out'), '')
        before = st.chat_summaries(me='u_me')
        self.assertEqual(before[0]['peer_id'], '')

        fake_client = MagicMock()
        fake_client.get_p2p_peer = MagicMock(return_value=('u_peer_01', '陈测试'))

        with patch.object(mgr, 'api_client', return_value=fake_client):
            # 首次通过异步路由 GET /api/accounts/{id}/chats 自动回填
            r1 = http.get(f'/api/accounts/{acct_id}/chats')
            self.assertEqual(r1.status_code, 200, r1.text)
            rows1 = r1.json()
            self.assertEqual(len(rows1), 1)
            item = rows1[0]
            self.assertEqual(item['chat_id'], 'c_p2p_out')
            self.assertEqual(item['name'], '陈测试')
            self.assertEqual(item['peer_id'], 'u_peer_01')
            self.assertEqual(item['avatar'], f'/api/accounts/{acct_id}/avatars/user/u_peer_01')
            # SQLite chats.name 应已持久化
            self.assertEqual(st.get_chat_name('c_p2p_out'), '陈测试')
            self.assertEqual(fake_client.get_p2p_peer.call_count, 1)

            # 第二次轮询应命中 _p2p_peers 缓存，不再重复调用接口
            rows2 = mgr.chats(acct_id)
            self.assertEqual(rows2[0]['name'], '陈测试')
            self.assertEqual(rows2[0]['peer_id'], 'u_peer_01')
            self.assertEqual(rows2[0]['avatar'], f'/api/accounts/{acct_id}/avatars/user/u_peer_01')
            self.assertEqual(fake_client.get_p2p_peer.call_count, 1)

    def test_manager_chats_p2p_failure_graceful_and_cooldown(self):
        mgr = Manager()
        self._managers.append(mgr)
        acc = mgr.create('离线私聊测试号', 'feishu')
        acct_id = acc['id']
        auth = LarkAuth(acct_id)
        auth.user_id = 'u_me'
        auth.save()

        st = mgr.storage(acct_id)
        st.save_message(
            {
                'msg_id': 'm_out_off',
                'chat_id': 'c_p2p_offline',
                'chat_type': 1,
                'from_id': 'u_me',
                'content': '离线状态下发出的私聊',
                'create_time': int(time.time()) - 10,
                'position': 1,
            },
            sender_name='测试本人',
            chat_name='',
            direction='out',
        )

        with patch.object(mgr, 'api_client', side_effect=RuntimeError('unauthenticated')) as mock_api:
            rows1 = mgr.chats(acct_id)
            self.assertEqual(len(rows1), 1)
            self.assertEqual(rows1[0]['name'], '')
            self.assertEqual(rows1[0]['peer_id'], '')
            self.assertEqual(rows1[0]['avatar'], f'/api/accounts/{acct_id}/avatars/chat/c_p2p_offline')
            self.assertEqual(mock_api.call_count, 1)

            # 冷却期内再次轮询不重复打接口
            rows2 = mgr.chats(acct_id)
            self.assertEqual(len(rows2), 1)
            self.assertEqual(mock_api.call_count, 1)


# =====================================================================
# 14. 发送者部门 / 岗位自动查询与 <sender> XML 注入
# =====================================================================
class SenderProfileTests(IsolatedTestCase):
    def _make_stub_client(self, my_user_id: str = '7000001') -> LarkClient:
        c = LarkClient.__new__(LarkClient)
        c.auth = argparse.Namespace(user_id=my_user_id)
        c.log = MagicMock()
        c._user_profiles = {}
        return c

    def test_client_get_user_profile_v1_v2_and_cache(self):
        client = self._make_stub_client()

        # 1) V1 提供 departmentName，V2 提供 B-JOBTITLE(JSON) -> 合并并缓存
        def fake_api(cmd, data=None, raw=None):
            if cmd == 'users.PullUserProfileRequest':
                return {'departmentName': '运营部'}
            if cmd == 'users.PullUserProfileV2Request':
                return {
                    'profile': {
                        'fields': [
                            {'key': 'B-JOBTITLE', 'strFieldVal': '{"text": "客服专员"}'},
                        ]
                    }
                }
            raise AssertionError(f'unexpected cmd: {cmd}')

        with patch.object(client, 'api', side_effect=fake_api) as mock_api:
            prof1 = client.get_user_profile('7001001')
            self.assertEqual(prof1, {'dept': '运营部', 'title': '客服专员'})
            self.assertEqual(mock_api.call_count, 2)

            # 再次查询命中缓存，不重复打飞书接口
            prof2 = client.get_user_profile('7001001')
            self.assertEqual(prof2, {'dept': '运营部', 'title': '客服专员'})
            self.assertEqual(mock_api.call_count, 2)

        # 2) V1 已含 departmentName 与 jobTitle 时，单次 API 即可完成且重复查询命中缓存(仅 1 次调用)
        with patch.object(client, 'api', return_value={'departmentName': '研发部', 'jobTitle': '后端工程师'}) as mock_api_v1:
            self.assertEqual(client.get_user_profile('7001002'), {'dept': '研发部', 'title': '后端工程师'})
            self.assertEqual(client.get_user_profile('7001002'), {'dept': '研发部', 'title': '后端工程师'})
            self.assertEqual(mock_api_v1.call_count, 1)

        # 3) V2 异常不应丢失 V1 已查到的 departmentName
        def fake_api_v2_fail(cmd, data=None, raw=None):
            if cmd == 'users.PullUserProfileRequest':
                return {'departmentName': '市场部'}
            raise RuntimeError('v2 timeout')

        with patch.object(client, 'api', side_effect=fake_api_v2_fail):
            self.assertEqual(client.get_user_profile('7001003'), {'dept': '市场部', 'title': ''})

        # 4) V1 deptMetas 拼接 + V2 中文标签("职位") i18n_vals.zh_cn 解析
        def fake_api_metas(cmd, data=None, raw=None):
            if cmd == 'users.PullUserProfileRequest':
                return {
                    'departments': {
                        'deptMetas': [
                            {'name': {'defaultVal': '产品中心', 'i18nVals': {'zh_cn': '产品中心'}}},
                            {'name': '设计组'},
                        ]
                    }
                }
            return {
                'profile': {
                    'fields': [
                        {
                            'key': 'CUSTOM_99',
                            'i18nNames': {'defaultVal': '职位', 'i18nVals': {'zh_cn': '职位'}},
                            'strFieldVal': json.dumps({
                                'default_val': 'UX Designer',
                                'i18n_vals': {'zh_cn': '交互设计师'},
                            }, ensure_ascii=False),
                        }
                    ]
                }
            }

        with patch.object(client, 'api', side_effect=fake_api_metas):
            self.assertEqual(client.get_user_profile('7001004'), {'dept': '产品中心/设计组', 'title': '交互设计师'})

    def test_client_get_user_profile_v2_department_json_fallback(self):
        client = self._make_stub_client()
        dept_json = json.dumps({
            'department_paths': [
                {
                    'department_nodes': [
                        {'department_name': {'i18n_vals': {'zh_cn': '华东大区'}}},
                        {'department_name': {'default_val': '客服一组'}},
                    ]
                }
            ]
        }, ensure_ascii=False)

        def fake_api(cmd, data=None, raw=None):
            if cmd == 'users.PullUserProfileRequest':
                return {}
            if cmd == 'users.PullUserProfileV2Request':
                return {
                    'profile': {
                        'fields': [
                            {'key': 'B-DEPARTMENT', 'strFieldVal': dept_json},
                            {'key': 'C-JOBTITLE', 'strFieldVal': '  高级客服专员  '},
                        ]
                    }
                }
            raise AssertionError(f'unexpected cmd: {cmd}')

        with patch.object(client, 'api', side_effect=fake_api):
            self.assertEqual(
                client.get_user_profile('7002001'),
                {'dept': '华东大区/客服一组', 'title': '高级客服专员'},
            )

    def test_client_get_user_profile_failure_backoff_and_skip_system_ids(self):
        client = self._make_stub_client()

        # 1) 跳过系统 ID 与非法 ID，不发任何 API 请求
        with patch.object(client, 'api') as mock_api:
            for bad_id in ('1', '0', '', None, '1234', 'bot_sys'):
                self.assertEqual(client.get_user_profile(bad_id), {'dept': '', 'title': ''})
            mock_api.assert_not_called()

        # 2) 失败退避：异常时返回空并缓存 600s，冷却期内不重打接口，过期后自动重试
        now = 1_750_000_000.0
        with patch('larkx.client.time.time', side_effect=[now, now + 100, now + 601]):
            with patch.object(client, 'api', side_effect=RuntimeError('network down')) as mock_fail:
                self.assertEqual(client.get_user_profile('7003001'), {'dept': '', 'title': ''})
                self.assertEqual(client.get_user_profile('7003001'), {'dept': '', 'title': ''})
                self.assertEqual(mock_fail.call_count, 1)

            with patch.object(client, 'api', return_value={'departmentName': '法务部', 'position': '合规顾问'}) as mock_ok:
                self.assertEqual(client.get_user_profile('7003001'), {'dept': '法务部', 'title': '合规顾问'})
                self.assertEqual(mock_ok.call_count, 1)

    def test_build_xml_message_sender_dept_title_single_and_merged(self):
        self.assertIn('dept/title', INSTRUCTIONS)

        # 1) 单条消息带 dept/title
        xml_single = build_xml_message({
            'chat_id': 'c_ops',
            '_chat_name': '客诉支持群',
            'chat_type_name': 'group',
            'from_id': '7001001',
            '_sender_name': '林小美',
            '_sender_dept': '运营部',
            '_sender_title': '客服专员',
            'msg_id': 'm_p1',
            'create_time': 1_750_000_000,
            'content': '客户反馈导出失败了',
        })
        self.assertIn('<sender id="7001001" name="林小美" dept="运营部" title="客服专员"/>', xml_single)

        # 2) 单条消息 dept/title 为空时省略属性
        xml_empty = build_xml_message({
            'chat_id': 'c_ops',
            '_chat_name': '客诉支持群',
            'chat_type_name': 'group',
            'from_id': '7001002',
            '_sender_name': '陈测试',
            '_sender_dept': '',
            '_sender_title': '',
            'msg_id': 'm_p2',
            'create_time': 1_750_000_010,
            'content': '收到',
        })
        self.assertIn('<sender id="7001002" name="陈测试"/>', xml_empty)
        self.assertNotIn('dept=', xml_empty)
        self.assertNotIn('title=', xml_empty)

        # 3) 合并消息保留首个非空 _sender_dept / _sender_title 并渲染到 <messages>
        merged = _merge_messages([
            {
                'chat_id': 'c_ops',
                '_chat_name': '客诉支持群',
                'chat_type_name': 'group',
                'from_id': '7001001',
                '_sender_name': '林小美',
                '_sender_dept': '运营部',
                '_sender_title': '客服专员',
                'msg_id': 'm_m1',
                'create_time': 1_750_000_020,
                'content': '第一条补充说明',
            },
            {
                'chat_id': 'c_ops',
                '_chat_name': '客诉支持群',
                'chat_type_name': 'group',
                'from_id': '7001001',
                '_sender_name': '林小美',
                '_sender_dept': '',
                '_sender_title': '',
                'msg_id': 'm_m2',
                'create_time': 1_750_000_025,
                'content': '第二条补充说明',
            },
        ])
        self.assertEqual(merged['_sender_dept'], '运营部')
        self.assertEqual(merged['_sender_title'], '客服专员')
        xml_merged = build_xml_message(merged)
        self.assertIn('<messages count="2">', xml_merged)
        self.assertIn('<sender id="7001001" name="林小美" dept="运营部" title="客服专员"/>', xml_merged)

        # 4) 合并消息均无 dept/title 时同样省略属性
        merged_empty = _merge_messages([
            {'chat_id': 'c_ops', 'from_id': '7001002', '_sender_name': '陈测试', 'msg_id': 'm_e1', 'create_time': 10, 'content': 'a'},
            {'chat_id': 'c_ops', 'from_id': '7001002', '_sender_name': '陈测试', 'msg_id': 'm_e2', 'create_time': 11, 'content': 'b'},
        ])
        xml_merged_empty = build_xml_message(merged_empty)
        self.assertIn('<sender id="7001002" name="陈测试"/>', xml_merged_empty)
        self.assertNotIn('dept=', xml_merged_empty)
        self.assertNotIn('title=', xml_merged_empty)

    def test_listener_prepare_attaches_sender_profile_and_skips_self(self):
        cfg = self.base_cfg()
        lst = Listener(account_id='default', agent=False, cfg=cfg)
        lst._auth = argparse.Namespace(user_id='7009999')
        lst.client = MagicMock()
        lst.client.get_user_profile = MagicMock(return_value={'dept': '运营部', 'title': '客服专员'})

        other_msg = {'msg_id': 'm_o1', 'chat_id': 'c_1', 'from_id': '7001001', 'msg_type': 4, 'content_data': {}}
        asyncio.run(lst._prepare_images(other_msg))
        self.assertEqual(other_msg['_sender_dept'], '运营部')
        self.assertEqual(other_msg['_sender_title'], '客服专员')
        lst.client.get_user_profile.assert_called_once_with('7001001')

        # 自己发的消息（如自聊）不查发送者资料
        self_msg = {'msg_id': 'm_s1', 'chat_id': 'c_self', 'from_id': '7009999', 'msg_type': 4, 'content_data': {}}
        asyncio.run(lst._prepare_images(self_msg))
        self.assertNotIn('_sender_dept', self_msg)
        self.assertEqual(lst.client.get_user_profile.call_count, 1)


if __name__ == '__main__':
    unittest.main()
