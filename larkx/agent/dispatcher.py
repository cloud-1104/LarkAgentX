import asyncio
import inspect
import os
import time
from datetime import datetime
from xml.sax.saxutils import escape, quoteattr

from loguru import logger

from .. import accounts, media, memory, reports, ssh
from .antiloop import LoopGuard

INSTRUCTIONS = (
    '以上是飞书会话里新到的消息(XML 里有会话/发送者/内容; 连续多条合并时会以 <messages> 呈现)。'
    '你以本人第一人称在飞书里回复同事,完整对话历史你都有,遵守以下规则:\n'
    '1. 真人同事口吻: 简洁直接、先给结论再补关键点; 避免生硬敬语("您"、"好的，我来为您…")、空洞套话和过度客套。'
    '简单对话直接用一两句自然口语回复,不要动辄套大标题或大段项目符号清单; 涉及文件路径或命令时优先写纯文本,减少转义错乱。\n'
    '2. 分对象说大白话: 判断对方岗位和提问方式(若 <sender> 带有 dept/title，可直接据此判断对方部门与岗位),'
    '若对方是客服、运营、销售、行政等非技术同事(或问题本身偏业务/客户反馈),'
    '避免堆砌研发黑话(如代码路径、数据库表名、接口字段、HTTP 状态码、堆栈报错、容器/进程名等),'
    '改用对方听得懂的大白话说明「什么原因 + 对客户/业务有什么影响 + 现在怎么操作或怎么回复客户」,必要时附可直接发给客户的简短解释话术; '
    '仅在和研发/测试同事排查技术问题或自聊时,才直接输出代码、日志与技术细节。\n'
    '3. 先查上下文、缺信息主动追问: 收到空 @、孤立字符串、单张截图或上下文不明的消息时,先执行 lark messages <chat_id> --limit 15 查看近期记录。'
    '若排查故障、提 Bug 或提需求仍缺少关键信息(如复现步骤、报错截图/日志、影响对象/环境、预期结果或需求范围),且这些信息未在 <chat_rules> 或近期聊天记录中给出,'
    '不要凭空猜测或沉默卡住,应在一轮内简明、有针对性地主动追问补齐所需细节; 已明确的信息直接采用,绝不重复盘问。\n'
    '4. 高危操作与排期红线: 严禁替本人批准不可逆或高危操作(删除密钥/数据、解绑账号、线上发布/回滚、修改生产配置/权限等),也不要替本人承诺未经确认的排期或上线时间; '
    '遇到需本人拍板的事项如实说明并记录待确认。绝不编造未实际核查过的服务器或线上运行状态。\n'
    '5. 克制与防刷屏: 闲聊收尾、玩笑/测试刷屏、别人已解决的问题,以及与其他机器人/AI 的互相客套寒暄,直接结束不要再接话。'
)
OUTPUT_RULES = '不需要回复就直接结束,不要解释、不要复述消息。'
# 发送选项,写给 agent 看。撤回、转发、@ 只在明确要求时用
SEND_HELP = (
    'lark send 的其他用法: -m 按 markdown 发(代码块、列表、加粗、链接);--mention 用户id:名字 真正 @ 某人(可重复,'
    '正文里写到的「@名字」会变成 @);--image 路径 / --file 路径 发图片或文件。lark recall 消息id 撤回自己发的消息;'
    'lark forward 消息id... --to 会话id [--merge] 转发。'
    '查看历史消息附带的文件/压缩包/图片时,可用 lark download 消息id [--chat 会话id] 自动下载并解压/解析到授权媒体目录。'
    'lark task add --in 30m / --at "2026-01-02 09:00" / --daily 09:00 "要做的事" '
    '安排定时任务(到点后在当前会话里交给你处理),lark task 查看,lark task rm 编号 删除。'
    '当对话中出现明确的他人交代任务或本人承诺待办时,可用 lark todo add "标题" --role assigned_to_me|my_commitment|follow_up '
    '--priority high|medium|low --due "截止时间" --pending 记录到智能待办中心供本人确认。'
)
# 太久以前的消息(重启后排队里剩下的、补收回来的)只入库不回复,免得回复几个小时前的事
STALE_SECONDS = 600
REVIEW_KEY = 'memory-review'
TODO_EXTRACT_KEY = 'todo-extract'


def _ts(msg: dict) -> str:
    t = msg.get('create_time')
    if not t:
        return ''
    try:
        return datetime.fromtimestamp(int(t)).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return str(t)


def _format_images_xml(imgs: list, indent: str = '  ') -> list:
    if not imgs:
        return []
    lines = [f'{indent}<images>']
    for img in imgs:
        attrs = []
        if img.get('path'):
            attrs.append(f'path={quoteattr(str(img["path"]))}')
        if img.get('key'):
            attrs.append(f'key={quoteattr(str(img["key"]))}')
        if img.get('width') and img.get('height'):
            attrs.append(f'size={quoteattr(f"{img["width"]}x{img["height"]}")}')
        if img.get('alt'):
            attrs.append(f'alt={quoteattr(str(img["alt"]))}')
        if img.get('error'):
            attrs.append(f'error={quoteattr(str(img["error"]))}')
        lines.append(f'{indent}  <image {" ".join(attrs)}/>')
    lines.append(f'{indent}</images>')
    return lines


def _format_files_xml(files_list: list, indent: str = '  ') -> list:
    if not files_list:
        return []
    lines = [f'{indent}<files>']
    for f in files_list:
        attrs = []
        if f.get('name'):
            attrs.append(f'name={quoteattr(str(f["name"]))}')
        if f.get('size') is not None and str(f.get('size')) != '':
            attrs.append(f'size={quoteattr(str(f["size"]))}')
        if f.get('kind'):
            attrs.append(f'kind={quoteattr(str(f["kind"]))}')
        if f.get('path'):
            attrs.append(f'path={quoteattr(str(f["path"]))}')
        if f.get('parsed_text'):
            attrs.append(f'parsed_text={quoteattr(str(f["parsed_text"]))}')
        if f.get('extracted_dir'):
            attrs.append(f'extracted_dir={quoteattr(str(f["extracted_dir"]))}')
        if f.get('truncated'):
            attrs.append('truncated="true"')
        if f.get('note'):
            attrs.append(f'note={quoteattr(str(f["note"]))}')
        if f.get('error'):
            attrs.append(f'error={quoteattr(str(f["error"]))}')
        entries = f.get('entries') or []
        attr_str = (' ' + ' '.join(attrs)) if attrs else ''
        if entries:
            lines.append(f'{indent}  <file{attr_str}>')
            for entry in entries:
                lines.append(f'{indent}    <entry>{escape(str(entry))}</entry>')
            lines.append(f'{indent}  </file>')
        else:
            lines.append(f'{indent}  <file{attr_str}/>')
    lines.append(f'{indent}</files>')
    return lines


def _format_sender_xml(m: dict) -> str:
    attrs = [
        f'id={quoteattr(str(m.get("from_id")))}',
        f'name={quoteattr(str(m.get("_sender_name") or ""))}',
    ]
    dept = str(m.get('_sender_dept') or '').strip()
    title = str(m.get('_sender_title') or '').strip()
    if dept:
        attrs.append(f'dept={quoteattr(dept)}')
    if title:
        attrs.append(f'title={quoteattr(title)}')
    return f'  <sender {" ".join(attrs)}/>'


def build_xml_message(m: dict) -> str:
    merged = m.get('_merged_messages') or []
    if len(merged) > 1:
        lines = [f'<messages count="{len(merged)}">']
        lines.append(
            f'  <chat id={quoteattr(str(m.get("chat_id")))} name={quoteattr(str(m.get("_chat_name") or ""))} '
            f'type={quoteattr(str(m.get("chat_type_name") or ""))} anchor={quoteattr(str(m.get("anchor") or ""))}/>'
        )
        lines.append(_format_sender_xml(m))
        if m.get('at_me'):
            lines.append('  <at_me>true</at_me>')
        for item in merged:
            lines.append(
                f'  <item msg_id={quoteattr(str(item.get("msg_id") or ""))} time={quoteattr(_ts(item))}>'
                f'{escape(str(item.get("content") or ""))}</item>'
            )
        lines.extend(_format_images_xml(m.get('_images') or [], indent='  '))
        lines.extend(_format_files_xml(m.get('_files') or [], indent='  '))
        lines.append('</messages>')
        return '\n'.join(lines)

    lines = ['<message>']
    lines.append(
        f'  <chat id={quoteattr(str(m.get("chat_id")))} name={quoteattr(str(m.get("_chat_name") or ""))} '
        f'type={quoteattr(str(m.get("chat_type_name") or ""))} anchor={quoteattr(str(m.get("anchor") or ""))}/>'
    )
    lines.append(_format_sender_xml(m))
    if m.get('msg_id'):
        lines.append(f'  <msg_id>{escape(str(m["msg_id"]))}</msg_id>')
    if m.get('at_me'):
        lines.append('  <at_me>true</at_me>')
    lines.append(f'  <time>{escape(_ts(m))}</time>')
    lines.append(f'  <content>{escape(str(m.get("content") or ""))}</content>')
    lines.extend(_format_images_xml(m.get('_images') or [], indent='  '))
    lines.extend(_format_files_xml(m.get('_files') or [], indent='  '))
    lines.append('</message>')
    return '\n'.join(lines)


def is_stale(msg: dict, now: float = None) -> bool:
    try:
        return (now or time.time()) - int(msg.get('create_time') or 0) > STALE_SECONDS
    except (TypeError, ValueError):
        return False


def _merge_messages(msgs: list) -> dict:
    if len(msgs) == 1:
        return msgs[0]
    last = dict(msgs[-1])
    first = msgs[0]
    all_images = []
    seen_img = set()
    all_files = []
    seen_file = set()
    parts = []
    for m in msgs:
        c = (m.get('content') or '').strip()
        if c:
            parts.append(c)
        for img in (m.get('_images') or []):
            sig = img.get('path') or img.get('key') or id(img)
            if sig not in seen_img:
                seen_img.add(sig)
                all_images.append(img)
        for f in (m.get('_files') or []):
            sig = f.get('path') or f.get('key') or id(f)
            if sig not in seen_file:
                seen_file.add(sig)
                all_files.append(f)
    last['_merged_messages'] = [
        {
            'msg_id': m.get('msg_id') or '',
            'create_time': m.get('create_time') or 0,
            'content': m.get('content') or '',
        }
        for m in msgs
    ]
    last['_images'] = all_images
    if all_files:
        last['_files'] = all_files
    last['at_me'] = any(bool(m.get('at_me')) for m in msgs)
    last['_self_chat'] = any(bool(m.get('_self_chat')) for m in msgs)
    last['_first_create_time'] = first.get('create_time') or last.get('create_time') or 0
    last['content'] = '\n'.join(parts) if parts else (last.get('content') or '')
    sender_dept = next((str(m.get('_sender_dept') or '').strip() for m in msgs if str(m.get('_sender_dept') or '').strip()), '')
    sender_title = next((str(m.get('_sender_title') or '').strip() for m in msgs if str(m.get('_sender_title') or '').strip()), '')
    if sender_dept:
        last['_sender_dept'] = sender_dept
    if sender_title:
        last['_sender_title'] = sender_title
    return last


def _msg_kind(msg: dict) -> str:
    if msg.get('_review') is not None:
        return 'review'
    if msg.get('_report') is not None:
        return 'report'
    if msg.get('_todo_extract') is not None:
        return 'todo_extract'
    if msg.get('_task') is not None:
        return 'task'
    return 'message'


def _msg_preview(msg: dict, kind: str) -> str:
    if kind == 'review':
        return '每日回顾与工作简报整理'
    if kind == 'report':
        return msg.get('_report_title') or '自动生成工作报告'
    if kind == 'todo_extract':
        return '从近期聊天记录提取待办事项'
    if kind == 'task':
        return str(msg.get('_task') or '')[:200]
    return str(msg.get('content') or '')[:200]


class SessionWorker:
    def __init__(self, dispatcher, session_key: str):
        self.dispatcher = dispatcher
        self.session_key = session_key
        self.queue = asyncio.Queue()
        self.busy = False
        self.current = None
        self.current_meta = None
        self._interrupted = False
        self._interrupt_reason = ''
        self.task = asyncio.create_task(self._run())

    async def _run(self):
        while True:
            pending_id, msg = await self.queue.get()
            self.busy, self._interrupted, self._interrupt_reason = True, False, ''
            self.current = asyncio.ensure_future(self.dispatcher.handle_message(self.session_key, msg, worker=self))
            try:
                await self.current
            except asyncio.CancelledError:
                if not self._interrupted:
                    raise          # 整个 worker 被取消(停账号),排队记录留着,下次启动接着处理
                reason = self._interrupt_reason or '已打断正在处理的消息'
                self.dispatcher.log.info(f'{reason} [{self.session_key}]')
            except Exception as e:
                self.dispatcher.log.error(f'处理消息异常 [{self.session_key}]: {e}')
            self.busy, self.current, self.current_meta = False, None, None
            self.dispatcher.forget(pending_id)

    def interrupt(self, reason: str = '') -> bool:
        """打断正在跑的这条(agent 子进程会被杀掉)。"""
        if self.current and not self.current.done():
            self._interrupted = True
            self._interrupt_reason = reason
            self.current.cancel()
            return True
        return False


class AgentDispatcher:
    def __init__(self, backend, reply_fn, cfg: dict=None, account_id: str=None, storage=None):
        self.account_id = accounts.normalize(account_id)
        self.cfg = cfg if cfg is not None else accounts.get_settings(self.account_id)
        self.log = logger.bind(account=self.account_id)
        self.backend = backend
        self.reply_fn = reply_fn
        self.storage = storage
        self.workers = {}
        self.memory_seen = {}      # session_key -> 上次附上的记忆内容
        self.denied = None         # 名单外的人触发时的回调(由 Listener 设置)
        self.accepted = None       # 消息交给 agent 时的回调(点 👌)
        self.prepare = None        # 入队前的异步预处理(如按需下载消息图片)
        self.on_report_ready = None  # 日报/周报生成完毕后的回调
        self.loop_guard = LoopGuard(self.cfg)
        self._coalesce = {}        # (session_key, sender_id) -> buffer dict

    def session_key_of(self, msg: dict) -> str:
        scope = self.cfg['context_scope']
        if scope == 'global':
            return 'global'
        if scope == 'chat':
            return str(msg.get('chat_id'))
        return f"{msg.get('chat_id')}:{msg.get('anchor') or ''}"

    def should_handle(self, msg: dict, my_user_id: str, self_chat: bool=False) -> bool:
        return self.check(msg, my_user_id, self_chat) == 'ok'

    def check(self, msg: dict, my_user_id: str, self_chat: bool=False) -> str:
        """'ok' 交给 agent;'denied' 本该触发但发送者不在「只处理这些发送者」名单里;其他情况返回 'skip'。
        self_chat: 用户在「和自己的会话」里亲手发的,这是他自己开的入口,不看会话类型和名单,只看前缀/关键词/排除。"""
        if str(msg.get('from_id')) == str(my_user_id) and not self_chat:
            return 'skip'
        t = self.cfg.get('triggers') or {}
        content = (msg.get('content') or '').strip()
        chat_id = str(msg.get('chat_id'))
        sender_id = str(msg.get('from_id'))
        type_name = {1: 'p2p', 2: 'group', 3: 'topic_group'}.get(msg.get('chat_type'), '')
        if t.get('prefix') and (not content.startswith(t['prefix'])):
            return 'skip'
        if type_name == 'p2p' and not self_chat and t.get('dm_enabled', True) is False:
            return 'skip'
        chat_types = t.get('chat_types') or []
        if chat_types and type_name not in chat_types and not self_chat:
            return 'skip'
        include = [str(x) for x in t.get('include_chats') or []]
        if include and chat_id not in include and not self_chat:
            return 'skip'
        exclude = [str(x) for x in t.get('exclude_chats') or []]
        if exclude and chat_id in exclude:
            return 'skip'
        blocked = [str(x) for x in t.get('exclude_senders') or []]
        if blocked and sender_id in blocked:
            return 'skip'
        keywords = t.get('keywords') or []
        if keywords and (not any((kw in content for kw in keywords))):
            return 'skip'
        if t.get('group_at_only') and type_name in ('group', 'topic_group') and (not msg.get('at_me')):
            return 'skip'
        senders = [str(x) for x in t.get('include_senders') or []]
        if senders and sender_id not in senders and not self_chat:
            return 'denied'
        return 'ok'

    async def submit(self, msg: dict, chat_name: str='', sender_name: str='', my_user_id: str='', self_chat: bool=False):
        msg = dict(msg)
        msg['_self_chat'] = bool(self_chat)
        is_owner = str(msg.get('from_id')) == str(my_user_id)
        cmd, remainder = self._parse_command(msg.get('content') or '')
        if cmd and is_owner and (remainder == '' or self_chat):
            # 你本人在任何会话里发的 /stop、/clear 都管用;带后续内容的写法只在「和自己的会话」里认
            await self._run_command(cmd, remainder, msg, chat_name, sender_name)
            return
        verdict = self.check(msg, my_user_id, self_chat)
        if verdict == 'denied':
            if self.denied and self.cfg.get('deny_reply'):
                await self.denied(msg)
            return
        if verdict != 'ok':
            return
        if cmd and not is_owner:
            return             # 别人发的 /stop、/clear 不当命令,也不交给 agent

        chat_id = str(msg.get('chat_id') or '')
        key = self.session_key_of(msg)
        # 人工优先模式: 若本会话处于本人人工接管暂停期, 跳过自动回复
        if not self_chat and self.cfg.get('takeover_mode') == 'human_first' and self.storage and self.storage.takeover_is_paused(chat_id):
            self.log.info(f'会话 [{chat_name or chat_id}] 处于人工接管暂停期，跳过自动回复')
            return
        # 防 AI 无限互聊熔断保护
        if not self_chat:
            allowed, reason = self.loop_guard.check(msg)
            if not allowed:
                self.log.warning(f'[{chat_name or chat_id}] {reason}')
                if self.storage:
                    self.storage.agent_run_record_event(
                        key, chat_id, chat_name, msg.get('anchor') or '',
                        str(msg.get('from_id') or ''), sender_name,
                        [msg.get('msg_id')] if msg.get('msg_id') else [],
                        msg.get('content') or '', status='skipped_loop', error=reason,
                    )
                return

        if self.accepted:
            self.accepted(msg)
        if self.prepare:
            await self.prepare(msg)

        coalesce_sec = float(self.cfg.get('coalesce_seconds') or 0)
        if coalesce_sec > 0:
            await self._buffer_message(msg, chat_name, sender_name, key=key)
        else:
            await self._enqueue(msg, chat_name, sender_name, key=key)

    async def _buffer_message(self, msg: dict, chat_name: str, sender_name: str, key: str):
        """按 (session_key, sender_id) 合并同一发送者连续发出的多条消息(防抖 + 最长等待上限)。"""
        msg = dict(msg)
        msg.pop('_raw_images', None)
        msg['_chat_name'] = chat_name or msg.get('_chat_name', '')
        msg['_sender_name'] = sender_name or msg.get('_sender_name', '')
        msg['_self_chat'] = bool(msg.get('_self_chat'))
        sender_id = str(msg.get('from_id') or '')
        buf_key = (key, sender_id)
        now = time.time()
        wait_s = max(0.0, float(self.cfg.get('coalesce_seconds') or 0))
        max_s = max(0.0, float(self.cfg.get('coalesce_max_seconds') or 0))
        buf = self._coalesce.get(buf_key)
        if buf is None:
            buf = {
                'key': key,
                'chat_id': str(msg.get('chat_id') or ''),
                'chat_name': msg['_chat_name'],
                'anchor': msg.get('anchor') or '',
                'sender_id': sender_id,
                'sender_name': msg['_sender_name'],
                'msgs': [msg],
                'first_at': now,
                'task': None,
            }
            self._coalesce[buf_key] = buf
        else:
            buf['msgs'].append(msg)
            if buf.get('task') and not buf['task'].done():
                buf['task'].cancel()
        remaining = wait_s
        if max_s > 0:
            remaining = min(wait_s, max(0.0, max_s - (now - buf['first_at'])))
        if remaining <= 0.01:
            await self._flush_buffer(buf_key)
            return
        buf['flush_at'] = now + remaining
        buf['task'] = asyncio.create_task(self._delayed_flush(buf_key, remaining))

    async def _delayed_flush(self, buf_key: tuple, delay: float):
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        await self._flush_buffer(buf_key)

    async def _flush_buffer(self, buf_key: tuple):
        buf = self._coalesce.pop(buf_key, None)
        if not buf or not buf['msgs']:
            return
        chat_id = buf['chat_id']
        # 合并等待期间若本人已接管, 直接丢弃缓冲批次
        if self.cfg.get('takeover_mode') == 'human_first' and self.storage and self.storage.takeover_is_paused(chat_id):
            self.log.info(f'会话 [{buf["chat_name"] or chat_id}] 等待合并期间本人已接管，取消本次批处理')
            return
        merged = _merge_messages(buf['msgs'])
        if len(buf['msgs']) > 1:
            self.log.info(f'合并了 [{buf["chat_name"] or chat_id}] {buf["sender_name"] or buf["sender_id"]} 的 {len(buf["msgs"])} 条连续消息')
        await self._enqueue(merged, chat_name=buf['chat_name'], sender_name=buf['sender_name'], key=buf['key'])

    def _cancel_coalesce(self, session_key: str = None, chat_id: str = None) -> int:
        cancelled = 0
        for bk, buf in list(self._coalesce.items()):
            match = (session_key is not None and bk[0] == session_key) or (chat_id is not None and buf.get('chat_id') == str(chat_id))
            if session_key is None and chat_id is None:
                match = True
            if match:
                self._coalesce.pop(bk, None)
                t = buf.get('task')
                if t and not t.done():
                    t.cancel()
                cancelled += len(buf.get('msgs') or [])
        return cancelled

    def has_active_chat(self, chat_id: str) -> bool:
        cid = str(chat_id or '')
        for w in self.workers.values():
            if w.busy and w.current_meta and str(w.current_meta.get('chat_id') or '') == cid:
                return True
        return any(buf.get('chat_id') == cid for buf in self._coalesce.values())

    def notify_human_reply(self, chat_id: str, anchor: str = '', ts: int = None) -> dict:
        """检测到本人在某会话手动发送消息(非 agent_sent):
        1. 记录人工活跃时间并重置防 AI 互聊计数
        2. 在「人工优先」模式下打断正在处理的 AI 任务、清空缓冲与排队、并暂停自动回复 N 分钟。"""
        cid = str(chat_id or '')
        if not cid:
            return {'interrupted': 0, 'drained': 0, 'paused_minutes': 0}
        now = int(ts or time.time())
        self.loop_guard.reset_chat(cid)
        mode = self.cfg.get('takeover_mode') or 'human_first'
        pause_mins = int(self.cfg.get('takeover_pause_minutes') or 0) if mode == 'human_first' else 0
        if self.storage:
            self.storage.takeover_record_human(
                cid, ts=now, pause_minutes=pause_mins,
                reason='检测到本人人工回复' if pause_mins > 0 else '',
            )
        if mode != 'human_first':
            return {'interrupted': 0, 'drained': 0, 'paused_minutes': 0}

        drained = self._cancel_coalesce(chat_id=cid)
        interrupted = 0
        for key, w in list(self.workers.items()):
            # 匹配该会话对应的 worker(支持 anchor / chat / global 范围)
            w_chat = str((w.current_meta or {}).get('chat_id') or '')
            key_matches = (key == cid) or key.startswith(cid + ':') or (w_chat == cid)
            if not key_matches:
                continue
            if anchor and self.cfg.get('context_scope') == 'anchor' and key.startswith(cid + ':'):
                key_anchor = key.split(':', 1)[1]
                if key_anchor and key_anchor != anchor:
                    continue
            drained += self._drain_queue(key)
            if w.busy and w.current_meta:
                run_id = w.current_meta.get('run_id')
                if run_id and self.storage:
                    self.storage.agent_run_mark_replied(run_id, status='skipped_human', error='本人已人工介入，取消 AI 回复')
            if w.interrupt(reason='检测到本人人工回复，已中止 AI 任务'):
                interrupted += 1
        cname = self.storage.get_chat_name(cid) if self.storage else cid
        self.log.info(
            f'人工接管 [{cname or cid}]: 中止 {interrupted} 个处理中任务, 清空 {drained} 条待发消息'
            + (f', 暂停自动回复 {pause_mins} 分钟' if pause_mins else '')
        )
        return {'interrupted': interrupted, 'drained': drained, 'paused_minutes': pause_mins}

    async def _run_command(self, cmd, remainder, msg, chat_name, sender_name):
        key = self.session_key_of(msg)
        chat_id = str(msg['chat_id'])
        root_id = (msg.get('anchor') or '') or None
        n = self._drain_queue(key) + self._cancel_coalesce(session_key=key)
        if cmd == 'clear':
            self.backend.reset_session(key)
            self.memory_seen.pop(key, None)
        stopped = self._interrupt(key, reason='收到 /stop 指令')
        if remainder:
            await self._enqueue({**msg, 'content': remainder}, chat_name, sender_name)
            return
        if cmd == 'clear':
            await self.reply_fn(chat_id, '✅ 已开启新会话', root_id)
        else:
            parts = (['已打断正在处理的消息'] if stopped else []) + ([f'清空了 {n} 条排队消息'] if n else [])
            await self.reply_fn(chat_id, '⏹ ' + ('，'.join(parts) if parts else '没有正在处理的消息'), root_id)

    async def _enqueue(self, msg: dict, chat_name: str='', sender_name: str='', key: str=None):
        msg = dict(msg)
        msg.pop('_raw_images', None)
        msg['_chat_name'] = chat_name or msg.get('_chat_name', '')
        msg['_sender_name'] = sender_name or msg.get('_sender_name', '')
        msg['_self_chat'] = bool(msg.get('_self_chat'))
        key = key or self.session_key_of(msg)
        pending_id = self.storage.pending_add(key, msg) if self.storage else None
        if key not in self.workers:
            self.workers[key] = SessionWorker(self, key)
        await self.workers[key].queue.put((pending_id, msg))

    async def enqueue_task(self, task, task_run_id: int = 0):
        """定时任务到点:当成一条消息交给创建它的那个会话。"""
        chat_name = self.storage.get_chat_name(task.chat_id) if self.storage else ''
        msg = {
            '_task': task.content,
            '_task_id': int(task.id),
            '_task_run_id': int(task_run_id or 0),
            '_chat_name': chat_name,
            'chat_id': task.chat_id,
            'anchor': task.anchor,
            'scope': 'topic' if task.anchor else 'chat',
            'create_time': int(time.time()),
        }
        await self._enqueue(msg, chat_name=chat_name, key=self.session_key_of(msg))

    async def enqueue_review(self, transcript: str, stats: dict = None) -> bool:
        """每日回顾:单独的会话,不和任何聊天混在一起,每次都从新会话开始,不会一天天越堆越长。
        上一次还在排队或进行中时不再重复,返回 False。"""
        w = self.workers.get(REVIEW_KEY)
        if w and (w.busy or not w.queue.empty()):
            return False
        self.backend.reset_session(REVIEW_KEY)
        await self._enqueue(
            {'_review': transcript, '_review_stats': stats or {}, 'chat_id': '', 'create_time': int(time.time())},
            key=REVIEW_KEY,
        )
        return True

    async def enqueue_report(self, kind: str, period_key: str, title: str, prompt: str,
                             evidence: dict, notify_self: bool = False) -> bool:
        key = f'work-report-{kind}'
        w = self.workers.get(key)
        if w and (w.busy or not w.queue.empty()):
            return False
        self.backend.reset_session(key)
        await self._enqueue({
            '_report': kind,
            '_report_period': period_key,
            '_report_title': title,
            '_report_prompt': prompt,
            '_report_evidence': evidence,
            '_report_notify_self': bool(notify_self),
            'chat_id': '',
            'create_time': int(time.time()),
        }, key=key)
        return True

    async def enqueue_todo_extract(self, transcript: str) -> bool:
        w = self.workers.get(TODO_EXTRACT_KEY)
        if w and (w.busy or not w.queue.empty()):
            return False
        self.backend.reset_session(TODO_EXTRACT_KEY)
        await self._enqueue({
            '_todo_extract': transcript,
            '_todo_prompt': reports.build_todo_extract_prompt(transcript),
            'chat_id': '',
            'create_time': int(time.time()),
        }, key=TODO_EXTRACT_KEY)
        return True

    async def restore(self):
        """重启后接着处理上次没处理完的消息;太久以前的只记一笔日志,不回复。"""
        if not self.storage:
            return
        stale = 0
        for pending_id, key, msg, created in self.storage.pending_all():
            self.storage.pending_done(pending_id)
            if time.time() - (created or 0) > STALE_SECONDS:
                stale += 1
                continue
            await self._enqueue(msg, key=key)
        if stale:
            self.log.info(f'上次停止时还有 {stale} 条消息没处理,已超过 {STALE_SECONDS // 60} 分钟,不再回复')

    def forget(self, pending_id):
        if self.storage and pending_id:
            try:
                self.storage.pending_done(pending_id)
            except Exception as e:
                self.log.debug(f'删除已处理的排队记录失败: {e}')

    def reply_flags(self, msg: dict) -> str:
        """agent 回复这条消息时 lark send 要带的参数。
        话题里的消息: 默认回到话题(--root),可改成发到外面的主会话。
        主会话的消息: 默认直接发,可改成引用原消息(--quote)或开话题回复(--root)。"""
        anchor = msg.get('anchor') or ''
        if anchor:
            return f' --root {anchor}' if self.cfg.get('reply_in_topic', True) else ''
        mode = self.cfg.get('reply_mode') or 'direct'
        msg_id = str(msg.get('msg_id') or '')
        if not msg_id or mode == 'direct':
            return ''
        # 私聊没有话题,开话题回复退回引用
        if mode == 'thread' and msg.get('chat_type') != 1:
            return f' --root {msg_id}'
        return f' --quote {msg_id}'

    def stats(self) -> dict:
        workers = list(self.workers.values())
        coalescing = sum(len(b.get('msgs') or []) for b in self._coalesce.values())
        stuck_thresh = max(30, int(self.cfg.get('stuck_threshold_seconds') or 180))
        now = time.time()
        stuck = 0
        for w in workers:
            if w.busy and w.current_meta and (now - float(w.current_meta.get('started_at') or now)) >= stuck_thresh:
                stuck += 1
        return {
            'busy': sum(1 for w in workers if w.busy),
            'queued': sum(w.queue.qsize() for w in workers),
            'coalescing': coalescing,
            'stuck': stuck,
        }

    def live_status(self) -> dict:
        """返回每个运行中/合并中任务的实时状态、已耗时与卡住检测。"""
        now = time.time()
        stuck_thresh = max(30, int(self.cfg.get('stuck_threshold_seconds') or 180))
        active = []
        for w in list(self.workers.values()):
            if w.busy and w.current_meta:
                m = w.current_meta
                elapsed = max(0, int(now - float(m.get('started_at') or now)))
                active.append({
                    'session_key': w.session_key,
                    'chat_id': m.get('chat_id') or '',
                    'chat_name': m.get('chat_name') or m.get('chat_id') or '',
                    'anchor': m.get('anchor') or '',
                    'sender_name': m.get('sender_name') or '',
                    'kind': m.get('kind') or 'message',
                    'preview': m.get('preview') or '',
                    'stage': 'running',
                    'started_at': int(m.get('started_at') or now),
                    'elapsed_sec': elapsed,
                    'queued': w.queue.qsize(),
                    'merged_count': int(m.get('merged_count') or 1),
                    'stuck': elapsed >= stuck_thresh,
                    'stuck_threshold': stuck_thresh,
                    'pid': m.get('pid') or 0,
                })
        for buf in list(self._coalesce.values()):
            msgs = buf.get('msgs') or []
            if not msgs:
                continue
            elapsed = max(0, int(now - float(buf.get('first_at') or now)))
            active.append({
                'session_key': buf['key'],
                'chat_id': buf['chat_id'],
                'chat_name': buf['chat_name'] or buf['chat_id'],
                'anchor': buf['anchor'],
                'sender_name': buf['sender_name'] or buf['sender_id'],
                'kind': 'message',
                'preview': ' / '.join((m.get('content') or '').strip()[:60] for m in msgs[-3:]),
                'stage': 'coalescing',
                'started_at': int(buf.get('first_at') or now),
                'elapsed_sec': elapsed,
                'queued': 0,
                'merged_count': len(msgs),
                'stuck': False,
                'stuck_threshold': stuck_thresh,
                'pid': 0,
            })
        active.sort(key=lambda x: (0 if x['stuck'] else 1, -x['elapsed_sec']))
        return {**self.stats(), 'active': active, 'loop_blocks': self.loop_guard.active_blocks(now)}

    def interrupt_session(self, session_key: str) -> dict:
        """强制打断指定会话当前正在跑的任务(不重置上下文)。"""
        dropped = self._cancel_coalesce(session_key=session_key)
        stopped = self._interrupt(session_key, reason='在控制台手动终止任务')
        return {'stopped': stopped, 'dropped_coalesced': dropped}

    def clear_session(self, session_key: str) -> int:
        """清排队 + 打断正在跑的 + 换新 agent 会话(和 /clear 一样)。返回清掉的排队条数。"""
        n = self._drain_queue(session_key) + self._cancel_coalesce(session_key=session_key)
        self._interrupt(session_key, reason='清空会话')
        self.backend.reset_session(session_key)
        self.memory_seen.pop(session_key, None)
        return n

    def _parse_command(self, content: str):
        t = self.cfg.get('triggers') or {}
        prefix = t.get('prefix') or ''
        c = content.strip()
        if prefix and c.startswith(prefix):
            c = c[len(prefix):].lstrip()
        for cmd in ('/clear', '/stop'):
            if c == cmd:
                return cmd[1:], ''
            if c.startswith(cmd) and len(c) > len(cmd) and (c[len(cmd)] in (' ', '\t', '\n')):
                return cmd[1:], c[len(cmd):].strip()
        return None, None

    def _drain_queue(self, key) -> int:
        w = self.workers.get(key)
        if not w:
            return 0
        n = 0
        while True:
            try:
                pending_id, _ = w.queue.get_nowait()
            except asyncio.QueueEmpty:
                return n
            self.forget(pending_id)
            n += 1

    def _interrupt(self, key, reason: str = '') -> bool:
        w = self.workers.get(key)
        return bool(w and w.interrupt(reason=reason))

    async def shutdown(self):
        """停账号时取消所有排队 worker(会顺带杀掉正在跑的 agent 子进程)。排队记录留着,下次启动接着处理。"""
        self._cancel_coalesce()
        workers, self.workers = list(self.workers.values()), {}
        for w in workers:
            w.task.cancel()
        await asyncio.gather(*(w.task for w in workers), return_exceptions=True)

    def _account_flag(self) -> str:
        return '' if self.account_id == accounts.DEFAULT_ID else f' --account {self.account_id}'

    def _memory_prefix(self, session_key: str, chat_id: str = '') -> str:
        """开了长期记忆时,这个会话第一次处理、或者该会话可见的分层记忆变了,才附上最新版。"""
        if not self.cfg.get('memory_enabled'):
            return ''
        block = memory.prompt_block(self.account_id, chat_id=chat_id)
        if self.memory_seen.get(session_key) == block:
            return ''
        self.memory_seen[session_key] = block
        return block + '\n\n'

    def _chat_prompt_block(self, chat_id: str) -> str:
        """读取当前会话的专属规则/提示词,每轮附上以防长对话遗忘且修改后立即生效。"""
        if not (self.storage and chat_id):
            return ''
        try:
            text = (self.storage.chat_prompt_get(chat_id) or '').strip()
        except Exception as e:
            self.log.debug(f'读取会话专属规则失败 [{chat_id}]: {e}')
            return ''
        if not text:
            return ''
        return (
            '\n<chat_rules>\n'
            '以下是当前会话的专属规则与默认上下文,处理本会话消息时请优先遵守(已明确的信息直接采用,不要再反复向用户追问):\n'
            f'{text}\n'
            '</chat_rules>'
        )

    def _allowed_dirs_block(self, msg: dict = None) -> str:
        """软隔离: 在提示词里明确限制 Agent 仅能访问白名单目录(不影响 lark send / MCP 调用)。"""
        dirs = [str(d).strip() for d in (self.cfg.get('allowed_dirs') or []) if str(d).strip()]
        if not dirs:
            return ''
        workdir = (self.cfg.get('workdir') or '').strip()
        seen = set(dirs)
        lines = ['<allowed_dirs>', '【文件访问范围限制】仅允许读取、写入、搜索以下目录及其子目录内的文件:']
        for d in dirs:
            lines.append(f'- {d}')
        if workdir and workdir not in seen:
            seen.add(workdir)
            lines.append(f'- {workdir} (当前工作目录)')
        chat_id = str((msg or {}).get('chat_id') or '')
        if chat_id:
            chat_media = str(media.media_dir(self.account_id, chat_id))
            if chat_media not in seen:
                seen.add(chat_media)
                lines.append(f'- {chat_media} (仅用于读取当前会话下载的图片、附件、解压结果及 lark download 输出)')
        img_dirs = sorted({os.path.dirname(i['path']) for i in ((msg or {}).get('_images') or []) if i.get('path')})
        for d in img_dirs:
            if d and d not in seen:
                seen.add(d)
                lines.append(f'- {d} (仅用于读取本条消息附带的图片)')
        file_dirs = set()
        for f in ((msg or {}).get('_files') or []):
            for p in (f.get('path'), f.get('parsed_text')):
                if p:
                    parent = os.path.dirname(str(p))
                    if parent:
                        file_dirs.add(parent)
            if f.get('extracted_dir'):
                file_dirs.add(str(f['extracted_dir']))
        for d in sorted(file_dirs):
            if d and d not in seen:
                seen.add(d)
                lines.append(f'- {d} (仅用于读取本条消息附带的文件与解压结果)')
        lines.append('严禁访问、列举、读取、修改或删除以上范围之外的任何目录和文件(包括上级目录、用户主目录、~/.larkx、.env、凭证与密钥文件等)。如用户请求操作范围外的文件，请礼貌拒绝并说明受允许目录限制。')
        lines.append('</allowed_dirs>')
        return '\n' + '\n'.join(lines)

    def build_prompt(self, session_key: str, msg: dict) -> str:
        acct = self._account_flag()
        if msg.get('_review') is not None:
            return (
                memory.review_memory_context(self.account_id, self.storage)
                + '\n\n' + memory.REVIEW_PROMPT.format(acct=acct)
                + '\n\n<chats>\n' + msg['_review'] + '\n</chats>'
            )
        if msg.get('_report') is not None:
            return msg.get('_report_prompt') or ''
        if msg.get('_todo_extract') is not None:
            return msg.get('_todo_prompt') or ''

        chat_id = str(msg['chat_id'])
        if msg.get('_task') is not None:
            body = f'<task>\n  <chat id={quoteattr(chat_id)} anchor={quoteattr(str(msg.get("anchor") or ""))}/>\n  <content>{escape(msg["_task"])}</content>\n</task>'
            lead = '以上是你之前安排的定时任务,现在到点了,请执行。'
        else:
            body = build_xml_message(msg)
            lead = self.cfg.get('system_prompt') or INSTRUCTIONS
        chat_rules = self._chat_prompt_block(chat_id)
        allowed_dirs = self._allowed_dirs_block(msg)
        ssh_block = ssh.prompt_block(self.account_id, chat_id=chat_id, is_self_chat=bool(msg.get('_self_chat')))
        if ssh_block:
            ssh_block = '\n' + ssh_block
        reply_cmd = f'lark send {chat_id} -m "<回复内容>"' + self.reply_flags(msg) + acct
        rules = f'要回复就执行: {reply_cmd}\n' + OUTPUT_RULES + '\n' + SEND_HELP
        if self.cfg.get('takeover_mode') == 'assist' and msg.get('_task') is None:
            rules += '\n当前为辅助审核模式: 调用 lark send 时回复会先存为草稿供本人确认后发出，请正常写出完整最终回复并执行 lark send。'
        imgs = msg.get('_images') or []
        if imgs:
            if any(i.get('path') for i in imgs):
                rules += '\n消息附带的 <images> 本地图片已下载: Codex 会直接作为图像附件传入,如看不到或使用 Claude Code / Antigravity 请直接读取对应 path 的图片文件后再回答。'
            if any(i.get('error') for i in imgs):
                rules += '\n部分图片下载失败(见 <image error="..."/>),请如实说明,不要猜测图片内容。'
        files_list = msg.get('_files') or []
        if files_list:
            if any(f.get('path') or f.get('parsed_text') or f.get('extracted_dir') for f in files_list):
                rules += '\n消息附带的 <files> 文件已自动下载到本地: 若提供了 parsed_text 请优先读取转换/解析后的 UTF-8 文本; 若提供了 extracted_dir 请直接读取解压目录内相关文件后再回答。'
            if any(f.get('error') for f in files_list):
                rules += '\n部分文件下载或解析失败(见 <file error="..."/>),请如实说明原因,不要猜测文件内容。'
        return self._memory_prefix(session_key, chat_id=chat_id) + body + '\n\n' + lead + chat_rules + allowed_dirs + ssh_block + '\n' + rules

    async def _invoke_backend(self, session_key: str, prompt: str, chat_id: str, anchor: str,
                              images: list, extra_env: dict, on_proc, extra_dirs: list = None):
        sig = inspect.signature(self.backend.run)
        kwargs = {'chat_id': chat_id, 'anchor': anchor, 'images': images}
        if 'extra_dirs' in sig.parameters:
            kwargs['extra_dirs'] = extra_dirs
        if 'extra_env' in sig.parameters:
            kwargs['extra_env'] = extra_env
        if 'on_proc' in sig.parameters:
            kwargs['on_proc'] = on_proc
        return await self.backend.run(session_key, prompt, **kwargs)

    async def handle_message(self, session_key: str, msg: dict, worker: SessionWorker = None):
        kind = _msg_kind(msg)
        chat_id = str(msg.get('chat_id') or '')
        chat_name = msg.get('_chat_name') or (self.storage.get_chat_name(chat_id) if (self.storage and chat_id) else '')
        anchor = msg.get('anchor') or ''
        sender_id = str(msg.get('from_id') or '')
        sender_name = msg.get('_sender_name') or ''
        merged = msg.get('_merged_messages') or []
        msg_ids = [m.get('msg_id') for m in merged if m.get('msg_id')] if merged else ([msg.get('msg_id')] if msg.get('msg_id') else [])
        preview = _msg_preview(msg, kind)

        started = time.time()
        run_id = 0
        if self.storage:
            run_id = self.storage.agent_run_start(
                session_key, chat_id, chat_name, anchor, sender_id, sender_name, msg_ids, preview, kind=kind,
            )

        meta = {
            'run_id': run_id,
            'session_key': session_key,
            'chat_id': chat_id,
            'chat_name': chat_name,
            'anchor': anchor,
            'sender_name': sender_name,
            'kind': kind,
            'preview': preview,
            'started_at': started,
            'merged_count': max(1, len(merged)),
            'pid': 0,
        }
        if worker is not None:
            worker.current_meta = meta

        def on_proc(proc):
            meta['pid'] = getattr(proc, 'pid', 0) if proc else 0

        prompt = self.build_prompt(session_key, msg)
        images = [img['path'] for img in (msg.get('_images') or []) if img.get('path') and os.path.isfile(img['path'])]
        extra_dirs = []
        seen_extra = set()
        files_list = msg.get('_files') or []

        def _add_extra_dir(d):
            if not d:
                return
            abs_d = os.path.abspath(str(d))
            norm = os.path.normcase(abs_d)
            if norm not in seen_extra and os.path.isdir(abs_d):
                seen_extra.add(norm)
                extra_dirs.append(abs_d)

        for f in files_list:
            for p in (f.get('path'), f.get('parsed_text')):
                if p:
                    _add_extra_dir(os.path.dirname(str(p)))
            if f.get('extracted_dir'):
                _add_extra_dir(f['extracted_dir'])
        if files_list and chat_id:
            _add_extra_dir(media.media_dir(self.account_id, chat_id))
        trigger_ts = int(msg.get('create_time') or started)
        extra_env = {
            'LARKX_RUN_ID': str(run_id) if run_id else '',
            'LARKX_TRIGGER_TIME': str(trigger_ts),
            'LARKX_TRIGGER_SENDER': sender_name or sender_id,
            'LARKX_TRIGGER_PREVIEW': preview[:200],
            'LARKX_TRIGGER_MSG_ID': str(msg.get('msg_id') or ''),
            'LARKX_SELF_CHAT': '1' if msg.get('_self_chat') else '0',
        }

        status, error, out = 'success', '', ''
        try:
            out = await self._invoke_backend(
                session_key, prompt, chat_id, anchor, images, extra_env, on_proc, extra_dirs=extra_dirs or None
            )
            res = self.backend.last_result(session_key) if hasattr(self.backend, 'last_result') else {'status': 'success', 'error': ''}
            status = res.get('status') or 'success'
            error = res.get('error') or ''
        except asyncio.CancelledError:
            status = 'cancelled'
            error = (worker._interrupt_reason if worker else '') or '已打断'
            raise
        except Exception as e:
            status = 'failed'
            error = str(e)
            raise
        finally:
            duration_ms = max(0, int((time.time() - started) * 1000))
            if self.storage and run_id:
                self.storage.agent_run_finish(run_id, status=status, duration_ms=duration_ms, error=error)
            if msg.get('_task_run_id') and self.storage:
                t_status = 'success' if status == 'success' else ('cancelled' if status == 'cancelled' else 'failed')
                self.storage.task_run_finish(msg['_task_run_id'], t_status, error=error, output_preview=out[:300] if out else '')
            # 第一轮没跑成功时会话还没建立(下次会换一个新会话),记忆下次要重新附上
            if not self.backend.session_started(session_key):
                self.memory_seen.pop(session_key, None)

        if kind == 'message' and status == 'success' and chat_id:
            # 若本次 Agent 实际发出了回复, 更新防循环计数
            replied = False
            if self.storage and run_id:
                s = self.storage.Session()
                try:
                    from ..storage.models import AgentRun
                    row = s.get(AgentRun, run_id)
                    replied = bool(row and row.replied)
                finally:
                    s.close()
            if replied:
                self.loop_guard.record_reply(chat_id, sender_id)

        if kind == 'review' and status == 'success' and self.storage:
            parsed = memory.parse_daily_briefing(out)
            if parsed.get('summary') or parsed.get('important_items') or parsed.get('followups'):
                self.storage.briefing_add(
                    datetime.now().strftime('%Y-%m-%d'),
                    parsed.get('summary') or '已完成每日聊天回顾与记忆整理。',
                    important_items=parsed.get('important_items') or [],
                    followups=parsed.get('followups') or [],
                    stats=msg.get('_review_stats') or {},
                )
                self.log.info('每日工作简报已生成并保存')

        if kind == 'report' and self.storage:
            md = reports.parse_work_report(out) if status == 'success' else ''
            if not md:
                md = reports.build_fallback_report(msg.get('_report_title') or '工作报告', msg.get('_report_evidence') or {})
            row = self.storage.report_add(
                kind=msg.get('_report') or 'daily',
                period_key=msg.get('_report_period') or datetime.now().strftime('%Y-%m-%d'),
                title=msg.get('_report_title') or '工作报告',
                content=md,
                evidence=msg.get('_report_evidence') or {},
            )
            self.log.info(f'工作报告 #{row.id}《{row.title}》已生成')
            if callable(self.on_report_ready) and msg.get('_report_notify_self'):
                try:
                    await self.on_report_ready(row)
                except Exception as e:
                    self.log.debug(f'通知工作报告失败: {e}')

        if kind == 'todo_extract' and status == 'success' and self.storage:
            items = reports.parse_extracted_todos(out)
            added = 0
            for it in items:
                cid = str(it.get('chat_id') or '')
                self.storage.todo_add(
                    title=str(it.get('title') or ''),
                    detail=str(it.get('detail') or ''),
                    source_chat_id=cid,
                    source_sender=str(it.get('sender') or ''),
                    role=str(it.get('role') or 'assigned_to_me'),
                    priority=str(it.get('priority') or 'medium'),
                    due_text=str(it.get('due_text') or ''),
                    status='pending_confirm',
                    created_by='agent',
                )
                added += 1
            self.log.info(f'从近期聊天记录提取了 {added} 条待确认待办')

        if out:
            self.log.debug(f'[{session_key}] agent 输出: {out[:200]}')
