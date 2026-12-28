"""web 进程里的账号运行时: 每个账号一个 Listener 任务 + 可选的一个扫码登录流程 + 一份内存日志。"""
import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime

from loguru import logger

from .. import accounts, media, memory, profile, reports, ssh, ssh_guard, tasks
from ..agent import get_backend
from ..agent.backend import BACKENDS, list_models
from ..auth import AuthExpired, LarkAuth
from ..client import LarkClient
from ..listener import Listener
from ..region import REGIONS, get_region
from ..storage import Storage
from .login import LoginFlow
from .updater import UpdateManager


_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')


def _plain(text) -> str:
    """搜索结果里的高亮标记去掉,只留文字。"""
    return re.sub(r'<[^>]*>', '', str(text or '')).strip()


def _json_loads(raw: str, default):
    if not raw:
        return default
    try:
        v = json.loads(raw)
        return v if isinstance(v, type(default)) else default
    except Exception:
        return default


def _serialize_failure(r, names: dict) -> dict:
    return {
        'id': r.id,
        'chat_id': r.chat_id or '',
        'chat': r.chat_name or names.get(r.chat_id) or r.chat_id or '',
        'anchor': r.anchor or '',
        'source': r.source or 'agent',
        'content_preview': r.content_preview or '',
        'error': r.error or '',
        'created_at': int(r.created_at or 0),
    }


def _serialize_draft(d, names: dict) -> dict:
    return {
        'id': d.id,
        'chat_id': d.chat_id or '',
        'chat': d.chat_name or names.get(d.chat_id) or d.chat_id or '',
        'anchor': d.anchor or '',
        'quote_id': d.quote_id or '',
        'markdown': bool(d.markdown),
        'content': d.content or '',
        'trigger_sender': d.trigger_sender or '',
        'trigger_preview': d.trigger_preview or '',
        'status': d.status or 'pending',
        'created_at': int(d.created_at or 0),
        'updated_at': int(d.updated_at or 0),
        'sent_msg_id': d.sent_msg_id or '',
    }


def _serialize_briefing(b):
    if not b:
        return None
    return {
        'id': b.id,
        'date_key': b.date_key or '',
        'summary': b.summary or '',
        'important_items': _json_loads(b.important_items_json, []),
        'followups': _json_loads(b.followups_json, []),
        'stats': _json_loads(b.stats_json, {}),
        'created_at': int(b.created_at or 0),
    }


def _serialize_todo(t, names: dict = None) -> dict:
    names = names or {}
    return {
        'id': t.id,
        'title': t.title or '',
        'detail': t.detail or '',
        'source_chat_id': t.source_chat_id or '',
        'source_chat_name': t.source_chat_name or (names.get(t.source_chat_id) if t.source_chat_id else '') or '',
        'source_msg_id': t.source_msg_id or '',
        'source_anchor': t.source_anchor or '',
        'source_sender': t.source_sender or '',
        'role': t.role or 'assigned_to_me',
        'priority': t.priority or 'medium',
        'due_text': t.due_text or '',
        'due_at': int(t.due_at or 0),
        'status': t.status or 'open',
        'created_by': t.created_by or 'user',
        'created_at': int(t.created_at or 0),
        'updated_at': int(t.updated_at or 0),
        'completed_at': int(t.completed_at or 0),
    }


def _serialize_report(r, names: dict = None) -> dict:
    names = names or {}
    return {
        'id': r.id,
        'kind': r.kind or 'daily',
        'period_key': r.period_key or '',
        'title': r.title or '',
        'content': r.content or '',
        'evidence': _json_loads(r.evidence_json, {}),
        'status': r.status or 'draft',
        'target_chat_id': r.target_chat_id or '',
        'target_chat_name': (names.get(r.target_chat_id) or r.target_chat_id) if r.target_chat_id else '',
        'sent_msg_id': r.sent_msg_id or '',
        'created_at': int(r.created_at or 0),
        'updated_at': int(r.updated_at or 0),
        'sent_at': int(r.sent_at or 0),
    }


def _serialize_ssh_approval(row, names: dict = None) -> dict:
    names = names or {}
    item = ssh.serialize_approval(row)
    if item['chat_id'] and not item['chat_name']:
        item['chat_name'] = names.get(item['chat_id']) or ''
    return item


def _serialize_ssh_audit(row, names: dict = None) -> dict:
    names = names or {}
    item = ssh.serialize_audit(row)
    if item['chat_id'] and not item['chat_name']:
        item['chat_name'] = names.get(item['chat_id']) or ''
    return item


class Conflict(Exception):
    pass


class NotFound(Exception):
    pass


class LogBuffer:
    """按账号分桶的环形日志。loguru sink 在任意线程调用,deque.append 是线程安全的。"""
    MAX = 400

    def __init__(self):
        self.buckets = {}
        self.seq = 0

    def sink(self, message):
        rec = message.record
        key = rec['extra'].get('account') or '_system'
        self.seq += 1
        self.buckets.setdefault(key, deque(maxlen=self.MAX)).append({
            'seq': self.seq,
            'time': rec['time'].strftime('%H:%M:%S'),
            'level': rec['level'].name,
            'text': rec['message'],
        })

    def get(self, account_id: str, since: int = 0) -> list:
        return [e for e in list(self.buckets.get(account_id, ())) if e['seq'] > since]

    def drop(self, account_id: str):
        self.buckets.pop(account_id, None)


class Manager:
    CLIENT_RETRY = 60       # 登录失效时,多久才再试着建一次客户端(头像请求是成批来的)
    AVATAR_RETRY = 600      # 取不到的头像多久才再试一次
    PROFILE_RETRY = 600
    P2P_PEER_RETRY = 300    # 私聊对象查不到时的重试冷却时间

    def __init__(self):
        self.listeners = {}
        self.logins = {}
        self.storages = {}
        self.clients = {}
        self.logs = LogBuffer()
        self.updater = UpdateManager()
        self._client_lock = threading.Lock()
        self._ssh_approval_lock = threading.Lock()
        self._ssh_approving = set()
        self._client_fail = {}
        self._avatar_miss = {}
        self._p2p_peers = {}
        self._p2p_fail = {}
        self._profile_tried = {}
        self._runtime_cache = {}
        self._models_cache = {}
        self._update_cache = {}
        self._names = {}
        self._loop = None
        self._sink_id = logger.add(self.logs.sink, level='INFO', format='{message}')

    def set_exit_callback(self, fn):
        self.updater.set_exit_callback(fn)

    # ---------- 账号 ----------
    def require(self, account_id: str) -> str:
        try:
            account_id = accounts.normalize(account_id)
        except ValueError as e:
            raise NotFound(str(e))
        if not accounts.exists(account_id):
            raise NotFound(f'账号不存在: {account_id}')
        return account_id

    def storage(self, account_id: str) -> Storage:
        if account_id not in self.storages:
            self.storages[account_id] = Storage(account_id=account_id)
        return self.storages[account_id]

    def describe(self, account_id: str) -> dict:
        meta = accounts.read_meta(account_id)
        auth = LarkAuth(account_id)
        listener = self.listeners.get(account_id)
        login = self.logins.get(account_id)
        if listener is not None:
            state, error = listener.state, listener.error
        elif not auth.cookies:
            state, error = 'no_login', ''
        else:
            state, error = 'stopped', ''
        settings = accounts.get_settings(account_id)
        prof = meta.get('profile') or {}
        if auth.cookies:
            self._refresh_profile_soon(account_id, prof)
        return {
            'id': account_id,
            'name': accounts.display_name(account_id),
            'remark': meta.get('name') or '',
            'company': prof.get('company', ''),
            'avatar': f'/api/accounts/{account_id}/avatars/user/{auth.user_id}' if auth.user_id else '',
            'region': auth.region.name,
            'region_label': auth.region.label,
            'autostart': bool(meta.get('autostart')),
            'has_credentials': bool(auth.cookies),
            'user_id': auth.user_id,
            'saved_at': auth.saved_at,
            'state': state,
            'error': error,
            'backend': settings['agent_backend'],
            'memory': bool(settings['memory_enabled']),
            'queue': listener.stats() if listener else {'busy': 0, 'queued': 0, 'coalescing': 0, 'stuck': 0},
            'login': login.snapshot() if login and not login.done else None,
        }

    def list(self) -> list:
        return [self.describe(i) for i in accounts.list_ids() if not accounts.read_meta(i).get('pending')]

    def create(self, name: str, region: str, pending: bool = False) -> dict:
        get_region(region)
        account_id = accounts.create(name, region)
        if pending:
            accounts.update_meta(account_id, pending=True)
        return self.describe(account_id)

    def add_by_qr(self, region: str) -> dict:
        """添加账号 = 直接开始扫码。账号先以「待定」存在,登录成功才转正;取消就连同目录删掉。"""
        acc = self.create('', region, pending=True)
        return {'account_id': acc['id'], **self.start_login(acc['id'], region)}

    def cancel_add(self, account_id: str):
        account_id = self.require(account_id)
        self.cancel_login(account_id)
        if accounts.read_meta(account_id).get('pending'):
            self._drop_files(account_id)

    def purge_pending(self):
        for account_id in accounts.list_ids():
            if accounts.read_meta(account_id).get('pending'):
                accounts.delete(account_id)

    def _on_login_success(self, flow: LoginFlow):
        """扫码成功(在登录线程里)。同一个人再次扫码不新增账号,否则两条连接会把同一条消息回复两次。"""
        account_id = flow.account_id
        auth = LarkAuth(account_id)
        same = next((a for a in accounts.list_ids() if a != account_id and LarkAuth(a).user_id == auth.user_id
                     and auth.user_id and not accounts.read_meta(a).get('pending')), None)
        if same and accounts.read_meta(account_id).get('pending'):
            shutil.copyfile(auth.path, LarkAuth(same).path)
            self._drop_files(account_id)
            flow.account_id = account_id = same
        else:
            accounts.update_meta(account_id, pending=False)
        self._after_login(account_id)
        self.refresh_profile(account_id, force=True)

    def _after_login(self, account_id: str):
        """新凭证生效: 清掉基于旧凭证的一切。否则账号会一直停在「需要重新登录」,头像也要等重试时间过了才取。
        账号是因为登录失效才停下的,就自动重新启动。"""
        listener = self.listeners.get(account_id)
        resume = bool(listener and listener.state == 'login_required')
        if listener and not listener.active:
            self.listeners.pop(account_id, None)
        client = self.clients.pop(account_id, None)
        if client:
            client.close()
        self._client_fail.pop(account_id, None)
        self._profile_tried.pop(account_id, None)
        for key in [k for k in self._avatar_miss if k[0] == account_id]:
            self._avatar_miss.pop(key, None)
        for key in [k for k in self._p2p_fail if k[0] == account_id]:
            self._p2p_fail.pop(key, None)
        if resume and self._loop:
            asyncio.run_coroutine_threadsafe(self._resume(account_id), self._loop)

    async def _resume(self, account_id: str):
        # 扫码登录时,登录流程要等账号资料取完才算结束,结束前不能启动
        for _ in range(300):
            flow = self.logins.get(account_id)
            if not flow or flow.done:
                break
            await asyncio.sleep(0.1)
        log = logger.bind(account=account_id)
        try:
            await self.start(account_id)
            log.info('重新登录成功，已自动恢复运行')
        except Exception as e:
            log.warning(f'重新登录后没能自动启动: {e}')

    def _drop_files(self, account_id: str):
        st = self.storages.pop(account_id, None)
        if st:
            st.close()
        self.clients.pop(account_id, None)
        for key in [k for k in self._p2p_peers if k[0] == account_id]:
            self._p2p_peers.pop(key, None)
        for key in [k for k in self._p2p_fail if k[0] == account_id]:
            self._p2p_fail.pop(key, None)
        accounts.delete(account_id)
        self.logs.drop(account_id)

    async def delete(self, account_id: str):
        account_id = self.require(account_id)
        await self.stop(account_id)
        self.cancel_login(account_id)
        self._drop_files(account_id)

    # ---------- 设置 ----------
    def get_settings(self, account_id: str) -> dict:
        account_id = self.require(account_id)
        cfg = accounts.get_settings(account_id)
        meta = accounts.read_meta(account_id)
        return {
            'remark': meta.get('name') or '',
            'autostart': bool(meta.get('autostart')),
            'agent_backend': cfg['agent_backend'],
            'agent_model': cfg['agent_model'],
            'workdir': cfg['workdir'],
            'allowed_dirs': list(cfg.get('allowed_dirs') or []),
            'agent_timeout': cfg['agent_timeout'],
            'system_prompt': cfg['system_prompt'],
            'context_scope': cfg['context_scope'],
            'mark_read': bool(cfg['mark_read']),
            'reply_in_topic': bool(cfg['reply_in_topic']),
            'reply_mode': cfg['reply_mode'],
            'reply_signature': cfg['reply_signature'],
            'ack_reaction': bool(cfg['ack_reaction']),
            'deny_reply': cfg['deny_reply'],
            'memory_enabled': bool(cfg['memory_enabled']),
            'memory_review_at': cfg['memory_review_at'],
            'coalesce_seconds': int(cfg.get('coalesce_seconds') or 0),
            'coalesce_max_seconds': int(cfg.get('coalesce_max_seconds') or 0),
            'takeover_mode': cfg.get('takeover_mode') or 'human_first',
            'takeover_pause_minutes': int(cfg.get('takeover_pause_minutes') or 0),
            'pre_reply_human_check': bool(cfg.get('pre_reply_human_check', True)),
            'anti_loop_enabled': bool(cfg.get('anti_loop_enabled', True)),
            'anti_loop_max_turns': int(cfg.get('anti_loop_max_turns') or 3),
            'anti_loop_window_seconds': int(cfg.get('anti_loop_window_seconds') or 300),
            'anti_loop_cooldown_seconds': int(cfg.get('anti_loop_cooldown_seconds') or 600),
            'anti_loop_chat_max_replies': int(cfg.get('anti_loop_chat_max_replies') or 12),
            'anti_loop_ai_markers': list(cfg.get('anti_loop_ai_markers') or []),
            'stuck_threshold_seconds': int(cfg.get('stuck_threshold_seconds') or 180),
            'daily_report_at': cfg.get('daily_report_at') or '',
            'weekly_report_day': int(cfg.get('weekly_report_day') if cfg.get('weekly_report_day') is not None else 4),
            'weekly_report_at': cfg.get('weekly_report_at') or '',
            'report_send_self': bool(cfg.get('report_send_self', True)),
            'report_git_repos': list(cfg.get('report_git_repos') or []),
            'file_auto_download': bool(cfg.get('file_auto_download', True)),
            'file_max_mb': int(cfg.get('file_max_mb') or 100),
            'media_retention_days': int(cfg.get('media_retention_days') if cfg.get('media_retention_days') is not None else 7),
            'triggers': cfg['triggers'],
        }

    def save_settings(self, account_id: str, data: dict) -> dict:
        account_id = self.require(account_id)
        workdir = (data.get('workdir') or '').strip()
        if workdir and not os.path.isdir(workdir):
            raise ValueError(f'工作目录不存在: {workdir}')
        seen_dirs, allowed_dirs = set(), []
        for raw in (data.get('allowed_dirs') or []):
            d = str(raw).strip()
            if not d or d in seen_dirs:
                continue
            if not os.path.isdir(d):
                raise ValueError(f'允许访问目录不存在: {d}')
            seen_dirs.add(d)
            allowed_dirs.append(d)
        seen_repos, report_git_repos = set(), []
        for raw in (data.get('report_git_repos') or []):
            d = str(raw).strip()
            if not d or d in seen_repos:
                continue
            if not os.path.isdir(d):
                raise ValueError(f'日报 Git 仓库目录不存在: {d}')
            seen_repos.add(d)
            report_git_repos.append(d)
        seen_markers, anti_loop_ai_markers = set(), []
        for raw in (data.get('anti_loop_ai_markers') or []):
            m = str(raw).strip()
            if m and m not in seen_markers:
                seen_markers.add(m)
                anti_loop_ai_markers.append(m)
        media_fields = {}
        if 'file_auto_download' in data:
            media_fields['file_auto_download'] = bool(data['file_auto_download'])
        if 'file_max_mb' in data and data['file_max_mb'] is not None:
            media_fields['file_max_mb'] = max(1, min(500, int(data['file_max_mb'])))
        if 'media_retention_days' in data and data['media_retention_days'] is not None:
            media_fields['media_retention_days'] = max(0, min(365, int(data['media_retention_days'])))
        data = {
            **data,
            **media_fields,
            'workdir': workdir,
            'allowed_dirs': allowed_dirs,
            'report_git_repos': report_git_repos,
            'anti_loop_ai_markers': anti_loop_ai_markers,
        }
        accounts.update_meta(account_id, name=(data.get('remark') or '').strip(), autostart=bool(data.get('autostart')))
        accounts.save_settings(account_id, data)
        return {'applied': self._apply_running(account_id)}

    def media_usage(self, account_id: str) -> dict:
        """统计账号媒体与附件缓存目录占用的文件数与字节数。在线程里调。"""
        account_id = self.require(account_id)
        usage = media.media_disk_usage(account_id)
        return {
            'files': int(usage.get('files') or 0),
            'bytes': int(usage.get('bytes') or 0),
        }

    def media_cleanup(self, account_id: str, clear_all: bool = False) -> dict:
        """清理账号的媒体与附件缓存。在线程里调。"""
        account_id = self.require(account_id)
        cfg = accounts.get_settings(account_id)
        raw_days = cfg.get('media_retention_days')
        retention_days = int(raw_days) if raw_days is not None else 7
        res = media.cleanup_media(account_id, retention_days=retention_days, clear_all=bool(clear_all))
        remaining = media.media_disk_usage(account_id)
        return {
            'removed_files': int(res.get('removed_files') or 0),
            'removed_dirs': int(res.get('removed_dirs') or 0),
            'freed_bytes': int(res.get('freed_bytes') or 0),
            'remaining_files': int(remaining.get('files') or 0),
            'remaining_bytes': int(remaining.get('bytes') or 0),
        }

    def _apply_running(self, account_id: str) -> bool:
        """保存即生效:把新配置热更新进运行中的监听,不用重启(重启会丢掉排队中的消息)。"""
        listener = self.listeners.get(account_id)
        if listener and listener.active:
            listener.apply_settings(accounts.get_settings(account_id))
            return True
        return False

    def set_chat_agent(self, account_id: str, chat_id: str, enabled: bool) -> dict:
        """按会话开关 agent。复用触发规则的名单,这样设置页和这里看到的永远是同一份。"""
        account_id = self.require(account_id)
        chat_id = str(chat_id)
        meta = accounts.read_meta(account_id)
        settings = dict(meta.get('settings') or {})
        triggers = {**accounts.get_settings(account_id)['triggers'], **(settings.get('triggers') or {})}
        exclude = [c for c in triggers.get('exclude_chats') or [] if str(c) != chat_id]
        include = list(triggers.get('include_chats') or [])
        if enabled:
            if include and chat_id not in [str(c) for c in include]:
                include.append(chat_id)         # 开了白名单时,打开开关要加进白名单才真的生效
        else:
            exclude.append(chat_id)
        settings['triggers'] = {**triggers, 'exclude_chats': exclude, 'include_chats': include}
        accounts.update_meta(account_id, settings=settings)
        self._apply_running(account_id)
        return {'agent_enabled': enabled}

    def _session_key(self, cfg: dict, chat_id: str, anchor: str) -> str:
        scope = cfg['context_scope']
        if scope == 'global':
            return 'global'
        return str(chat_id) if scope == 'chat' else f'{chat_id}:{anchor or ""}'

    def reset_session(self, account_id: str, chat_id: str, anchor: str = '') -> dict:
        """和在飞书里发 /clear 一样: 清排队 + 换新 agent 会话。"""
        account_id = self.require(account_id)
        listener = self.listeners.get(account_id)
        cfg = listener.cfg if listener else accounts.get_settings(account_id)
        key = self._session_key(cfg, chat_id, anchor)
        if listener and listener.dispatcher:
            return {'cleared': listener.dispatcher.clear_session(key)}
        get_backend(storage=self.storage(account_id), cfg=cfg, account_id=account_id).reset_session(key)
        return {'cleared': 0}

    # ---------- 运行 ----------
    async def start(self, account_id: str) -> dict:
        self._loop = asyncio.get_running_loop()
        account_id = self.require(account_id)
        existing = self.listeners.get(account_id)
        if existing and existing.active:
            raise Conflict('账号已在运行')
        login = self.logins.get(account_id)
        if login and not login.done:
            raise Conflict('正在扫码登录，请先完成或取消')
        if not LarkAuth(account_id).cookies:
            raise Conflict('还没有登录凭证，请先登录')
        listener = Listener(account_id, agent=True)
        self.listeners[account_id] = listener
        listener.task = asyncio.create_task(self._supervise(listener))
        return self.describe(account_id)

    async def _supervise(self, listener: Listener):
        try:
            await listener.run()
        except asyncio.CancelledError:
            pass
        except Exception:
            # Listener.run 已记录状态和日志,这里只防止「Task exception never retrieved」
            pass

    async def stop(self, account_id: str) -> dict:
        account_id = self.require(account_id)
        listener = self.listeners.get(account_id)
        if listener and listener.task and not listener.task.done():
            listener.task.cancel()
            await asyncio.gather(listener.task, return_exceptions=True)
        self.listeners.pop(account_id, None)
        return self.describe(account_id)

    async def restart(self, account_id: str) -> dict:
        await self.stop(account_id)
        return await self.start(account_id)

    async def autostart_all(self):
        self.purge_pending()
        for account_id in accounts.list_ids():
            if accounts.read_meta(account_id).get('autostart') and LarkAuth(account_id).cookies:
                try:
                    await self.start(account_id)
                except Exception as e:
                    logger.bind(account=account_id).error(f'自启失败: {e}')

    async def shutdown(self):
        for account_id in list(self.listeners):
            await self.stop(account_id)
        for account_id in list(self.logins):
            self.cancel_login(account_id)
        for st in self.storages.values():
            st.close()
        for client in self.clients.values():
            client.close()
        logger.remove(self._sink_id)

    # ---------- 登录 ----------
    def _ensure_not_running(self, account_id: str):
        listener = self.listeners.get(account_id)
        if listener and listener.active:
            raise Conflict('账号正在运行，请先停止再重新登录')

    def start_login(self, account_id: str, region: str = None) -> dict:
        account_id = self.require(account_id)
        self._ensure_not_running(account_id)
        self.cancel_login(account_id)
        region = region or LarkAuth(account_id).region.name
        flow = LoginFlow(account_id, region, on_success=self._on_login_success)
        self.logins[account_id] = flow
        return flow.snapshot()

    def login_status(self, account_id: str) -> dict:
        flow = self.logins.get(accounts.normalize(account_id))
        if flow:
            return flow.snapshot()
        self.require(account_id)
        return {'state': 'idle', 'message': '', 'qr': '', 'attempt': 0, 'account_id': account_id}

    def cancel_login(self, account_id: str):
        flow = self.logins.pop(account_id, None)
        if flow:
            flow.cancel()

    def cookie_login(self, account_id: str, cookie: str, region: str = None) -> str:
        account_id = self.require(account_id)
        self._ensure_not_running(account_id)
        self.cancel_login(account_id)
        auth = LarkAuth(account_id)
        msg = auth.import_cookie_string(cookie, get_region(region) if region else auth.region)
        accounts.update_meta(account_id, pending=False)
        self._after_login(account_id)
        threading.Thread(target=self.refresh_profile, args=(account_id, True), daemon=True).start()
        return msg

    # ---------- 飞书客户端 ----------
    def api_client(self, account_id: str) -> LarkClient:
        """网页操作用的客户端: 账号在运行就用它的,否则建一个并缓存。有网络请求,在线程里调。"""
        listener = self.listeners.get(account_id)
        if listener and listener.client:
            return listener.client
        with self._client_lock:
            cached = self.clients.get(account_id)
            if cached:
                return cached
            if time.time() < self._client_fail.get(account_id, 0):
                raise AuthExpired('登录已失效，请重新登录')
            try:
                client = LarkClient(LarkAuth(account_id))
            except Exception:
                self._client_fail[account_id] = time.time() + self.CLIENT_RETRY
                raise
            self._client_fail.pop(account_id, None)
            self.clients[account_id] = client
            return client

    def refresh_profile(self, account_id: str, force: bool = False) -> dict:
        """取飞书里的姓名/头像/公司。资料没过期且不强制时直接用缓存。"""
        account_id = self.require(account_id)
        cur = profile.load(account_id)
        if not force and not profile.stale(cur):
            return cur
        try:
            return profile.refresh(account_id, self.api_client(account_id))
        except Exception as e:
            logger.bind(account=account_id).debug(f'刷新账号资料失败(忽略): {e}')
            return cur

    def _refresh_profile_soon(self, account_id: str, prof: dict):
        """老账号(升级前登录的)也要有名字和头像: 资料过期就后台补一次,失败了隔一阵才重试。"""
        if not profile.stale(prof) or time.time() - self._profile_tried.get(account_id, 0) < self.PROFILE_RETRY:
            return
        self._profile_tried[account_id] = time.time()
        threading.Thread(target=self.refresh_profile, args=(account_id,), daemon=True).start()

    def avatar(self, account_id: str, kind: str, ident: str) -> tuple:
        """返回 (字节, content-type);拿不到返回 (b'', ''),前端退回首字母。kind: user | chat。在线程里调。"""
        account_id = self.require(account_id)
        name = kind + '_' + hashlib.sha1(str(ident).encode()).hexdigest()[:20]
        path, ctype = profile.cached_file(account_id, name)
        if path and time.time() - path.stat().st_mtime < profile.AVATAR_TTL:
            return path.read_bytes(), ctype
        if time.time() < self._avatar_miss.get((account_id, name), 0):
            return (path.read_bytes(), ctype) if path else (b'', '')
        try:
            client = self.api_client(account_id)
            info = profile.chatter_info(client, ident) if kind == 'user' else profile.chat_avatar_info(client, ident)
            data, new_ctype = profile.download_avatar(client.auth, info)
        except Exception as e:
            logger.bind(account=account_id).debug(f'取头像失败(退回首字母): {e}')
            data, new_ctype = b'', ''
        if data:
            profile.write_cache(account_id, name, data, new_ctype)
            return data, new_ctype
        self._avatar_miss[(account_id, name)] = time.time() + self.AVATAR_RETRY
        return (path.read_bytes(), ctype) if path else (b'', '')

    # ---------- 网页上的操作 ----------
    def send_message(self, account_id: str, chat_id: str, text: str, root_id: str = None) -> dict:
        """从网页发一条消息。在线程里调。先落库再让回显补全,和 lark send 同一套。"""
        account_id = self.require(account_id)
        st = self.storage(account_id)
        try:
            client = self.api_client(account_id)
            msg_id = client.send_msg(text, chat_id, root_id=root_id)
            if not msg_id:
                raise ValueError('发送失败，未能确认消息已发出')
        except Exception as e:
            st.send_failure_add(chat_id, str(e), content_preview=(text or '')[:200], anchor=root_id or '', source='web')
            raise
        st.save_sent(msg_id, chat_id, text, client.auth.user_id, root_id=root_id)
        listener = self.listeners.get(account_id)
        if listener and listener.active:
            listener.notify_human_send(chat_id, anchor=root_id or '')
        return {'msg_id': msg_id}

    def pull_history(self, account_id: str, chat_id: str, count: int = 50) -> dict:
        """把本地最早一条之前的 count 条历史拉进消息库。在线程里调。"""
        account_id = self.require(account_id)
        client = self.api_client(account_id)
        st = self.storage(account_id)
        oldest = st.oldest_position(chat_id)
        if not oldest:
            info = client.get_chat_info(chat_id) or {}
            oldest = int(info.get('lastMessagePosition') or 0) + 1
        if oldest <= 1:
            return {'pulled': 0, 'at_start': True}
        start = max(1, oldest - count)
        msgs = client.pull_history(chat_id, list(range(start, oldest)))
        names, chat_name, saved = {}, st.get_chat_name(chat_id) or '', 0
        for m in msgs:
            uid = str(m.get('from_id') or '')
            if uid and uid not in names:
                names[uid] = client.get_user_name(uid, chat_id) or ''
            is_own = uid == str(client.auth.user_id)
            if st.save_message(m, sender_name=names.get(uid, ''), chat_name=chat_name, direction='out' if is_own else 'in'):
                saved += 1
        return {'pulled': saved, 'at_start': start <= 1}

    def people(self, account_id: str, query: str = '', ids=()) -> list:
        """按名字搜人(往名单里加人用),或者按 id 取名字(显示名单里已有的人)。在线程里调。"""
        account_id = self.require(account_id)
        if query:
            client = self.api_client(account_id)
            out = []
            for r in client.search(query) or []:
                uid = str(r.get('id') or '')
                if r.get('type') == 'user' and _ID.fullmatch(uid):
                    out.append({'id': uid, 'name': _plain(r.get('title')), 'desc': _plain(r.get('summary'))})
            return [{**p, 'avatar': f'/api/accounts/{account_id}/avatars/user/{p["id"]}'} for p in out[:20]]
        ids = [str(i) for i in ids if _ID.fullmatch(str(i))][:200]
        names = self.storage(account_id).sender_names(ids)
        missing = [i for i in ids if not names.get(i) and not self._names.get((account_id, i))]
        if missing:
            try:
                client = self.api_client(account_id)
                for uid in missing[:30]:
                    self._names[(account_id, uid)] = client.get_user_name(uid, '0') or ''
            except Exception as e:
                logger.bind(account=account_id).debug(f'查名字失败(只显示 id): {e}')
        return [{'id': i, 'name': names.get(i) or self._names.get((account_id, i)) or '', 'desc': '',
                 'avatar': f'/api/accounts/{account_id}/avatars/user/{i}'} for i in ids]

    # ---------- 长期记忆、项目、简报、定时任务 ----------
    def memory(self, account_id: str, scope: str = 'personal', target: str = '') -> dict:
        account_id = self.require(account_id)
        scope = (scope or 'personal').strip().lower()
        target = str(target or '').strip()
        if scope not in memory.SCOPE_LIMITS:
            raise ValueError(f'未知记忆分类: {scope}')
        try:
            items = memory.entries(account_id, scope=scope, target=target) if (scope == 'personal' or target) else []
        except memory.MemoryEditError as e:
            raise ValueError(str(e))
        st = self.storage(account_id)
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        chat_memories = [
            {**cm, 'chat_name': names.get(cm['chat_id']) or cm['chat_id']}
            for cm in memory.list_chat_memories(account_id)
        ]
        return {
            'scope': scope,
            'target': '' if scope == 'personal' else target,
            'entries': items,
            'used': memory.used(items),
            'limit': memory.limit_of(scope),
            'last_review': accounts.read_meta(account_id).get('memory_review_last') or '',
            'projects': memory.list_projects(account_id),
            'chat_memories': chat_memories,
        }

    def memory_change(self, account_id: str, action: str, n: int = 0, text: str = '',
                      scope: str = 'personal', target: str = '') -> dict:
        account_id = self.require(account_id)
        try:
            if action == 'add':
                memory.add(account_id, text, scope=scope, target=target)
            elif action == 'edit':
                memory.edit(account_id, n, text, scope=scope, target=target)
            else:
                memory.remove(account_id, n, scope=scope, target=target)
        except memory.MemoryEditError as e:
            raise ValueError(str(e))
        return self.memory(account_id, scope=scope, target=target)

    def memory_projects(self, account_id: str) -> list:
        account_id = self.require(account_id)
        return memory.list_projects(account_id)

    def create_memory_project(self, account_id: str, name: str, description: str = '', chats: list = None) -> dict:
        account_id = self.require(account_id)
        try:
            return memory.create_project(account_id, name=name, description=description, chats=chats)
        except memory.MemoryEditError as e:
            raise ValueError(str(e))

    def update_memory_project(self, account_id: str, project_id: str, name: str = None,
                              description: str = None, chats: list = None) -> dict:
        account_id = self.require(account_id)
        try:
            return memory.update_project(account_id, project_id, name=name, description=description, chats=chats)
        except memory.MemoryEditError as e:
            raise ValueError(str(e))

    def delete_memory_project(self, account_id: str, project_id: str) -> dict:
        account_id = self.require(account_id)
        try:
            ok = memory.delete_project(account_id, project_id)
        except memory.MemoryEditError as e:
            raise ValueError(str(e))
        if not ok:
            raise NotFound(f'项目不存在: {project_id}')
        return {'ok': True}

    def set_chat_projects(self, account_id: str, chat_id: str, project_ids: list) -> dict:
        account_id = self.require(account_id)
        try:
            bound = memory.set_chat_projects(account_id, chat_id, project_ids)
        except memory.MemoryEditError as e:
            raise ValueError(str(e))
        return {'chat_id': str(chat_id), 'project_ids': [p['id'] for p in bound], 'projects': bound}

    def briefings(self, account_id: str, limit: int = 14) -> list:
        account_id = self.require(account_id)
        limit = max(1, min(int(limit or 14), 100))
        return [_serialize_briefing(b) for b in self.storage(account_id).briefing_list(limit=limit)]

    def memory_review(self, account_id: str) -> dict:
        """「立即回顾」。在线程里调(要等后台确认开始了没有)。"""
        account_id = self.require(account_id)
        cfg = accounts.get_settings(account_id)
        if not cfg['memory_enabled']:
            raise Conflict('长期记忆没有开启')
        if cfg['agent_backend'] == 'none':
            raise Conflict('没有接入 Agent，无法回顾')
        listener = self.listeners.get(account_id)
        result = listener.review_now() if listener else ''
        if not result:
            raise Conflict('账号运行中才能回顾，请先启动')
        if result == 'empty':
            raise Conflict('最近 24 小时没有聊天，不需要回顾')
        if result == 'busy':
            raise Conflict('上一次回顾还没结束')
        return {'ok': True}

    def tasks(self, account_id: str) -> list:
        account_id = self.require(account_id)
        st = self.storage(account_id)
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        return [{
            'id': t.id, 'kind': t.kind, 'when': tasks.describe(t), 'next_run': t.run_at, 'chat_id': t.chat_id,
            'chat': names.get(t.chat_id) or t.chat_id, 'anchor': t.anchor, 'content': t.content, 'created_by': t.created_by,
            'last_run_at': int(t.last_run_at or 0),
            'last_status': t.last_status or '',
            'last_error': t.last_error or '',
            'last_duration_ms': int(t.last_duration_ms or 0),
            'run_count': int(t.run_count or 0),
        } for t in st.task_list()]

    def task_runs(self, account_id: str, task_id: int = None, limit: int = 50) -> list:
        account_id = self.require(account_id)
        limit = max(1, min(int(limit or 50), 200))
        st = self.storage(account_id)
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        return [{
            'id': r.id,
            'task_id': int(r.task_id or 0),
            'chat_id': r.chat_id or '',
            'chat': r.chat_name or names.get(r.chat_id) or r.chat_id or '',
            'anchor': r.anchor or '',
            'kind': r.kind or 'once',
            'content': r.content or '',
            'status': r.status or '',
            'started_at': int(r.started_at or 0),
            'finished_at': int(r.finished_at or 0),
            'duration_ms': int(r.duration_ms or 0),
            'error': r.error or '',
            'output_preview': r.output_preview or '',
        } for r in st.task_runs_list(task_id=task_id, limit=limit)]

    def remove_task(self, account_id: str, task_id: int) -> dict:
        account_id = self.require(account_id)
        if not self.storage(account_id).task_remove(task_id):
            raise NotFound(f'没有这个定时任务: {task_id}')
        return {'ok': True}

    # ---------- 运行监控、接管、草稿、防循环、漏回与失败 ----------
    def interrupt_session(self, account_id: str, session_key: str) -> dict:
        account_id = self.require(account_id)
        listener = self.listeners.get(account_id)
        if not listener:
            return {'stopped': False, 'dropped_coalesced': 0}
        return listener.interrupt_session(session_key)

    def remove_send_failure(self, account_id: str, failure_id: int) -> dict:
        account_id = self.require(account_id)
        if not self.storage(account_id).send_failure_remove(failure_id):
            raise NotFound(f'没有这条发送失败记录: {failure_id}')
        return {'ok': True}

    def dismiss_missed(self, account_id: str, msg_id: str, chat_id: str = '') -> dict:
        account_id = self.require(account_id)
        self.storage(account_id).missed_dismiss(msg_id, chat_id)
        return {'ok': True}

    def reset_antiloop(self, account_id: str, chat_id: str) -> dict:
        account_id = self.require(account_id)
        listener = self.listeners.get(account_id)
        if listener:
            listener.reset_loop_guard(chat_id)
        return {'ok': True}

    def get_takeover(self, account_id: str, chat_id: str) -> dict:
        account_id = self.require(account_id)
        st = self.storage(account_id)
        info = st.takeover_get(chat_id)
        info['chat'] = st.get_chat_name(chat_id) or str(chat_id)
        return info

    def set_takeover(self, account_id: str, chat_id: str, pause_minutes: int, reason: str = '') -> dict:
        account_id = self.require(account_id)
        st = self.storage(account_id)
        clean_reason = (reason or '').strip() or ('手动暂停' if pause_minutes > 0 else '')
        st.takeover_set_pause(chat_id, pause_minutes, reason=clean_reason)
        info = st.takeover_get(chat_id)
        info['chat'] = st.get_chat_name(chat_id) or str(chat_id)
        return info

    def drafts(self, account_id: str, status: str = 'pending', chat_id: str = None) -> list:
        account_id = self.require(account_id)
        st = self.storage(account_id)
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        st_filter = None if status in ('', 'all', None) else status
        return [_serialize_draft(d, names) for d in st.draft_list(status=st_filter, chat_id=chat_id or None)]

    def update_draft(self, account_id: str, draft_id: int, content: str) -> dict:
        account_id = self.require(account_id)
        if not (content or '').strip():
            raise ValueError('草稿内容不能为空')
        st = self.storage(account_id)
        row = st.draft_update(draft_id, content)
        if not row:
            raise NotFound(f'没有这条回复草稿: {draft_id}')
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        return _serialize_draft(row, names)

    def send_draft(self, account_id: str, draft_id: int, content: str = None) -> dict:
        """确认发送草稿。在线程里调。"""
        account_id = self.require(account_id)
        st = self.storage(account_id)
        draft = st.draft_get(draft_id)
        if not draft:
            raise NotFound(f'没有这条回复草稿: {draft_id}')
        if draft.status != 'pending':
            raise Conflict('该草稿已发送或已丢弃')
        text = content if content is not None else (draft.content or '')
        if not text.strip():
            raise ValueError('回复内容不能为空')
        if content is not None and content != draft.content:
            st.draft_update(draft_id, text)
        mentions = _json_loads(draft.mentions_json, [])
        root_id = draft.anchor or None
        quote_id = draft.quote_id or None
        from ..proto.compose import plain_markdown
        try:
            client = self.api_client(account_id)
            if draft.markdown:
                msg_id = client.send(
                    draft.chat_id,
                    markdown=text,
                    mentions=mentions or None,
                    root_id=root_id,
                    quote_id=quote_id,
                )
                saved_text, msg_type, msg_type_name = plain_markdown(text), 2, 'POST'
            else:
                msg_id = client.send(
                    draft.chat_id,
                    text=text,
                    mentions=mentions or None,
                    root_id=root_id,
                    quote_id=quote_id,
                )
                saved_text, msg_type, msg_type_name = text, 4, 'TEXT'
            if not msg_id:
                raise ValueError('发送失败，未能确认消息已发出')
        except Exception as e:
            st.send_failure_add(draft.chat_id, str(e), content_preview=text[:200], anchor=draft.anchor or '', source='draft')
            raise
        st.save_sent(msg_id, draft.chat_id, saved_text, client.auth.user_id, root_id=root_id, msg_type=msg_type, msg_type_name=msg_type_name)
        st.mark_agent_sent(msg_id, draft.chat_id)
        st.draft_mark_sent(draft_id, msg_id)
        updated = st.draft_get(draft_id)
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        return {'ok': True, 'msg_id': msg_id, 'draft': _serialize_draft(updated, names)}

    def discard_draft(self, account_id: str, draft_id: int) -> dict:
        account_id = self.require(account_id)
        if not self.storage(account_id).draft_discard(draft_id):
            raise NotFound(f'没有这条回复草稿: {draft_id}')
        return {'ok': True}

    # ---------- 智能待办中心 ----------
    def todos(self, account_id: str, status: str = 'all', role: str = 'all') -> dict:
        account_id = self.require(account_id)
        st = self.storage(account_id)
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        rows = st.todo_list(status=status, role=role)
        return {
            'items': [_serialize_todo(t, names) for t in rows],
            'counts': st.todo_counts(),
        }

    def create_todo(self, account_id: str, data: dict) -> dict:
        account_id = self.require(account_id)
        title = (data.get('title') or '').strip()
        if not title:
            raise ValueError('待办标题不能为空')
        st = self.storage(account_id)
        row = st.todo_add(
            title=title,
            detail=data.get('detail') or '',
            source_chat_id=data.get('source_chat_id') or '',
            source_chat_name=data.get('source_chat_name') or '',
            source_sender=data.get('source_sender') or '',
            role=data.get('role') or 'assigned_to_me',
            priority=data.get('priority') or 'medium',
            due_text=data.get('due_text') or '',
            due_at=int(data.get('due_at') or 0),
            status=data.get('status') or 'open',
            created_by='user',
        )
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        return _serialize_todo(row, names)

    def update_todo(self, account_id: str, todo_id: int, fields: dict) -> dict:
        account_id = self.require(account_id)
        clean = dict(fields)
        if 'title' in clean:
            clean['title'] = (clean['title'] or '').strip()
            if not clean['title']:
                raise ValueError('待办标题不能为空')
        st = self.storage(account_id)
        row = st.todo_update(todo_id, **clean)
        if not row:
            raise NotFound(f'没有这条待办事项: {todo_id}')
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        return _serialize_todo(row, names)

    def delete_todo(self, account_id: str, todo_id: int) -> dict:
        account_id = self.require(account_id)
        if not self.storage(account_id).todo_delete(todo_id):
            raise NotFound(f'没有这条待办事项: {todo_id}')
        return {'ok': True}

    def extract_todos(self, account_id: str) -> dict:
        account_id = self.require(account_id)
        cfg = accounts.get_settings(account_id)
        if cfg['agent_backend'] == 'none':
            raise Conflict('没有接入 Agent，无法自动提取待办')
        listener = self.listeners.get(account_id)
        result = listener.extract_todos_now() if listener else ''
        if not result:
            raise Conflict('账号运行中才能自动提取待办，请先启动')
        if result == 'empty':
            raise Conflict('最近 48 小时没有聊天记录，无需提取')
        if result == 'busy':
            raise Conflict('上一次待办提取还没结束')
        return {'ok': True}

    # ---------- 自动工作日报 / 周报 ----------
    def list_reports(self, account_id: str, kind: str = 'all') -> list:
        account_id = self.require(account_id)
        st = self.storage(account_id)
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        k = kind if kind in ('daily', 'weekly') else None
        return [_serialize_report(r, names) for r in st.report_list(kind=k)]

    def generate_report(self, account_id: str, kind: str = 'daily') -> dict:
        account_id = self.require(account_id)
        kind = 'weekly' if kind == 'weekly' else 'daily'
        cfg = accounts.get_settings(account_id)
        listener = self.listeners.get(account_id)
        if listener and listener.active and cfg.get('agent_backend') != 'none':
            res = listener.generate_report_now(kind)
            if res == 'busy':
                raise Conflict('上一份工作报告正在生成中，请稍候')
            if res == 'started':
                return {'mode': 'async'}
        st = self.storage(account_id)
        my_uid = LarkAuth(account_id).user_id
        ctx = reports.collect_report_context(st, cfg, my_user_id=my_uid, kind=kind)
        md = reports.build_fallback_report(ctx['title'], ctx['evidence'])
        row = st.report_add(
            kind=ctx['kind'],
            period_key=ctx['period_key'],
            title=ctx['title'],
            content=md,
            evidence=ctx['evidence'],
        )
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        return {'mode': 'sync', 'report': _serialize_report(row, names)}

    def update_report(self, account_id: str, report_id: int, title: str = None, content: str = None) -> dict:
        account_id = self.require(account_id)
        if title is not None:
            title = title.strip()
            if not title:
                raise ValueError('报告标题不能为空')
        st = self.storage(account_id)
        row = st.report_update(report_id, title=title, content=content)
        if not row:
            raise NotFound(f'没有这份工作报告: {report_id}')
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        return _serialize_report(row, names)

    def send_report(self, account_id: str, report_id: int, chat_id: str, content: str = None) -> dict:
        account_id = self.require(account_id)
        st = self.storage(account_id)
        row = st.report_get(report_id)
        if not row:
            raise NotFound(f'没有这份工作报告: {report_id}')
        md = content if content is not None else (row.content or '')
        if not md.strip():
            raise ValueError('报告内容不能为空')
        if content is not None and content != row.content:
            st.report_update(report_id, content=md)
        from ..proto.compose import plain_markdown
        try:
            client = self.api_client(account_id)
            msg_id = client.send(chat_id, markdown=md)
            if not msg_id:
                raise ValueError('发送失败，未能确认消息已发出')
        except Exception as e:
            st.send_failure_add(chat_id, str(e), content_preview=md[:200], source='report')
            raise
        st.save_sent(msg_id, chat_id, plain_markdown(md), client.auth.user_id, msg_type=2, msg_type_name='POST')
        st.report_mark_sent(report_id, chat_id, msg_id)
        listener = self.listeners.get(account_id)
        if listener and listener.active:
            listener.notify_human_send(chat_id)
        updated = st.report_get(report_id)
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        return {'ok': True, 'msg_id': msg_id, 'report': _serialize_report(updated, names)}

    def delete_report(self, account_id: str, report_id: int) -> dict:
        account_id = self.require(account_id)
        if not self.storage(account_id).report_delete(report_id):
            raise NotFound(f'没有这份工作报告: {report_id}')
        return {'ok': True}

    # ---------- SSH 服务器管理、安全排查、命令审批与审计 ----------
    def ssh_servers(self, account_id: str) -> list:
        account_id = self.require(account_id)
        return ssh.list_servers(account_id)

    def create_ssh_server(self, account_id: str, data: dict) -> dict:
        account_id = self.require(account_id)
        return ssh.save_server(account_id, data)

    def update_ssh_server(self, account_id: str, server_id: str, data: dict) -> dict:
        account_id = self.require(account_id)
        try:
            return ssh.save_server(account_id, data, server_id=server_id)
        except KeyError:
            raise NotFound(f'服务器不存在: {server_id}')

    def delete_ssh_server(self, account_id: str, server_id: str) -> dict:
        account_id = self.require(account_id)
        if not ssh.delete_server(account_id, server_id):
            raise NotFound(f'服务器不存在: {server_id}')
        return {'ok': True}

    def test_ssh_server(self, account_id: str, server_id: str) -> dict:
        """测试 SSH 服务器连通性。在线程里调。"""
        account_id = self.require(account_id)
        if not ssh.get_server(account_id, server_id):
            raise NotFound(f'服务器不存在: {server_id}')
        return ssh.test_connection(account_id, server_id)

    def exec_ssh_command(self, account_id: str, server_id: str, command: str, bypass_approval: bool = False) -> dict:
        """从控制台安全排查终端执行 SSH 命令（source='console', is_self_chat=True）。在线程里调。"""
        account_id = self.require(account_id)
        if not ssh.get_server(account_id, server_id):
            raise NotFound(f'服务器不存在: {server_id}')
        return ssh.exec_command(
            account_id,
            server_id,
            command,
            storage=self.storage(account_id),
            is_self_chat=True,
            source='console',
            bypass_approval=bool(bypass_approval),
        )

    def ssh_guard_check(self, account_id: str, command: str, mode: str = 'readonly',
                        extra_blocked: list = None, extra_allowed: list = None) -> dict:
        self.require(account_id)
        return ssh_guard.evaluate(command, mode=mode, extra_blocked=extra_blocked, extra_allowed=extra_allowed)

    def ssh_approvals(self, account_id: str, status: str = None, server_id: str = None, limit: int = 50) -> list:
        account_id = self.require(account_id)
        limit = max(1, min(int(limit or 50), 200))
        st = self.storage(account_id)
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        st_filter = (status or '').strip() or None
        srv_filter = (server_id or '').strip() or None
        rows = st.ssh_approval_list(status=st_filter, server_id=srv_filter, limit=limit)
        return [_serialize_ssh_approval(r, names) for r in rows]

    def approve_ssh_approval(self, account_id: str, approval_id: int) -> dict:
        """批准并执行待审批的 SSH 变更命令。在线程里调。"""
        account_id = self.require(account_id)
        key = (account_id, int(approval_id))
        with self._ssh_approval_lock:
            if key in self._ssh_approving:
                raise Conflict('该审批单正在执行中，请稍候')
            self._ssh_approving.add(key)
        try:
            st = self.storage(account_id)
            row = st.ssh_approval_get(approval_id)
            if not row:
                raise NotFound(f'没有这条 SSH 审批记录: {approval_id}')
            if row.status != 'pending':
                raise Conflict('该审批单已处理，不能重复审批')
            result = ssh.exec_command(
                account_id,
                row.server_id,
                row.command,
                storage=st,
                chat_id=row.chat_id or '',
                chat_name=row.chat_name or '',
                sender=row.sender or '',
                is_self_chat=True,
                source='approval',
                bypass_approval=True,
            )
            preview = (result.get('stdout') or '').strip()
            stderr_txt = (result.get('stderr') or '').strip()
            if stderr_txt:
                preview = (preview + '\n[stderr]\n' + stderr_txt).strip()
            preview = preview[:4000]
            ok = bool(result.get('ok'))
            status = 'approved' if ok else 'failed'
            exit_code = int(result.get('exit_code') if result.get('exit_code') is not None else -1)
            updated = st.ssh_approval_update(
                approval_id,
                status=status,
                exit_code=exit_code,
                output_preview=preview,
                error=(result.get('error') or '')[:1000],
            )
            names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
            return {
                'ok': ok,
                'approval': _serialize_ssh_approval(updated, names),
                'result': result,
            }
        finally:
            with self._ssh_approval_lock:
                self._ssh_approving.discard(key)

    def reject_ssh_approval(self, account_id: str, approval_id: int) -> dict:
        account_id = self.require(account_id)
        key = (account_id, int(approval_id))
        with self._ssh_approval_lock:
            if key in self._ssh_approving:
                raise Conflict('该审批单正在执行中，无法拒绝')
            st = self.storage(account_id)
            row = st.ssh_approval_get(approval_id)
            if not row:
                raise NotFound(f'没有这条 SSH 审批记录: {approval_id}')
            if row.status != 'pending':
                raise Conflict('该审批单已处理，不能重复操作')
            updated = st.ssh_approval_update(approval_id, status='rejected')
        st.ssh_audit_add(
            server_id=row.server_id or '',
            server_name=row.server_name or '',
            command=ssh_guard.redact_command(row.command or ''),
            decision='rejected',
            risk=row.risk or 'medium',
            reason=row.reason or '已在控制台拒绝执行',
            chat_id=row.chat_id or '',
            chat_name=row.chat_name or '',
            sender=row.sender or '',
            source='approval',
            exit_code=-1,
            duration_ms=0,
            output_preview='',
            error='',
        )
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        return {'ok': True, 'approval': _serialize_ssh_approval(updated, names)}

    def ssh_audit(self, account_id: str, server_id: str = None, decision: str = None, limit: int = 50) -> list:
        account_id = self.require(account_id)
        limit = max(1, min(int(limit or 50), 200))
        st = self.storage(account_id)
        names = {c.chat_id: c.name for c in st.list_chats(limit=1000)}
        srv_filter = (server_id or '').strip() or None
        dec_filter = (decision or '').strip() or None
        rows = st.ssh_audit_list(server_id=srv_filter, decision=dec_filter, limit=limit)
        return [_serialize_ssh_audit(r, names) for r in rows]

    # ---------- 数据 ----------
    def overview(self, account_id: str) -> dict:
        account_id = self.require(account_id)
        st = self.storage(account_id)
        counts = st.message_counts()
        days = st.daily_counts(7)
        chat_rows = st.list_chats(limit=1000)
        names = {c.chat_id: c.name for c in chat_rows}
        now = int(time.time())
        since_7d = now - 7 * 86400
        since_24h = now - 86400

        listener = self.listeners.get(account_id)
        raw_live = listener.live_status() if listener else {'busy': 0, 'queued': 0, 'coalescing': 0, 'stuck': 0, 'active': [], 'loop_blocks': []}
        live = {
            **raw_live,
            'loop_blocks': [
                {**b, 'chat_name': names.get(b.get('chat_id')) or b.get('chat_id') or ''}
                for b in (raw_live.get('loop_blocks') or [])
            ],
        }

        cfg = accounts.get_settings(account_id)
        triggers = cfg.get('triggers') or {}
        run_stats = st.agent_run_stats(since_7d)
        failures_7d = st.send_failures_list(since_ts=since_7d, limit=500)
        missed = st.suspected_missed_messages(
            since_ts=since_24h,
            exclude_chats=triggers.get('exclude_chats'),
            include_chats=triggers.get('include_chats'),
        )
        pending_drafts = st.draft_list(status='pending', limit=50)
        draft_count = st.draft_pending_count()
        pending_ssh_approvals = st.ssh_approval_list(status='pending', limit=50)
        ssh_pending_count = st.ssh_approval_pending_count()
        todo_counts = st.todo_counts()
        active_takeovers = st.takeover_active_map(now=now)
        takeovers = [
            {
                'chat_id': cid,
                'chat': names.get(cid) or cid,
                'paused': True,
                'paused_until': int(info['paused_until']),
                'remaining_sec': int(info['remaining_sec']),
                'reason': info.get('reason') or '',
            }
            for cid, info in active_takeovers.items()
        ]
        pending_count = max(int(live.get('busy', 0)) + int(live.get('queued', 0)), len(st.pending_all()))

        return {
            'counts': {'in': counts.get('in', 0), 'out': counts.get('out', 0)},
            'chats': len(chat_rows),
            'sessions': [{
                'key': s.session_key, 'chat_id': s.chat_id, 'anchor': s.anchor, 'started': bool(s.started),
                'msg_count': s.msg_count,
                'last_active': s.last_active.strftime('%m-%d %H:%M') if s.last_active else '',
            } for s in st.list_sessions(limit=20)],
            'recent': [{
                'id': m.id, 'time': m.create_time, 'direction': m.direction, 'chat_id': m.chat_id, 'chat': m.chat_name or names.get(m.chat_id) or m.chat_id,
                'sender': m.sender_name or m.sender_id, 'sender_id': m.sender_id, 'type': m.msg_type_name,
                'content': (m.content or '')[:200],
            } for m in st.recent_messages(limit=12)],
            'days': days,
            'metrics': {
                'pending_count': pending_count,
                'coalescing_count': int(live.get('coalescing', 0)),
                'draft_count': draft_count,
                'avg_duration_ms': int(run_stats.get('avg_duration_ms', 0)),
                'p95_duration_ms': int(run_stats.get('p95_duration_ms', 0)),
                'send_failures_7d': len(failures_7d),
                'missed_count': len(missed),
                'skipped_human_7d': int(run_stats.get('skipped_human', 0)),
                'skipped_loop_7d': int(run_stats.get('skipped_loop', 0)),
                'todo_open': int(todo_counts.get('open', 0)),
                'todo_pending': int(todo_counts.get('pending_confirm', 0)),
                'todo_overdue': int(todo_counts.get('overdue', 0)),
                'ssh_pending_approvals': ssh_pending_count,
            },
            'live': live,
            'send_failures': [_serialize_failure(r, names) for r in failures_7d[:15]],
            'missed': missed,
            'drafts': [_serialize_draft(d, names) for d in pending_drafts],
            'ssh_approvals': [_serialize_ssh_approval(a, names) for a in pending_ssh_approvals],
            'latest_briefing': _serialize_briefing(st.briefing_latest()),
            'takeovers': takeovers,
        }

    def _agent_enabled(self, triggers: dict, chat_id: str) -> bool:
        include = [str(c) for c in triggers.get('include_chats') or []]
        exclude = [str(c) for c in triggers.get('exclude_chats') or []]
        return chat_id not in exclude and (not include or chat_id in include)

    def _resolve_p2p_peer(self, account_id: str, chat_id: str) -> tuple:
        """解析并缓存私聊会话的 (peer_id, peer_name)；失败时按冷却时间退避，不影响离线/未登录账号。"""
        key = (account_id, str(chat_id))
        cached = self._p2p_peers.get(key)
        if cached and cached[0] and cached[1]:
            return cached
        now = time.time()
        if now < self._p2p_fail.get(key, 0):
            return cached or ('', '')
        try:
            client = self.api_client(account_id)
            peer_id, peer_name = client.get_p2p_peer(chat_id)
        except Exception as e:
            logger.bind(account=account_id).debug(f'补查私聊对象失败(稍后重试): {e}')
            self._p2p_fail[key] = now + self.P2P_PEER_RETRY
            return cached or ('', '')
        peer_id = str(peer_id or '').strip()
        peer_name = str(peer_name or '').strip()
        if peer_id or peer_name:
            merged = (peer_id or (cached[0] if cached else ''), peer_name or (cached[1] if cached else ''))
            self._p2p_peers[key] = merged
            if merged[0] and merged[1]:
                self._p2p_fail.pop(key, None)
            else:
                self._p2p_fail[key] = now + self.P2P_PEER_RETRY
            return merged
        self._p2p_fail[key] = now + self.P2P_PEER_RETRY
        return cached or ('', '')

    def chats(self, account_id: str) -> list:
        account_id = self.require(account_id)
        me = LarkAuth(account_id).user_id
        triggers = accounts.get_settings(account_id)['triggers']
        st = self.storage(account_id)
        prompts = st.chat_prompts_map()
        active_takeovers = st.takeover_active_map()
        chat_projects = {}
        for pr in memory.list_projects(account_id):
            for cid in pr.get('chats') or []:
                chat_projects.setdefault(str(cid), []).append(pr['id'])
        draft_counts = {}
        for d in st.draft_list(status='pending', limit=500):
            draft_counts[d.chat_id] = draft_counts.get(d.chat_id, 0) + 1
        out = st.chat_summaries(me=me)
        for c in out:
            cid = c['chat_id']
            if c['chat_type'] == 1 and (not c['name'] or not c['peer_id']):
                peer_id, peer_name = self._resolve_p2p_peer(account_id, cid)
                if peer_id and not c['peer_id']:
                    c['peer_id'] = peer_id
                if peer_name and not c['name']:
                    c['name'] = peer_name
                    st.update_chat_name(cid, peer_name, 1)
            kind, ident = ('user', c['peer_id']) if c['chat_type'] == 1 and c['peer_id'] else ('chat', cid)
            c['avatar'] = f'/api/accounts/{account_id}/avatars/{kind}/{ident}'
            c['agent_enabled'] = self._agent_enabled(triggers, cid)
            c['has_prompt'] = bool(prompts.get(cid))
            tk = active_takeovers.get(cid)
            c['takeover'] = (
                {'paused': True, 'paused_until': int(tk['paused_until']), 'remaining_sec': int(tk['remaining_sec']), 'reason': tk.get('reason') or ''}
                if tk else {'paused': False, 'paused_until': 0, 'remaining_sec': 0, 'reason': ''}
            )
            c['project_ids'] = chat_projects.get(cid, [])
            c['pending_drafts'] = draft_counts.get(cid, 0)
        return out

    def chat_prompt(self, account_id: str, chat_id: str) -> dict:
        account_id = self.require(account_id)
        return {'chat_id': str(chat_id), 'prompt': self.storage(account_id).chat_prompt_get(chat_id)}

    def set_chat_prompt(self, account_id: str, chat_id: str, prompt: str) -> dict:
        account_id = self.require(account_id)
        saved = self.storage(account_id).chat_prompt_set(chat_id, prompt)
        return {'chat_id': str(chat_id), 'prompt': saved}

    def topics(self, account_id: str, chat_id: str) -> list:
        account_id = self.require(account_id)
        return self.storage(account_id).topic_summaries(chat_id)

    def chat_messages(self, account_id: str, chat_id: str, anchor: str = None, before: tuple = None, limit: int = 50) -> dict:
        account_id = self.require(account_id)
        limit = max(1, min(limit, 200))
        st = self.storage(account_id)
        rows, has_more = st.chat_page(chat_id, anchor=anchor, before=before, limit=limit)
        by_agent = st.agent_sent_ids(m.msg_id for m in rows if m.direction == 'out')
        return {
            'has_more': has_more,
            'messages': [{
                'id': m.id, 'msg_id': m.msg_id, 'time': m.create_time, 'direction': m.direction,
                'sender': m.sender_name or m.sender_id, 'sender_id': m.sender_id, 'type': m.msg_type_name,
                'content': m.content or '', 'anchor': m.anchor or '', 'agent': m.msg_id in by_agent,
            } for m in rows],
        }

    def stats(self, account_id: str) -> dict:
        account_id = self.require(account_id)
        days = self.storage(account_id).daily_counts(7)
        return {'days': days, 'total_in': sum(d['in'] for d in days), 'total_out': sum(d['out'] for d in days)}

    def runtimes(self) -> list:
        """本机 agent CLI 的安装情况(路径+版本)。版本查询要起子进程,缓存 60 秒。"""
        now = time.time()
        cached = self._runtime_cache.get('v')
        if cached and now - cached[0] < 60:
            return cached[1]
        out = []
        for key, info in BACKENDS.items():
            if not info['binary']:
                continue
            path = shutil.which(info['binary'])
            version = ''
            if path:
                try:
                    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
                    r = subprocess.run([path, '--version'], capture_output=True, timeout=8, text=True, encoding='utf-8', errors='replace', creationflags=flags)
                    text = (r.stdout or r.stderr).strip()
                    version = text.splitlines()[0][:80] if text else ''
                except Exception:
                    version = ''
            out.append({'id': key, 'label': info['label'], 'binary': info['binary'], 'installed': bool(path),
                        'path': path or '', 'version': version})
        self._runtime_cache['v'] = (now, out)
        return out

    def models(self, backend: str, refresh: bool = False) -> dict:
        """获取指定后端可用的模型列表,缓存 60 秒;refresh=True 强制重拉。"""
        if backend not in BACKENDS:
            raise ValueError(f'未知后端: {backend}')
        now = time.time()
        cached = self._models_cache.get(backend)
        if not refresh and cached and now - cached[0] < 60:
            return cached[1]
        res = list_models(backend)
        self._models_cache[backend] = (now, res)
        return res

    def check_update(self, refresh: bool = False) -> dict:
        """检查 GitHub Releases 是否有新版本(缓存 10 分钟;refresh=True 强制重拉)。"""
        import requests as _req
        from .. import __app_version__, __update_repo__
        now = time.time()
        cached = self._update_cache.get('v')
        if not refresh and cached and now - cached[0] < 600:
            return {**cached[1], 'self_update': self.updater.snapshot()}
        repo_url = f'https://github.com/{__update_repo__}'
        releases_url = f'{repo_url}/releases'
        base = {
            'current': __app_version__,
            'latest': '',
            'has_update': False,
            'url': releases_url,
            'download_url': '',
            'asset_name': '',
            'notes': '',
            'published_at': '',
            'releases_url': releases_url,
            'repo_url': repo_url,
            'error': '',
        }

        def _ver(v: str) -> tuple:
            parts = []
            for p in str(v or '').strip().lstrip('vV').split('.'):
                m = re.match(r'\d+', p)
                parts.append(int(m.group(0)) if m else 0)
            return tuple(parts or [0])

        try:
            r = _req.get(
                f'https://api.github.com/repos/{__update_repo__}/releases/latest',
                headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'LarkAgentX'},
                timeout=8,
            )
            if r.status_code == 404:
                base['error'] = '暂无已发布的 Release 版本'
                self._update_cache['v'] = (now, base)
                return {**base, 'self_update': self.updater.snapshot()}
            r.raise_for_status()
            data = r.json() or {}
            tag = str(data.get('tag_name') or '').strip()
            latest = tag.lstrip('vV')
            exe_asset = next((a for a in (data.get('assets') or []) if str(a.get('name') or '').lower().endswith('.exe')), None)
            res = {
                **base,
                'latest': latest,
                'has_update': bool(latest) and _ver(latest) > _ver(__app_version__),
                'url': data.get('html_url') or releases_url,
                'download_url': (exe_asset or {}).get('browser_download_url') or '',
                'asset_name': (exe_asset or {}).get('name') or '',
                'notes': str(data.get('body') or '')[:2000],
                'published_at': str(data.get('published_at') or ''),
            }
            self._update_cache['v'] = (now, res)
            return {**res, 'self_update': self.updater.snapshot()}
        except Exception as e:
            base['error'] = f'检查更新失败: {e}'
            return {**base, 'self_update': self.updater.snapshot()}

    def start_update_download(self) -> dict:
        cached = self._update_cache.get('v')
        info = cached[1] if cached else {}
        if not info.get('download_url'):
            info = self.check_update(refresh=False)
        download_url = (info.get('download_url') or '').strip()
        asset_name = (info.get('asset_name') or '').strip()
        latest = (info.get('latest') or '').strip()
        if not download_url:
            raise ValueError(info.get('error') or '当前没有可下载的 Windows 更新包')
        if not asset_name:
            asset_name = download_url.rsplit('/', 1)[-1]
        return self.updater.start_download(download_url, asset_name, latest)

    def update_status(self) -> dict:
        return self.updater.snapshot()

    def apply_update(self) -> dict:
        return self.updater.apply_update()

    def meta(self) -> dict:
        from .. import __app_version__, __version__
        return {
            'version': __version__,
            'app_version': __app_version__,
            'backends': [{'id': k, 'label': v['label'], 'installed': (not v['binary']) or bool(shutil.which(v['binary']))}
                         for k, v in BACKENDS.items()],
            'regions': [{'id': r.name, 'label': r.label} for r in REGIONS.values()],
            'server_time': time.time(),
        }
