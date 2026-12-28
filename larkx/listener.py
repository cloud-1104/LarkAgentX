"""一个账号的常驻监听: WS 收消息 -> 入库 -> (可选)交给本地 coding agent。

`lark listen` 和 web 里的「启动账号」共用这一份。
"""
import asyncio
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from loguru import logger

from . import accounts, media, memory, reports, tasks
from .agent import AgentDispatcher, get_backend
from .agent.dispatcher import is_stale
from .auth import AuthExpired, LarkAuth
from .client import LarkClient
from .locks import FileLock
from .storage import Storage


class ListenerError(Exception):
    pass


class AccountLock(FileLock):
    """同一账号同一时间只允许一个进程监听(lark listen 和 lark web 之间也互斥),
    否则两条连接会把每条消息各回复一遍。"""

    def __init__(self, account_id: str):
        super().__init__(accounts.home_of(account_id) / 'listener.lock')


class UserLock(FileLock):
    """同一个飞书用户在本机只允许监听一处。AccountLock 按数据目录区分,换一个 LARKX_HOME
    (另一份数据目录、演示服务)就拦不住;这把锁放在系统临时目录,按区域 + user_id 区分。"""

    def __init__(self, region: str, user_id: str):
        super().__init__(Path(tempfile.gettempdir()) / 'larkx-locks' / f'{region}-{user_id}.lock')


class Listener:
    # idle -> starting -> connecting -> running <-> reconnecting
    # 终态: stopped(被取消) / login_required(凭证失效) / error
    ACTIVE = ('starting', 'connecting', 'running', 'reconnecting')
    CLOSED_WAIT = 2     # 服务端正常关闭 WS 后多久重连
    ERROR_WAIT = 10     # 异常断开后多久重连
    SELF_ECHO_WAIT = 3  # 和自己的会话: 等 lark send 把自己发的消息落库,再判断回显是不是用户亲手发的

    def __init__(self, account_id: str=None, agent: bool=True, cfg: dict=None):
        self.account_id = accounts.normalize(account_id)
        self.agent = agent
        self.cfg = cfg if cfg is not None else accounts.get_settings(self.account_id)
        self.log = logger.bind(account=self.account_id)
        self.state = 'idle'
        self.error = ''
        self.client = None
        self.dispatcher = None
        self.storage = None
        self.task = None
        self.locks = []
        self._background = None      # 定时任务、每日回顾、补收(跑在 client.loop 上)
        self._catchup_from = None    # 需要补收时,从这个时间点之后有动静的会话开始核对
        self._last_media_cleanup = 0.0

    @property
    def active(self) -> bool:
        return self.state in self.ACTIVE

    def stats(self) -> dict:
        return self.dispatcher.stats() if self.dispatcher else {'busy': 0, 'queued': 0, 'coalescing': 0, 'stuck': 0}

    def live_status(self) -> dict:
        if self.dispatcher:
            return self.dispatcher.live_status()
        return {'busy': 0, 'queued': 0, 'coalescing': 0, 'stuck': 0, 'active': [], 'loop_blocks': []}

    def interrupt_session(self, session_key: str) -> dict:
        if not self.dispatcher:
            return {'stopped': False, 'dropped_coalesced': 0}
        if self.client and self.client._loop_started:
            return asyncio.run_coroutine_threadsafe(
                self._interrupt_in_loop(session_key), self.client.loop
            ).result(timeout=10)
        return self.dispatcher.interrupt_session(session_key)

    async def _interrupt_in_loop(self, session_key: str) -> dict:
        return self.dispatcher.interrupt_session(session_key)

    def notify_human_send(self, chat_id: str, anchor: str = '', ts: int = None):
        if self.dispatcher and self.client and self.client._loop_started:
            asyncio.run_coroutine_threadsafe(
                self._notify_human_in_loop(chat_id, anchor, ts), self.client.loop
            )

    async def _notify_human_in_loop(self, chat_id: str, anchor: str = '', ts: int = None):
        if self.dispatcher:
            self.dispatcher.notify_human_reply(chat_id, anchor=anchor, ts=ts)

    def reset_loop_guard(self, chat_id: str):
        if self.dispatcher:
            self.dispatcher.loop_guard.reset_chat(chat_id)

    def _set(self, state: str, error: str=''):
        self.state, self.error = state, error

    def apply_settings(self, new: dict):
        """运行中热更新设置。dispatcher / backend / on_message 共用同一个 cfg 字典,
        只做 update(不 clear),别的线程读到的永远是完整配置;换后端则替换 dispatcher.backend。"""
        old_backend = self.cfg.get('agent_backend')
        self.cfg.update(new)
        if self.dispatcher and new.get('agent_backend') != old_backend:
            self.dispatcher.backend = get_backend(storage=self.storage, cfg=self.cfg, account_id=self.account_id)
        self.log.info('设置已热更新' + (f',agent 后端 {old_backend} -> {new.get("agent_backend")}' if new.get('agent_backend') != old_backend else ''))

    async def run(self, auth: LarkAuth=None):
        """一直跑,直到被取消(stopped)或凭证失效(抛 AuthExpired)。"""
        self._set('starting')
        try:
            await self._run(auth)
        except asyncio.CancelledError:
            self._set('stopped')
            raise
        except AuthExpired as e:
            # 网络抖动导致校验失败不等于凭证失效,别让用户白白重新扫码
            transient = bool(auth and auth.transient_error)
            self._set('error' if transient else 'login_required', str(e))
            self.log.error(str(e))
            raise
        except Exception as e:
            self._set('error', str(e))
            self.log.error(f'监听异常退出: {e}')
            raise
        finally:
            await self._cleanup()

    async def _cleanup(self):
        if self._background and not self._background.done():
            self._background.cancel()
        if self.dispatcher and self.client and self.client._loop_started:
            try:
                fut = asyncio.run_coroutine_threadsafe(self.dispatcher.shutdown(), self.client.loop)
                await asyncio.wait_for(asyncio.wrap_future(fut), timeout=5)
            except Exception as e:
                self.log.debug(f'关闭 agent 队列失败: {e}')
        if self.client:
            self.client.close()
        if self.storage:
            self.storage.close()
        for lock in self.locks:
            lock.release()
        self.locks = []

    def review_now(self) -> str:
        """网页上点「立即回顾」(在线程里调,会等后台给出结果)。返回 'started' / 'busy' / 'empty';
        账号没在运行或没接 agent 时返回 ''。"""
        if not (self.active and self.dispatcher and self.client and self.client._loop_started):
            return ''
        return asyncio.run_coroutine_threadsafe(self._run_review(), self.client.loop).result(timeout=30)

    def generate_report_now(self, kind: str = 'daily') -> str:
        """触发异步生成工作日报/周报。返回 'started' / 'busy' / ''。"""
        if not (self.active and self.dispatcher and self.client and self.client._loop_started):
            return ''
        return asyncio.run_coroutine_threadsafe(self._run_report(kind, notify_self=False), self.client.loop).result(timeout=30)

    def extract_todos_now(self) -> str:
        """触发从近期 48 小时聊天记录自动提取待办。返回 'started' / 'busy' / 'empty' / ''。"""
        if not (self.active and self.dispatcher and self.client and self.client._loop_started):
            return ''
        return asyncio.run_coroutine_threadsafe(self._run_todo_extract(), self.client.loop).result(timeout=30)

    async def _run(self, auth: LarkAuth=None):
        lock = AccountLock(self.account_id)
        if not lock.acquire():
            raise ListenerError('该账号已在其他进程中运行（lark listen 或 lark web），同时运行会重复回复。请先停止另一处。')
        self.locks.append(lock)
        if auth is None:
            auth = LarkAuth(self.account_id)
        self.client = client = await asyncio.to_thread(LarkClient, auth)
        self.storage = st = Storage(account_id=self.account_id)
        if self.agent and (not auth.user_id):
            await asyncio.to_thread(auth._fetch_profile)
            auth.save()
        if self.agent and (not auth.user_id):
            raise ListenerError('无法确定当前账号 user_id,--agent 存在自回环风险,已拒绝启动。请先 lark auth check 确认凭证有效。')
        if auth.user_id:
            region = getattr(getattr(auth, 'region', None), 'name', '') or 'feishu'
            user_lock = UserLock(region, str(auth.user_id))
            if not user_lock.acquire():
                raise ListenerError('这个飞书账号已在本机其他地方运行（另一个数据目录或演示服务），同时运行会重复回复。请先停止另一处。')
            self.locks.append(user_lock)
        cfg = self.cfg
        if self.agent:
            backend = get_backend(storage=st, cfg=cfg, account_id=self.account_id)

            async def reply_fn(chat_id, text, root_id=None, quote_id=None):
                msg_id = await asyncio.to_thread(client.send_msg, text, chat_id, root_id, quote_id)
                # 回执也要落库,否则在「和自己的会话」里它的回显会被当成用户发的,又触发一轮 agent
                if msg_id:
                    st.save_sent(msg_id, chat_id, text, auth.user_id, root_id=root_id)
                return msg_id
            self.dispatcher = AgentDispatcher(backend, reply_fn, cfg=cfg, account_id=self.account_id, storage=st)
            self.dispatcher.denied = lambda msg: self._deny(msg, reply_fn)
            self.dispatcher.accepted = self._ack
            self.dispatcher.prepare = self._prepare_images
            self.dispatcher.on_report_ready = self._notify_report_ready
        log = self.log
        name_cache = {}

        async def on_message(msg, catchup=False):
            """返回这条是不是第一次入库。catchup: 补收回来的,发送时间太久的只入库不交给 agent。"""
            chat_id = msg['chat_id']
            chat_type = msg.get('chat_type', 0)
            is_own = str(msg['from_id']) == str(auth.user_id)
            sender_key = (msg['from_id'], chat_id)
            if not name_cache.get(sender_key):
                resolved_sender = await asyncio.to_thread(client.get_user_name, msg['from_id'], chat_id)
                if resolved_sender:
                    name_cache[sender_key] = resolved_sender
            sender_name = name_cache.get(sender_key) or ''
            if not name_cache.get(chat_id):
                if chat_type in (2, 3):
                    resolved_chat = await asyncio.to_thread(client.get_group_name, chat_id)
                    if resolved_chat:
                        name_cache[chat_id] = resolved_chat
                        st.update_chat_name(chat_id, resolved_chat, chat_type)
                elif chat_type == 1:
                    if not is_own and sender_name:
                        name_cache[chat_id] = sender_name
                        st.update_chat_name(chat_id, sender_name, chat_type)
                    else:
                        _, peer_name = await asyncio.to_thread(client.get_p2p_peer, chat_id)
                        if peer_name:
                            name_cache[chat_id] = peer_name
                            st.update_chat_name(chat_id, peer_name, chat_type)
            chat_name = name_cache.get(chat_id) or ''
            typed_in_self_chat = False
            if is_own and chat_type == 1 and self.dispatcher and (cfg.get('triggers') or {}).get('self_chat_enabled'):
                if await asyncio.to_thread(client.is_self_chat, chat_id):
                    # agent 的回复(lark send)和网页发的消息都按服务端 id 先落库;等落完,库里没有的才是用户亲手发的。
                    # 这一步挡的是死循环: agent 在这个会话里回复,回显回来不能再交给 agent
                    await asyncio.sleep(self.SELF_ECHO_WAIT)
                    typed_in_self_chat = not st.message_exists(msg['msg_id'], chat_id)
            saved = st.save_message(msg, sender_name=sender_name, chat_name=chat_name,
                                    direction='out' if is_own else 'in')
            if saved:
                where = chat_name or chat_id
                content = msg['content'] or ''
                shown = content[:80] + ('…' if len(content) > 80 else '')
                line = f"[{where}] {sender_name or msg['from_id']}: {shown}"
                if is_own and sys.stderr.isatty():
                    line = f'\x1b[36m{line}\x1b[0m'
                log.info(line)
                # 补收回来的旧消息只入库: 不标已读(对方会看到已读回执),也不交给 agent
                stale = catchup and is_stale(msg)
                if cfg.get('mark_read') and not is_own and msg.get('position') and not stale:
                    await asyncio.to_thread(client.mark_read, chat_id, msg['position'], [msg['msg_id']])
                # 本人在非自聊会话发送的消息: 判定是否为本人人工回复(非 agent_sent), 触发人工接管
                if is_own and not typed_in_self_chat and self.dispatcher and not catchup:
                    mid = str(msg.get('msg_id') or '')
                    is_agent_msg = mid in st.agent_sent_ids([mid])
                    if not is_agent_msg and self.dispatcher.has_active_chat(chat_id):
                        await asyncio.sleep(0.8)
                        is_agent_msg = mid in st.agent_sent_ids([mid])
                    if not is_agent_msg:
                        self.dispatcher.notify_human_reply(chat_id, anchor=msg.get('anchor') or '', ts=msg.get('create_time') or int(time.time()))
                if self.dispatcher and not stale:
                    await self.dispatcher.submit(msg, chat_name=chat_name, sender_name=sender_name, my_user_id=auth.user_id, self_chat=typed_in_self_chat)
            return saved

        self._on_message, self._auth = on_message, auth
        # 上次停止前最后一条消息之后的都要补收一遍(最多往前 1 天);库里还没有消息的新账号不补
        last = st.latest_message_time()
        self._catchup_from = max(last, time.time() - 86400) if last else None
        client._ensure_loop()
        self._background = asyncio.run_coroutine_threadsafe(self._background_loop(), client.loop)
        down_at = None

        def connected():
            self._set('running')
            if down_at is not None and self._catchup_from is None:
                self._catchup_from = down_at

        while True:
            self._set('connecting' if self.state != 'reconnecting' else 'reconnecting', self.error)
            reason = ''
            try:
                await client.connect_websocket(on_message, on_connected=connected)
                reason, wait = 'WS 被服务端关闭', self.CLOSED_WAIT
            except AuthExpired:
                raise
            except Exception as e:
                reason, wait = f'WS 断开: {e}', self.ERROR_WAIT
            down_at = down_at if self.state == 'reconnecting' else time.time()
            self._set('reconnecting', reason)
            log.warning(f'{reason},{wait}s 后重连')
            await asyncio.sleep(wait)

    # ---- 后台:补收、定时任务、每日回顾(都跑在 client.loop 上,和 dispatcher 同一个循环) ----
    TICK = 10
    CATCHUP_EVERY = 900        # 兜底:每 15 分钟核对一次,补上长连接漏推的
    CATCHUP_MAX = 500          # 每轮最多补拉多少条
    CATCHUP_PER_CHAT = 200     # 每个会话最多补最近这么多条
    CATCHUP_SLACK = 300        # 本机和服务端的时钟可能差一点,定起点时往前多留 5 分钟
    CLEANUP_INITIAL_DELAY = 60 # 启动后 60 秒执行首次媒体缓存清理
    CLEANUP_EVERY = 21600      # 每 6 小时自动清理一次过期媒体与附件缓存

    async def _background_loop(self):
        if self.dispatcher:
            try:
                await self.dispatcher.restore()
            except Exception as e:
                self.log.warning(f'恢复上次没处理完的消息失败: {e}')
        started_at = time.time()
        last_check = started_at
        while True:
            await asyncio.sleep(self.TICK)
            try:
                if self._catchup_from is not None and self.state == 'running':
                    since, self._catchup_from = self._catchup_from, None
                    await self._catch_up(since)
                    last_check = time.time()
                elif time.time() - last_check >= self.CATCHUP_EVERY and self.state == 'running':
                    await self._catch_up(last_check - 60)
                    last_check = time.time()
                await self._maybe_cleanup_media(started_at)
                if self.dispatcher:
                    await self._run_due_tasks()
                    await self._maybe_review()
                    await self._maybe_work_reports()
                    await self._check_due_todos()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log.warning(f'后台任务出错: {e}')

    async def _maybe_cleanup_media(self, started_at: float = 0.0):
        days = int(self.cfg.get('media_retention_days') or 0)
        if days <= 0:
            return
        now = time.time()
        if self._last_media_cleanup == 0.0:
            if started_at and (now - started_at) < self.CLEANUP_INITIAL_DELAY:
                return
        elif (now - self._last_media_cleanup) < self.CLEANUP_EVERY:
            return
        self._last_media_cleanup = now
        res = await asyncio.to_thread(media.cleanup_media, self.account_id, days)
        if res.get('removed_files') or res.get('removed_dirs'):
            freed_mb = res.get('freed_bytes', 0) / (1024 * 1024)
            self.log.info(
                f'自动清理过期媒体缓存（保留 {days} 天）: 删除 {res["removed_files"]} 个文件、'
                f'{res["removed_dirs"]} 个空目录，释放 {freed_mb:.2f} MB'
            )

    async def _catch_up(self, since: float):
        """核对 since 之后有更新的会话,把 WS 没推到的消息拉回来入库(太久以前的只入库不回复)。
        每个会话从 since 之前本地最后一条往后数,只拉本地缺的 position。"""
        st, client = self.storage, self.client
        chats = await asyncio.to_thread(client.feed_chats, since - 60)
        if not chats:
            return
        latest = await asyncio.to_thread(client.last_positions, chats)
        todo = []
        for chat_id, server_pos in latest.items():
            base, have = st.catchup_range(chat_id, since - self.CATCHUP_SLACK)
            # 本地没有更早记录的会话(断线期间新出现的)只补最近几条
            start = max(base + 1 if base else server_pos - 19, server_pos - self.CATCHUP_PER_CHAT + 1, 1)
            missing = [p for p in range(start, server_pos + 1) if p not in have]
            if missing:
                todo.append((chat_id, missing))
        budget, got = self.CATCHUP_MAX, 0
        for chat_id, missing in sorted(todo, key=lambda t: len(t[1])):
            missing = missing[-budget:]
            for i in range(0, len(missing), 50):
                msgs = await asyncio.to_thread(client.pull_history, chat_id, missing[i:i + 50])
                for m in msgs:
                    if m.get('from_id') and await self._on_message(m, catchup=True):
                        got += 1
            budget -= len(missing)
            if budget <= 0:
                break
        if got:
            self.log.info(f'补收到 {got} 条长连接没推送的消息')

    async def _run_due_tasks(self):
        now = datetime.now()
        for task in self.storage.task_list():
            verdict = tasks.due(task, now)
            if verdict == 'expire':
                self.storage.task_run_record_expired(task)
                self.storage.task_remove(task.id)
                self.log.info(f'定时任务 #{task.id} 已过期超过 1 小时,不再执行: {task.content[:40]}')
            elif verdict == 'run':
                task_run_id = self.storage.task_run_start(task)
                if task.kind == 'daily':
                    self.storage.task_reschedule(task.id, int(tasks.next_daily(task.daily_at, now).timestamp()))
                else:
                    self.storage.task_remove(task.id)
                self.log.info(f'定时任务 #{task.id} 到点: {task.content[:40]}')
                await self.dispatcher.enqueue_task(task, task_run_id=task_run_id)

    async def _maybe_review(self):
        """每日回顾:到了设定的时间、一小时内、今天还没做过。账号那会儿没在运行就跳过,不补。"""
        at = self.cfg.get('memory_review_at') or ''
        if not (self.cfg.get('memory_enabled') and at):
            return
        try:
            due_at = datetime.combine(date.today(), datetime.strptime(at, '%H:%M').time())
        except ValueError:
            return
        now = datetime.now()
        state = accounts.read_meta(self.account_id).get('memory_review_last') or ''
        if due_at <= now < due_at + timedelta(hours=1) and state != date.today().isoformat():
            accounts.update_meta(self.account_id, memory_review_last=date.today().isoformat())
            await self._run_review()

    async def _run_review(self) -> str:
        since_ts = int(time.time()) - 86400
        msgs = self.storage.messages_since(since_ts, memory.REVIEW_MAX_MESSAGES)
        transcript = memory.review_transcript(self.storage, since_ts, self._auth.user_id)
        if not transcript:
            self.log.info('每日回顾: 最近 24 小时没有聊天,跳过')
            return 'empty'
        stats = {
            'messages': len(msgs),
            'chats': len({m.chat_id for m in msgs}),
        }
        if not await self.dispatcher.enqueue_review(transcript, stats=stats):
            self.log.info('每日回顾: 上一次还没结束,这次跳过')
            return 'busy'
        self.log.info('开始每日回顾,整理分层长期记忆并生成每日工作简报')
        return 'started'

    async def _maybe_work_reports(self):
        now = datetime.now()
        meta = accounts.read_meta(self.account_id)
        # 每日工作日报
        daily_at = (self.cfg.get('daily_report_at') or '').strip()
        if daily_at:
            try:
                due_at = datetime.combine(date.today(), datetime.strptime(daily_at, '%H:%M').time())
                today_key = date.today().isoformat()
                if due_at <= now < due_at + timedelta(hours=1) and meta.get('daily_report_last') != today_key:
                    accounts.update_meta(self.account_id, daily_report_last=today_key)
                    await self._run_report('daily', notify_self=bool(self.cfg.get('report_send_self', True)))
            except ValueError:
                pass
        # 每周工作周报
        weekly_at = (self.cfg.get('weekly_report_at') or '').strip()
        weekly_day = int(self.cfg.get('weekly_report_day') if self.cfg.get('weekly_report_day') is not None else 4)
        if weekly_at and now.weekday() == weekly_day:
            try:
                due_at = datetime.combine(date.today(), datetime.strptime(weekly_at, '%H:%M').time())
                iso_year, iso_week, _ = now.isocalendar()
                week_key = f'{iso_year}-W{iso_week:02d}'
                if due_at <= now < due_at + timedelta(hours=1) and meta.get('weekly_report_last') != week_key:
                    accounts.update_meta(self.account_id, weekly_report_last=week_key)
                    await self._run_report('weekly', notify_self=bool(self.cfg.get('report_send_self', True)))
            except ValueError:
                pass

    async def _run_report(self, kind: str = 'daily', notify_self: bool = False) -> str:
        ctx = await asyncio.to_thread(
            reports.collect_report_context, self.storage, self.cfg, self._auth.user_id, kind
        )
        prompt = reports.build_report_prompt(ctx['kind'], ctx['title'], ctx['context_text'])
        if not await self.dispatcher.enqueue_report(
            ctx['kind'], ctx['period_key'], ctx['title'], prompt, ctx['evidence'], notify_self=notify_self
        ):
            self.log.info(f'{ctx["title"]}: 上一次生成还没结束,跳过')
            return 'busy'
        self.log.info(f'开始生成 {ctx["title"]}')
        return 'started'

    async def _notify_report_ready(self, row):
        """自动生成日报/周报后, 如果能找到「和自己的会话」, 先发给自己确认。"""
        if not self.client:
            return
        self_chat_id = ''
        for c in self.storage.list_chats(limit=100):
            if c.chat_type == 1:
                try:
                    if await asyncio.to_thread(self.client.is_self_chat, c.chat_id):
                        self_chat_id = c.chat_id
                        break
                except Exception:
                    continue
        if not self_chat_id:
            return
        text = f'📝 **{row.title}**（草稿已生成，请在控制台核对后再决定是否发群）\n\n{row.content}'
        msg_id = await asyncio.to_thread(self.client.send, self_chat_id, markdown=text)
        if msg_id:
            self.storage.save_sent(msg_id, self_chat_id, text[:4000], self._auth.user_id, msg_type=2, msg_type_name='POST')
            self.storage.mark_agent_sent(msg_id, self_chat_id)

    async def _run_todo_extract(self) -> str:
        transcript = memory.review_transcript(self.storage, int(time.time()) - 48 * 3600, self._auth.user_id)
        if not transcript:
            return 'empty'
        if not await self.dispatcher.enqueue_todo_extract(transcript):
            return 'busy'
        self.log.info('开始从最近 48 小时聊天记录提取待办事项')
        return 'started'

    async def _check_due_todos(self):
        due_items = self.storage.todo_due_unreminded()
        for item in due_items:
            self.storage.todo_mark_reminded(item.id)
            src = f'（来自 {item.source_chat_name}）' if item.source_chat_name else ''
            self.log.warning(f'⏰ 待办到期提醒 #{item.id}: {item.title}{src}')

    async def _deny(self, msg: dict, reply_fn):
        """名单外的人触发了 agent:回一句设置好的话。上一条刚回过同样的话就不再回,免得和对方的自动回复来回刷。"""
        text = (self.cfg.get('deny_reply') or '').strip()
        chat_id = str(msg['chat_id'])
        if not text or self.storage.last_out_content(chat_id) == text:
            return
        anchor = msg.get('anchor') or ''
        await reply_fn(chat_id, text, anchor or None, None if anchor else msg.get('msg_id'))

    async def _prepare_images(self, msg: dict):
        """只有确定要交给 agent 的消息才按需下载图片、文件附件并查询发送者部门/岗位，避免对无关群聊浪费流量与接口请求。"""
        imgs = list(msg.get('_images') or [])
        if msg.get('_raw_images') or media.extract_images(msg.get('msg_type', 0), msg.get('content_data') or {}):
            try:
                downloaded = await asyncio.to_thread(media.download_message_images, self._auth, msg, self.account_id)
                if downloaded:
                    imgs.extend(downloaded)
            except Exception as e:
                self.log.warning(f'准备消息图片失败 msg={msg.get("msg_id")}: {e}')

        if self.cfg.get('file_auto_download', True) and media.extract_file(msg.get('msg_type', 0), msg.get('content_data') or {}):
            max_mb = max(1, int(self.cfg.get('file_max_mb') or media.MAX_AUTO_FILE_MB))
            max_bytes = max_mb * 1024 * 1024
            try:
                info = await asyncio.to_thread(
                    media.download_message_file, self._auth, msg, self.account_id, max_bytes
                )
                if info:
                    msg['_files'] = [info]
                    for ex_img in (info.get('extracted_images') or [])[:5]:
                        if len(imgs) >= media.MAX_AUTO_IMAGES:
                            break
                        if ex_img.get('path'):
                            imgs.append(ex_img)
            except Exception as e:
                self.log.warning(f'准备消息文件失败 msg={msg.get("msg_id")}: {e}')

        if imgs:
            msg['_images'] = imgs

        from_id = str(msg.get('from_id') or '').strip()
        my_uid = str(getattr(getattr(self, '_auth', None), 'user_id', '') or '')
        if from_id and from_id != my_uid and self.client is not None:
            try:
                prof = await asyncio.to_thread(self.client.get_user_profile, from_id)
                if isinstance(prof, dict):
                    msg['_sender_dept'] = prof.get('dept') or ''
                    msg['_sender_title'] = prof.get('title') or ''
            except Exception as e:
                self.log.debug(f'获取发送者部门/岗位失败 uid={from_id}: {e}')

    _prepare_media = _prepare_images

    def _ack(self, msg: dict):
        """收到要处理的消息先点个 👌。注意:点在别人的消息上,那条消息会变成已读。"""
        if not (self.cfg.get('ack_reaction') and msg.get('msg_id')):
            return

        async def go():
            try:
                await asyncio.to_thread(self.client.add_reaction, msg['msg_id'])
            except Exception as e:
                self.log.debug(f'点 👌 失败: {e}')
        asyncio.ensure_future(go())
