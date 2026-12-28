import json
import time
from datetime import datetime
from sqlalchemy import and_, create_engine, desc, exists, func, inspect, or_, text
from sqlalchemy.orm import aliased, sessionmaker
from .. import accounts
from ..config import load_config
from .models import (
    AgentRun, AgentSent, AgentSession, Base, Chat, ChatPrompt, ChatTakeover,
    DailyBriefing, Message, MissedDismissal, PendingMessage, ReplyDraft,
    SendFailure, SshApproval, SshAuditLog, Task, TaskRun, TodoItem, WorkReport,
)


def _json_default(o):
    # 内联缩略图等原始字节对入库无用,转成字符串会撑爆长度上限、截断出非法 JSON
    if isinstance(o, (bytes, bytearray)):
        return f'<{len(o)} bytes>'
    return str(o)


def _without_echo_twins(q):
    """旧版 lark send 用本地 id 落库,WS 回显又插了一条,同一条消息存了两份。
    没有 position 的那份是多余的:只在读取时滤掉,不动用户数据。没有孪生的(监听没开时发的)照常显示。"""
    twin = aliased(Message)
    has_twin = exists().where(and_(twin.chat_id == Message.chat_id, twin.sender_id == Message.sender_id, twin.content == Message.content,
                                   twin.position > 0, func.abs(twin.create_time - Message.create_time) <= 60))
    return q.filter(or_(Message.position > 0, ~has_twin))


class Storage:
    def __init__(self, url: str=None, account_id: str=None):
        account_id = accounts.normalize(account_id)
        if url:
            self.url = url
        elif account_id == accounts.DEFAULT_ID:
            # 默认账号沿用 LARKX_STORAGE_URL(可切 MySQL);其它账号各用自己目录下的 SQLite
            self.url = load_config()['storage_url']
        else:
            accounts.home_of(account_id).mkdir(parents=True, exist_ok=True)
            self.url = f'sqlite:///{accounts.db_path(account_id)}'
        self.engine = create_engine(self.url, pool_pre_ping=True)
        Base.metadata.create_all(self.engine)
        self._ensure_migrations()
        self.Session = sessionmaker(bind=self.engine)

    def _ensure_migrations(self):
        """对已有旧版数据库平滑补齐新增列,避免升级后查询报错。"""
        insp = inspect(self.engine)
        if not insp.has_table('tasks'):
            return
        cols = {c['name'] for c in insp.get_columns('tasks')}
        additions = [
            ('last_run_at', 'BIGINT DEFAULT 0'),
            ('last_status', "VARCHAR(16) DEFAULT ''"),
            ('last_error', "TEXT DEFAULT ''"),
            ('last_duration_ms', 'INTEGER DEFAULT 0'),
            ('run_count', 'INTEGER DEFAULT 0'),
        ]
        missing = [(name, ddl) for name, ddl in additions if name not in cols]
        if not missing:
            return
        with self.engine.begin() as conn:
            for name, ddl in missing:
                conn.execute(text(f'ALTER TABLE tasks ADD COLUMN {name} {ddl}'))

    def close(self):
        self.engine.dispose()

    def save_sent(self, msg_id: str, chat_id: str, text: str, user_id: str, root_id: str=None, msg_type: int=4, msg_type_name: str='TEXT') -> bool:
        """发送成功后用服务端 id 落库,监听收到回显时会补全这条而不是再插一条。"""
        return self.save_message({'msg_id': msg_id, 'chat_id': chat_id, 'chat_type': 0, 'scope': 'topic' if root_id else 'chat', 'anchor': root_id or '', 'from_id': user_id, 'msg_type': msg_type, 'msg_type_name': msg_type_name, 'content': text, 'create_time': int(datetime.now().timestamp())}, sender_name='我', direction='out')

    def message_exists(self, msg_id: str, chat_id: str) -> bool:
        s = self.Session()
        try:
            return s.query(Message.id).filter_by(msg_id=str(msg_id), chat_id=str(chat_id)).first() is not None
        finally:
            s.close()

    def oldest_position(self, chat_id: str) -> int:
        s = self.Session()
        try:
            return s.query(func.min(Message.position)).filter(Message.chat_id == str(chat_id), Message.position > 0).scalar() or 0
        finally:
            s.close()

    def save_message(self, msg: dict, sender_name='', chat_name='', direction='in') -> bool:
        s = self.Session()
        try:
            fields = dict(msg_id=str(msg['msg_id']), chat_id=str(msg['chat_id']), chat_name=chat_name or '', chat_type=msg.get('chat_type', 0), scope=msg.get('scope', 'chat'), anchor=msg.get('anchor', '') or '', root_id=msg.get('root_id', '') or '', parent_id=msg.get('parent_id', '') or '', sender_id=str(msg.get('from_id') or ''), sender_name=sender_name or '', msg_type=msg.get('msg_type', 0), msg_type_name=msg.get('msg_type_name', ''), content=msg.get('content', '') or '', content_data=json.dumps(msg.get('content_data'), ensure_ascii=False, default=_json_default)[:20000] if msg.get('content_data') is not None else '', position=msg.get('position') or 0, create_time=msg.get('create_time') or 0, direction=direction)
            row = s.query(Message).filter_by(msg_id=fields['msg_id'], chat_id=fields['chat_id']).first()
            if row:
                # lark send 先落的记录没有 position;WS 回显到达时用回显补全,并视作首次入库
                if row.position or not fields['position']:
                    return False
                for k, v in fields.items():
                    setattr(row, k, v)
            else:
                row = Message(**fields)
                s.add(row)
            self._touch_chat(s, row)
            s.commit()
            return True
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def _touch_chat(self, s, row: Message):
        chat = s.query(Chat).filter_by(chat_id=row.chat_id).first()
        if not chat:
            chat = Chat(chat_id=row.chat_id, chat_type=row.chat_type)
            s.add(chat)
        if row.chat_type and not chat.chat_type:
            chat.chat_type = row.chat_type
        if row.chat_name and (not chat.name):
            chat.name = row.chat_name
        if row.position and row.position > (chat.last_position or 0):
            chat.last_position = row.position
        chat.updated_at = datetime.now()

    def update_chat_name(self, chat_id: str, name: str, chat_type: int=0):
        s = self.Session()
        try:
            chat = s.query(Chat).filter_by(chat_id=str(chat_id)).first()
            if not chat:
                chat = Chat(chat_id=str(chat_id), chat_type=chat_type)
                s.add(chat)
            if chat_type and not chat.chat_type:
                chat.chat_type = chat_type
            chat.name = name
            s.commit()
        finally:
            s.close()

    def list_chats(self, limit=50):
        s = self.Session()
        try:
            return s.query(Chat).order_by(desc(Chat.updated_at)).limit(limit).all()
        finally:
            s.close()

    def get_messages(self, chat_id: str, anchor: str=None, limit=50, before_ts: int=None):
        s = self.Session()
        try:
            q = s.query(Message).filter(Message.chat_id == str(chat_id))
            if anchor is not None:
                q = q.filter(Message.anchor == anchor)
            if before_ts:
                q = q.filter(Message.create_time < before_ts)
            rows = q.order_by(desc(Message.create_time)).limit(limit).all()
            rows.reverse()
            return rows
        finally:
            s.close()

    def daily_counts(self, days=7, now=None):
        """最近 days 天(含今天)每天的收/发消息数。按本地日期分桶,在 Python 里做以兼容 SQLite/MySQL。"""
        from datetime import timedelta
        today = datetime.fromtimestamp(now).date() if now else datetime.now().date()
        start = today - timedelta(days=days - 1)
        cutoff = int(datetime.combine(start, datetime.min.time()).timestamp())
        buckets = {start + timedelta(days=i): {'in': 0, 'out': 0} for i in range(days)}
        s = self.Session()
        try:
            for ts, direction in _without_echo_twins(s.query(Message.create_time, Message.direction)).filter(Message.create_time >= cutoff).all():
                d = datetime.fromtimestamp(ts).date()
                if d in buckets and direction in ('in', 'out'):
                    buckets[d][direction] += 1
        finally:
            s.close()
        return [{'date': d.strftime('%m-%d'), **v} for d, v in buckets.items()]

    def chat_summaries(self, limit=200, me: str=''):
        """会话列表: 每个会话的名称/类型/消息数/最后一条消息/对方 id,按最后消息时间倒序。"""
        s = self.Session()
        try:
            latest = (_without_echo_twins(s.query(Message.chat_id, func.max(Message.create_time).label('t'), func.count(Message.id).label('n')))
                      .group_by(Message.chat_id).subquery())
            rows = (_without_echo_twins(s.query(Message, latest.c.n)
                    .join(latest, (Message.chat_id == latest.c.chat_id) & (Message.create_time == latest.c.t)))
                    .order_by(desc(Message.create_time), desc(Message.id)).all())
            peers = dict(s.query(Message.chat_id, func.max(Message.sender_id))
                         .filter(Message.sender_id != str(me), Message.sender_id != '').group_by(Message.chat_id).all())
            names = {c.chat_id: (c.name, c.chat_type) for c in s.query(Chat).all()}
            out, seen = [], set()
            for m, n in rows:
                if m.chat_id in seen:      # 同一秒的多条只取最新一条
                    continue
                seen.add(m.chat_id)
                name, ctype = names.get(m.chat_id, ('', 0))
                out.append({'chat_id': m.chat_id, 'name': name or m.chat_name or '', 'chat_type': ctype or m.chat_type,
                            'count': n, 'last_time': m.create_time, 'last_sender': m.sender_name or m.sender_id,
                            'last_direction': m.direction, 'last_content': (m.content or '')[:80],
                            'peer_id': peers.get(m.chat_id, '')})
                if len(out) >= limit:
                    break
            return out
        finally:
            s.close()

    def topic_summaries(self, chat_id: str):
        """某会话下的话题(anchor 非空)及各自消息数、最近时间。"""
        s = self.Session()
        try:
            rows = (s.query(Message.anchor, func.count(Message.id), func.max(Message.create_time))
                    .filter(Message.chat_id == str(chat_id), Message.anchor != '')
                    .group_by(Message.anchor).all())
            out = []
            for anchor, n, last in rows:
                first = (s.query(Message).filter(Message.chat_id == str(chat_id), Message.anchor == anchor)
                         .order_by(Message.create_time, Message.id).first())
                out.append({'anchor': anchor, 'count': n, 'last_time': last, 'title': (first.content or '')[:40] if first else ''})
            out.sort(key=lambda t: t['last_time'] or 0, reverse=True)
            return out
        finally:
            s.close()

    def recent_messages(self, limit=30):
        s = self.Session()
        try:
            return _without_echo_twins(s.query(Message)).order_by(desc(Message.create_time), desc(Message.id)).limit(limit).all()
        finally:
            s.close()

    def message_counts(self) -> dict:
        s = self.Session()
        try:
            rows = _without_echo_twins(s.query(Message.direction, func.count(Message.id))).group_by(Message.direction).all()
            return {d: n for d, n in rows}
        finally:
            s.close()

    def chat_page(self, chat_id: str, anchor: str=None, before: tuple=None, limit=50):
        """倒序翻页取一页消息(返回按时间正序)。before 是上一页最老那条的 (create_time, id):
        回填的历史主键比新消息大,不能按主键排;带上主键是为了同一秒的消息不漏页。"""
        s = self.Session()
        try:
            q = _without_echo_twins(s.query(Message)).filter(Message.chat_id == str(chat_id))
            if anchor is not None:
                q = q.filter(Message.anchor == anchor)
            if before:
                q = q.filter(or_(Message.create_time < before[0], and_(Message.create_time == before[0], Message.id < before[1])))
            rows = q.order_by(desc(Message.create_time), desc(Message.id)).limit(limit + 1).all()
            has_more = len(rows) > limit
            rows = rows[:limit]
            rows.reverse()
            return rows, has_more
        finally:
            s.close()

    def get_chat_name(self, chat_id: str) -> str:
        s = self.Session()
        try:
            chat = s.query(Chat).filter_by(chat_id=str(chat_id)).first()
            return chat.name if chat else ''
        finally:
            s.close()

    def session_get(self, session_key: str):
        s = self.Session()
        try:
            return s.query(AgentSession).filter_by(session_key=session_key).first()
        finally:
            s.close()

    def session_upsert(self, session_key: str, chat_id: str, anchor: str, agent_session_id: str, started: bool):
        s = self.Session()
        try:
            row = s.query(AgentSession).filter_by(session_key=session_key).first()
            if not row:
                row = AgentSession(session_key=session_key, chat_id=chat_id, anchor=anchor or '')
                s.add(row)
            row.agent_session_id = agent_session_id
            row.started = 1 if started else 0
            s.commit()
        finally:
            s.close()

    def session_touch(self, session_key: str):
        s = self.Session()
        try:
            row = s.query(AgentSession).filter_by(session_key=session_key).first()
            if row:
                row.msg_count = (row.msg_count or 0) + 1
                row.last_active = datetime.now()
                s.commit()
        finally:
            s.close()

    def list_sessions(self, limit=50):
        s = self.Session()
        try:
            return s.query(AgentSession).order_by(desc(AgentSession.last_active)).limit(limit).all()
        finally:
            s.close()

    # ---- 交给 agent 还没处理完的消息 ----
    def pending_add(self, session_key: str, payload: dict) -> int:
        s = self.Session()
        try:
            row = PendingMessage(session_key=session_key, payload=json.dumps(payload, ensure_ascii=False, default=_json_default),
                                 created_at=int(datetime.now().timestamp()))
            s.add(row)
            s.commit()
            return row.id
        finally:
            s.close()

    def pending_done(self, pending_id: int):
        s = self.Session()
        try:
            s.query(PendingMessage).filter(PendingMessage.id == pending_id).delete()
            s.commit()
        finally:
            s.close()

    def pending_clear(self, session_key: str = None):
        s = self.Session()
        try:
            q = s.query(PendingMessage)
            if session_key is not None:
                q = q.filter(PendingMessage.session_key == session_key)
            q.delete()
            s.commit()
        finally:
            s.close()

    def pending_all(self) -> list:
        """[(id, session_key, payload, created_at)],按先后顺序。"""
        s = self.Session()
        try:
            rows = s.query(PendingMessage).order_by(PendingMessage.id).all()
            return [(r.id, r.session_key, json.loads(r.payload), r.created_at) for r in rows]
        finally:
            s.close()

    # ---- 定时任务 ----
    def task_add(self, chat_id: str, anchor: str, kind: str, content: str, run_at: int = 0, daily_at: str = '', created_by: str = 'user') -> int:
        s = self.Session()
        try:
            row = Task(chat_id=str(chat_id), anchor=anchor or '', kind=kind, run_at=int(run_at), daily_at=daily_at, content=content, created_by=created_by)
            s.add(row)
            s.commit()
            return row.id
        finally:
            s.close()

    def task_list(self) -> list:
        s = self.Session()
        try:
            return s.query(Task).order_by(Task.run_at, Task.id).all()
        finally:
            s.close()

    def task_remove(self, task_id: int) -> bool:
        s = self.Session()
        try:
            n = s.query(Task).filter(Task.id == int(task_id)).delete()
            s.commit()
            return n > 0
        finally:
            s.close()

    def task_reschedule(self, task_id: int, run_at: int):
        s = self.Session()
        try:
            s.query(Task).filter(Task.id == int(task_id)).update({'run_at': int(run_at)})
            s.commit()
        finally:
            s.close()

    def sender_names(self, user_ids) -> dict:
        """这些人在本地消息里出现过的名字 {user_id: name}。"""
        user_ids = [str(u) for u in user_ids]
        if not user_ids:
            return {}
        s = self.Session()
        try:
            rows = (s.query(Message.sender_id, Message.sender_name)
                    .filter(Message.sender_id.in_(user_ids), Message.sender_name != '', Message.sender_name != '我').all())
            return {uid: name for uid, name in rows}
        finally:
            s.close()

    def mark_recalled(self, msg_id: str):
        """撤回后本地也标一下,聊天记录里不再显示原文。"""
        s = self.Session()
        try:
            s.query(Message).filter(Message.msg_id == str(msg_id)).update({'content': '[已撤回]'})
            s.commit()
        finally:
            s.close()

    # ---- agent 发出的消息 ----
    def mark_agent_sent(self, msg_id: str, chat_id: str):
        s = self.Session()
        try:
            if not s.get(AgentSent, str(msg_id)):
                s.add(AgentSent(msg_id=str(msg_id), chat_id=str(chat_id)))
                s.commit()
        finally:
            s.close()

    def agent_sent_ids(self, msg_ids) -> set:
        msg_ids = [str(m) for m in msg_ids if m]
        if not msg_ids:
            return set()
        s = self.Session()
        try:
            return {r.msg_id for r in s.query(AgentSent.msg_id).filter(AgentSent.msg_id.in_(msg_ids)).all()}
        finally:
            s.close()

    # ---- 补收 ----
    def catchup_range(self, chat_id: str, before_ts: int) -> tuple:
        """补收用: (起点, 起点之后本地已有的 position 集合)。起点是 before_ts 之前本地最后一条消息的 position,没有就是 0。
        只按 before_ts 之前的消息定起点: 长连接后来推到的新消息不会把中间漏掉的那段跳过去。"""
        s = self.Session()
        try:
            base = (s.query(func.max(Message.position))
                    .filter(Message.chat_id == str(chat_id), Message.position > 0, Message.create_time < int(before_ts)).scalar() or 0)
            have = {p for (p,) in s.query(Message.position).filter(Message.chat_id == str(chat_id), Message.position > base)}
            return base, have
        finally:
            s.close()

    def latest_message_time(self) -> int:
        s = self.Session()
        try:
            return int(s.query(func.max(Message.create_time)).filter(Message.position > 0).scalar() or 0)
        finally:
            s.close()

    def last_out_content(self, chat_id: str) -> str:
        """这个会话里最近一条我发出的消息内容。"""
        s = self.Session()
        try:
            row = (s.query(Message.content).filter(Message.chat_id == str(chat_id), Message.direction == 'out')
                   .order_by(desc(Message.create_time), desc(Message.id)).first())
            return (row[0] or '').strip() if row else ''
        finally:
            s.close()

    # ---- 会话专属规则 / 提示词 ----
    def chat_prompt_get(self, chat_id: str) -> str:
        s = self.Session()
        try:
            row = s.get(ChatPrompt, str(chat_id))
            return (row.prompt or '') if row else ''
        finally:
            s.close()

    def chat_prompt_set(self, chat_id: str, prompt: str) -> str:
        chat_id = str(chat_id)
        text = (prompt or '').strip()
        s = self.Session()
        try:
            row = s.get(ChatPrompt, chat_id)
            if not text:
                if row:
                    s.delete(row)
                    s.commit()
                return ''
            if row:
                row.prompt = text
                row.updated_at = datetime.now()
            else:
                s.add(ChatPrompt(chat_id=chat_id, prompt=text))
            s.commit()
            return text
        finally:
            s.close()

    def chat_prompts_map(self) -> dict:
        s = self.Session()
        try:
            return {r.chat_id: r.prompt for r in s.query(ChatPrompt).all() if (r.prompt or '').strip()}
        finally:
            s.close()

    def messages_since(self, since_ts: int, limit: int = 500) -> list:
        """since_ts 之后的消息(按时间正序,最多 limit 条,取最新的那些)。每日回顾用。"""
        s = self.Session()
        try:
            rows = (_without_echo_twins(s.query(Message)).filter(Message.create_time >= int(since_ts))
                    .order_by(desc(Message.create_time), desc(Message.id)).limit(limit).all())
            rows.reverse()
            return rows
        finally:
            s.close()

    def messages_in_range(self, start_ts: int, end_ts: int, limit: int = 800) -> list:
        """[start_ts, end_ts] 范围内的消息(按时间正序,最多 limit 条)。日报/周报统计用。"""
        s = self.Session()
        try:
            rows = (_without_echo_twins(s.query(Message))
                    .filter(Message.create_time >= int(start_ts), Message.create_time <= int(end_ts))
                    .order_by(desc(Message.create_time), desc(Message.id)).limit(limit).all())
            rows.reverse()
            return rows
        finally:
            s.close()

    # ---- 定时任务执行历史 ----
    def task_run_start(self, task) -> int:
        now = int(time.time())
        s = self.Session()
        try:
            chat_name = ''
            chat = s.get(Chat, str(task.chat_id))
            if chat:
                chat_name = chat.name or ''
            run = TaskRun(
                task_id=int(task.id), chat_id=str(task.chat_id), chat_name=chat_name,
                anchor=task.anchor or '', kind=task.kind, content=task.content,
                status='running', started_at=now,
            )
            s.add(run)
            trow = s.get(Task, int(task.id))
            if trow:
                trow.last_run_at = now
                trow.last_status = 'running'
                trow.last_error = ''
                trow.run_count = (trow.run_count or 0) + 1
            s.commit()
            return run.id
        finally:
            s.close()

    def task_run_finish(self, run_id: int, status: str, error: str = '', output_preview: str = ''):
        if not run_id:
            return
        now = int(time.time())
        s = self.Session()
        try:
            run = s.get(TaskRun, int(run_id))
            if not run:
                return
            run.status = status
            run.finished_at = now
            run.duration_ms = max(0, (now - (run.started_at or now)) * 1000)
            run.error = (error or '')[:1000]
            run.output_preview = (output_preview or '')[:500]
            trow = s.get(Task, int(run.task_id)) if run.task_id else None
            if trow:
                trow.last_status = status
                trow.last_error = run.error
                trow.last_duration_ms = run.duration_ms
            s.commit()
        finally:
            s.close()

    def task_run_record_expired(self, task):
        now = int(time.time())
        s = self.Session()
        try:
            chat = s.get(Chat, str(task.chat_id))
            s.add(TaskRun(
                task_id=int(task.id), chat_id=str(task.chat_id), chat_name=(chat.name if chat else '') or '',
                anchor=task.anchor or '', kind=task.kind, content=task.content,
                status='expired', started_at=now, finished_at=now, duration_ms=0,
                error='一次性任务已过期超过 1 小时，已跳过执行',
            ))
            s.commit()
        finally:
            s.close()

    def task_runs_list(self, task_id: int = None, limit: int = 50) -> list:
        s = self.Session()
        try:
            q = s.query(TaskRun)
            if task_id is not None:
                q = q.filter(TaskRun.task_id == int(task_id))
            return q.order_by(desc(TaskRun.started_at), desc(TaskRun.id)).limit(limit).all()
        finally:
            s.close()

    # ---- Agent 执行记录 ----
    def agent_run_start(self, session_key: str, chat_id: str, chat_name: str, anchor: str,
                        sender_id: str, sender_name: str, msg_ids: list, content_preview: str,
                        kind: str = 'message') -> int:
        now = int(time.time())
        s = self.Session()
        try:
            row = AgentRun(
                session_key=session_key, chat_id=str(chat_id or ''), chat_name=(chat_name or '')[:256],
                anchor=anchor or '', sender_id=str(sender_id or ''), sender_name=(sender_name or '')[:256],
                msg_ids=json.dumps([str(m) for m in (msg_ids or []) if m], ensure_ascii=False),
                content_preview=(content_preview or '')[:400], kind=kind,
                status='running', started_at=now,
            )
            s.add(row)
            s.commit()
            return row.id
        finally:
            s.close()

    def agent_run_record_event(self, session_key: str, chat_id: str, chat_name: str, anchor: str,
                               sender_id: str, sender_name: str, msg_ids: list, content_preview: str,
                               status: str, error: str = '', kind: str = 'message') -> int:
        now = int(time.time())
        s = self.Session()
        try:
            row = AgentRun(
                session_key=session_key, chat_id=str(chat_id or ''), chat_name=(chat_name or '')[:256],
                anchor=anchor or '', sender_id=str(sender_id or ''), sender_name=(sender_name or '')[:256],
                msg_ids=json.dumps([str(m) for m in (msg_ids or []) if m], ensure_ascii=False),
                content_preview=(content_preview or '')[:400], kind=kind,
                status=status, started_at=now, finished_at=now, duration_ms=0,
                error=(error or '')[:1000],
            )
            s.add(row)
            s.commit()
            return row.id
        finally:
            s.close()

    def agent_run_finish(self, run_id: int, status: str, duration_ms: int = 0, error: str = ''):
        if not run_id:
            return
        now = int(time.time())
        s = self.Session()
        try:
            row = s.get(AgentRun, int(run_id))
            if not row:
                return
            # 若发送阶段已标记为 draft / skipped_human, 且本次运行正常结束, 保留更精确的终态
            if not (row.status in ('draft', 'skipped_human') and status == 'success'):
                row.status = status
            row.finished_at = now
            row.duration_ms = int(duration_ms) if duration_ms >= 0 else max(0, (now - (row.started_at or now)) * 1000)
            if error:
                row.error = (error or '')[:1000]
            s.commit()
        finally:
            s.close()

    def agent_run_mark_replied(self, run_id: int, failed: bool = False, error: str = '', status: str = ''):
        if not run_id:
            return
        s = self.Session()
        try:
            row = s.get(AgentRun, int(run_id))
            if not row:
                return
            if failed:
                row.reply_failed = 1
                if error:
                    row.error = (error or '')[:1000]
            else:
                row.replied = 1
            if status:
                row.status = status
            s.commit()
        finally:
            s.close()

    def agent_run_stats(self, since_ts: int) -> dict:
        s = self.Session()
        try:
            rows = s.query(AgentRun).filter(AgentRun.started_at >= int(since_ts)).all()
            durations = [r.duration_ms for r in rows if r.duration_ms and r.finished_at and r.status in ('success', 'draft')]
            avg_ms = int(sum(durations) / len(durations)) if durations else 0
            p95_ms = 0
            if durations:
                sd = sorted(durations)
                p95_ms = sd[min(len(sd) - 1, int(len(sd) * 0.95))]
            failed = sum(1 for r in rows if r.status in ('failed', 'timeout') or r.reply_failed)
            skipped_human = sum(1 for r in rows if r.status == 'skipped_human')
            skipped_loop = sum(1 for r in rows if r.status == 'skipped_loop')
            return {
                'total': len(rows),
                'avg_duration_ms': avg_ms,
                'p95_duration_ms': p95_ms,
                'failed': failed,
                'skipped_human': skipped_human,
                'skipped_loop': skipped_loop,
            }
        finally:
            s.close()

    def agent_runs_recent(self, limit: int = 30) -> list:
        s = self.Session()
        try:
            return s.query(AgentRun).order_by(desc(AgentRun.started_at), desc(AgentRun.id)).limit(limit).all()
        finally:
            s.close()

    # ---- 发送失败记录 ----
    def send_failure_add(self, chat_id: str, error: str, content_preview: str = '', anchor: str = '', source: str = 'agent') -> int:
        now = int(time.time())
        s = self.Session()
        try:
            chat = s.get(Chat, str(chat_id)) if chat_id else None
            row = SendFailure(
                chat_id=str(chat_id or ''), chat_name=(chat.name if chat else '') or '',
                anchor=anchor or '', source=source,
                content_preview=(content_preview or '')[:300], error=(error or '')[:1000],
                created_at=now,
            )
            s.add(row)
            s.commit()
            return row.id
        finally:
            s.close()

    def send_failures_list(self, since_ts: int = 0, limit: int = 30) -> list:
        s = self.Session()
        try:
            q = s.query(SendFailure)
            if since_ts:
                q = q.filter(SendFailure.created_at >= int(since_ts))
            return q.order_by(desc(SendFailure.created_at), desc(SendFailure.id)).limit(limit).all()
        finally:
            s.close()

    def send_failure_remove(self, failure_id: int) -> bool:
        s = self.Session()
        try:
            n = s.query(SendFailure).filter(SendFailure.id == int(failure_id)).delete()
            s.commit()
            return n > 0
        finally:
            s.close()

    # ---- 回复草稿 (辅助审核模式) ----
    def draft_add(self, chat_id: str, content: str, anchor: str = '', quote_id: str = '',
                  markdown: bool = True, mentions: list = None, trigger_sender: str = '',
                  trigger_preview: str = '') -> int:
        now = int(time.time())
        s = self.Session()
        try:
            chat = s.get(Chat, str(chat_id))
            row = ReplyDraft(
                chat_id=str(chat_id), chat_name=(chat.name if chat else '') or '',
                anchor=anchor or '', quote_id=quote_id or '',
                markdown=1 if markdown else 0,
                mentions_json=json.dumps(mentions or [], ensure_ascii=False),
                content=content or '', trigger_sender=(trigger_sender or '')[:256],
                trigger_preview=(trigger_preview or '')[:400],
                status='pending', created_at=now, updated_at=now,
            )
            s.add(row)
            s.commit()
            return row.id
        finally:
            s.close()

    def draft_get(self, draft_id: int):
        s = self.Session()
        try:
            return s.get(ReplyDraft, int(draft_id))
        finally:
            s.close()

    def draft_list(self, status: str = 'pending', chat_id: str = None, limit: int = 50) -> list:
        s = self.Session()
        try:
            q = s.query(ReplyDraft)
            if status:
                q = q.filter(ReplyDraft.status == status)
            if chat_id:
                q = q.filter(ReplyDraft.chat_id == str(chat_id))
            return q.order_by(desc(ReplyDraft.created_at), desc(ReplyDraft.id)).limit(limit).all()
        finally:
            s.close()

    def draft_update(self, draft_id: int, content: str):
        s = self.Session()
        try:
            row = s.get(ReplyDraft, int(draft_id))
            if not row:
                return None
            row.content = content
            row.updated_at = int(time.time())
            s.commit()
            s.refresh(row)
            return row
        finally:
            s.close()

    def draft_mark_sent(self, draft_id: int, msg_id: str):
        s = self.Session()
        try:
            row = s.get(ReplyDraft, int(draft_id))
            if row:
                row.status = 'sent'
                row.sent_msg_id = str(msg_id or '')
                row.updated_at = int(time.time())
                s.commit()
        finally:
            s.close()

    def draft_discard(self, draft_id: int) -> bool:
        s = self.Session()
        try:
            row = s.get(ReplyDraft, int(draft_id))
            if not row:
                return False
            row.status = 'discarded'
            row.updated_at = int(time.time())
            s.commit()
            return True
        finally:
            s.close()

    def draft_pending_count(self) -> int:
        s = self.Session()
        try:
            return int(s.query(func.count(ReplyDraft.id)).filter(ReplyDraft.status == 'pending').scalar() or 0)
        finally:
            s.close()

    # ---- 人工接管状态与回复前人工介入检测 ----
    def takeover_record_human(self, chat_id: str, ts: int = None, pause_minutes: int = 0, reason: str = '') -> dict:
        now = int(ts or time.time())
        paused_until = now + int(pause_minutes) * 60 if pause_minutes > 0 else 0
        s = self.Session()
        try:
            row = s.get(ChatTakeover, str(chat_id))
            if not row:
                row = ChatTakeover(chat_id=str(chat_id))
                s.add(row)
            row.last_human_at = max(row.last_human_at or 0, now)
            if paused_until > (row.paused_until or 0):
                row.paused_until = paused_until
            if reason:
                row.reason = reason[:256]
            row.updated_at = now
            s.commit()
            return {'chat_id': row.chat_id, 'paused_until': row.paused_until, 'last_human_at': row.last_human_at, 'reason': row.reason}
        finally:
            s.close()

    def takeover_set_pause(self, chat_id: str, pause_minutes: int, reason: str = '手动暂停') -> dict:
        now = int(time.time())
        paused_until = now + max(0, int(pause_minutes)) * 60 if pause_minutes > 0 else 0
        s = self.Session()
        try:
            row = s.get(ChatTakeover, str(chat_id))
            if not row:
                row = ChatTakeover(chat_id=str(chat_id))
                s.add(row)
            row.paused_until = paused_until
            row.reason = reason[:256] if paused_until else ''
            row.updated_at = now
            s.commit()
            return {'chat_id': row.chat_id, 'paused_until': row.paused_until, 'last_human_at': row.last_human_at, 'reason': row.reason}
        finally:
            s.close()

    def takeover_get(self, chat_id: str) -> dict:
        now = int(time.time())
        s = self.Session()
        try:
            row = s.get(ChatTakeover, str(chat_id))
            if not row:
                return {'chat_id': str(chat_id), 'paused': False, 'paused_until': 0, 'remaining_sec': 0, 'last_human_at': 0, 'reason': ''}
            rem = max(0, int((row.paused_until or 0) - now))
            return {
                'chat_id': row.chat_id, 'paused': rem > 0, 'paused_until': int(row.paused_until or 0),
                'remaining_sec': rem, 'last_human_at': int(row.last_human_at or 0), 'reason': row.reason or '',
            }
        finally:
            s.close()

    def takeover_is_paused(self, chat_id: str, now: int = None) -> bool:
        now = int(now or time.time())
        s = self.Session()
        try:
            row = s.get(ChatTakeover, str(chat_id))
            return bool(row and row.paused_until and row.paused_until > now)
        finally:
            s.close()

    def takeover_active_map(self, now: int = None) -> dict:
        now = int(now or time.time())
        s = self.Session()
        try:
            rows = s.query(ChatTakeover).filter(ChatTakeover.paused_until > now).all()
            return {r.chat_id: {'paused_until': int(r.paused_until), 'remaining_sec': int(r.paused_until - now), 'reason': r.reason or ''} for r in rows}
        finally:
            s.close()

    def has_human_reply_after(self, chat_id: str, after_ts: int, anchor: str = None) -> bool:
        """检查在 after_ts 之后本人是否已在该会话人工发送消息(非 agent_sent)。"""
        if not chat_id or not after_ts:
            return False
        s = self.Session()
        try:
            row = s.get(ChatTakeover, str(chat_id))
            if row and (row.last_human_at or 0) > int(after_ts):
                return True
            q = (s.query(Message.msg_id)
                 .filter(Message.chat_id == str(chat_id), Message.direction == 'out', Message.create_time > int(after_ts)))
            if anchor:
                q = q.filter(or_(Message.anchor == anchor, Message.anchor == ''))
            out_ids = [r[0] for r in q.all()]
            if not out_ids:
                return False
            agent_ids = {r[0] for r in s.query(AgentSent.msg_id).filter(AgentSent.msg_id.in_(out_ids)).all()}
            return any(mid not in agent_ids for mid in out_ids)
        finally:
            s.close()

    # ---- 智能待办中心 ----
    def todo_add(self, title: str, detail: str = '', source_chat_id: str = '', source_chat_name: str = '',
                 source_msg_id: str = '', source_anchor: str = '', source_sender: str = '',
                 role: str = 'assigned_to_me', priority: str = 'medium', due_text: str = '',
                 due_at: int = 0, status: str = 'open', created_by: str = 'user') -> TodoItem:
        now = int(time.time())
        s = self.Session()
        try:
            if source_chat_id and not source_chat_name:
                chat = s.get(Chat, str(source_chat_id))
                if chat:
                    source_chat_name = chat.name or ''
            # 防止同标题重复提取(仅对未完成项查重)
            clean_title = (title or '').strip()[:256]
            if created_by != 'user' and clean_title:
                dup = (s.query(TodoItem)
                       .filter(TodoItem.title == clean_title, TodoItem.source_chat_id == str(source_chat_id or ''),
                               TodoItem.status.in_(['pending_confirm', 'open', 'snoozed'])).first())
                if dup:
                    return dup
            row = TodoItem(
                title=clean_title, detail=(detail or '').strip()[:4000],
                source_chat_id=str(source_chat_id or ''), source_chat_name=(source_chat_name or '')[:256],
                source_msg_id=str(source_msg_id or ''), source_anchor=source_anchor or '',
                source_sender=(source_sender or '')[:256],
                role=role if role in ('assigned_to_me', 'my_commitment', 'follow_up') else 'assigned_to_me',
                priority=priority if priority in ('high', 'medium', 'low') else 'medium',
                due_text=(due_text or '')[:64], due_at=int(due_at or 0),
                status=status if status in ('pending_confirm', 'open', 'snoozed', 'done', 'ignored') else 'open',
                reminded=0, created_by=created_by, created_at=now, updated_at=now,
            )
            s.add(row)
            s.commit()
            s.refresh(row)
            return row
        finally:
            s.close()

    def todo_get(self, todo_id: int):
        s = self.Session()
        try:
            return s.get(TodoItem, int(todo_id))
        finally:
            s.close()

    def todo_list(self, status: str = None, role: str = None, limit: int = 200) -> list:
        s = self.Session()
        try:
            q = s.query(TodoItem)
            if status and status != 'all':
                q = q.filter(TodoItem.status == status)
            if role and role != 'all':
                q = q.filter(TodoItem.role == role)
            return q.order_by(desc(TodoItem.updated_at), desc(TodoItem.id)).limit(limit).all()
        finally:
            s.close()

    def todo_update(self, todo_id: int, **fields):
        now = int(time.time())
        s = self.Session()
        try:
            row = s.get(TodoItem, int(todo_id))
            if not row:
                return None
            allowed = ('title', 'detail', 'role', 'priority', 'due_text', 'due_at', 'status', 'reminded')
            for k, v in fields.items():
                if k in allowed and v is not None:
                    setattr(row, k, v)
            if fields.get('status') == 'done' and not row.completed_at:
                row.completed_at = now
            elif fields.get('status') in ('open', 'pending_confirm', 'snoozed'):
                row.completed_at = 0
            if 'due_at' in fields and fields['due_at']:
                row.reminded = 0
            row.updated_at = now
            s.commit()
            s.refresh(row)
            return row
        finally:
            s.close()

    def todo_delete(self, todo_id: int) -> bool:
        s = self.Session()
        try:
            n = s.query(TodoItem).filter(TodoItem.id == int(todo_id)).delete()
            s.commit()
            return n > 0
        finally:
            s.close()

    def todo_due_unreminded(self, now: int = None) -> list:
        now = int(now or time.time())
        s = self.Session()
        try:
            return (s.query(TodoItem)
                    .filter(TodoItem.status.in_(['open', 'snoozed']), TodoItem.due_at > 0,
                            TodoItem.due_at <= now, TodoItem.reminded == 0)
                    .order_by(TodoItem.due_at).all())
        finally:
            s.close()

    def todo_mark_reminded(self, todo_id: int):
        s = self.Session()
        try:
            row = s.get(TodoItem, int(todo_id))
            if row:
                row.reminded = 1
                if row.status == 'snoozed':
                    row.status = 'open'
                s.commit()
        finally:
            s.close()

    def todo_counts(self) -> dict:
        s = self.Session()
        try:
            rows = s.query(TodoItem.status, func.count(TodoItem.id)).group_by(TodoItem.status).all()
            out = {st: int(n) for st, n in rows}
            now = int(time.time())
            overdue = int(s.query(func.count(TodoItem.id))
                          .filter(TodoItem.status.in_(['open', 'snoozed']), TodoItem.due_at > 0, TodoItem.due_at < now)
                          .scalar() or 0)
            out['overdue'] = overdue
            return out
        finally:
            s.close()

    # ---- 自动工作日报 / 周报 ----
    def report_add(self, kind: str, period_key: str, title: str, content: str, evidence: dict = None) -> WorkReport:
        now = int(time.time())
        s = self.Session()
        try:
            row = WorkReport(
                kind=kind if kind in ('daily', 'weekly') else 'daily',
                period_key=(period_key or '')[:32],
                title=(title or '')[:256],
                content=content or '',
                evidence_json=json.dumps(evidence or {}, ensure_ascii=False, default=_json_default)[:40000],
                status='draft', created_at=now, updated_at=now,
            )
            s.add(row)
            s.commit()
            s.refresh(row)
            return row
        finally:
            s.close()

    def report_get(self, report_id: int):
        s = self.Session()
        try:
            return s.get(WorkReport, int(report_id))
        finally:
            s.close()

    def report_list(self, kind: str = None, limit: int = 30) -> list:
        s = self.Session()
        try:
            q = s.query(WorkReport)
            if kind in ('daily', 'weekly'):
                q = q.filter(WorkReport.kind == kind)
            return q.order_by(desc(WorkReport.created_at), desc(WorkReport.id)).limit(limit).all()
        finally:
            s.close()

    def report_update(self, report_id: int, title: str = None, content: str = None):
        s = self.Session()
        try:
            row = s.get(WorkReport, int(report_id))
            if not row:
                return None
            if title is not None:
                row.title = title[:256]
            if content is not None:
                row.content = content
            row.updated_at = int(time.time())
            s.commit()
            s.refresh(row)
            return row
        finally:
            s.close()

    def report_mark_sent(self, report_id: int, target_chat_id: str, msg_id: str):
        now = int(time.time())
        s = self.Session()
        try:
            row = s.get(WorkReport, int(report_id))
            if row:
                row.status = 'sent'
                row.target_chat_id = str(target_chat_id or '')
                row.sent_msg_id = str(msg_id or '')
                row.sent_at = now
                row.updated_at = now
                s.commit()
        finally:
            s.close()

    def report_delete(self, report_id: int) -> bool:
        s = self.Session()
        try:
            n = s.query(WorkReport).filter(WorkReport.id == int(report_id)).delete()
            s.commit()
            return n > 0
        finally:
            s.close()

    # ---- 每日工作简报 ----
    def briefing_add(self, date_key: str, summary: str, important_items: list = None,
                     followups: list = None, stats: dict = None) -> DailyBriefing:
        now = int(time.time())
        s = self.Session()
        try:
            row = DailyBriefing(
                date_key=(date_key or '')[:16],
                summary=(summary or '').strip()[:8000],
                important_items_json=json.dumps(important_items or [], ensure_ascii=False)[:20000],
                followups_json=json.dumps(followups or [], ensure_ascii=False)[:20000],
                stats_json=json.dumps(stats or {}, ensure_ascii=False)[:8000],
                created_at=now,
            )
            s.add(row)
            s.commit()
            s.refresh(row)
            return row
        finally:
            s.close()

    def briefing_latest(self):
        s = self.Session()
        try:
            return s.query(DailyBriefing).order_by(desc(DailyBriefing.created_at), desc(DailyBriefing.id)).first()
        finally:
            s.close()

    def briefing_list(self, limit: int = 14) -> list:
        s = self.Session()
        try:
            return s.query(DailyBriefing).order_by(desc(DailyBriefing.created_at), desc(DailyBriefing.id)).limit(limit).all()
        finally:
            s.close()

    # ---- 疑似漏回消息检测 ----
    def missed_dismiss(self, msg_id: str, chat_id: str = ''):
        now = int(time.time())
        s = self.Session()
        try:
            if not s.get(MissedDismissal, str(msg_id)):
                s.add(MissedDismissal(msg_id=str(msg_id), chat_id=str(chat_id or ''), dismissed_at=now))
                s.commit()
        finally:
            s.close()

    def suspected_missed_messages(self, since_ts: int, grace_seconds: int = 120,
                                  exclude_chats: list = None, include_chats: list = None,
                                  limit: int = 20) -> list:
        """找出最近 since_ts 以来疑似漏回的消息:
        1) Agent 执行失败/超时/发送失败且后续无我方回复的消息
        2) 私聊里对方发了消息超过 grace_seconds 仍无任何我方后续消息(且未被忽略)
        按会话去重,每个会话取最新一条未回消息。"""
        now = int(time.time())
        cutoff = now - max(0, int(grace_seconds))
        ex = {str(c) for c in (exclude_chats or [])}
        inc = {str(c) for c in (include_chats or [])}
        s = self.Session()
        try:
            dismissed = {r[0] for r in s.query(MissedDismissal.msg_id).all()}
            names = {c.chat_id: c.name for c in s.query(Chat).all()}
            # 每个会话我方最后一条消息的时间
            last_out = dict(
                _without_echo_twins(s.query(Message.chat_id, func.max(Message.create_time)))
                .filter(Message.direction == 'out')
                .group_by(Message.chat_id).all()
            )
            # 1) 执行失败/超时的 run
            failed_chats = {}
            for r in (s.query(AgentRun)
                      .filter(AgentRun.started_at >= int(since_ts), AgentRun.kind == 'message',
                              or_(AgentRun.status.in_(['failed', 'timeout']), AgentRun.reply_failed == 1))
                      .order_by(desc(AgentRun.started_at)).limit(100).all()):
                if not r.chat_id or r.chat_id in failed_chats:
                    continue
                if (last_out.get(r.chat_id) or 0) > (r.started_at or 0):
                    continue
                try:
                    mids = json.loads(r.msg_ids or '[]')
                except Exception:
                    mids = []
                mid = str(mids[-1]) if mids else f'run:{r.id}'
                if mid in dismissed:
                    continue
                failed_chats[r.chat_id] = {
                    'msg_id': mid,
                    'chat_id': r.chat_id,
                    'chat': r.chat_name or names.get(r.chat_id) or r.chat_id,
                    'sender': r.sender_name or r.sender_id or '未知',
                    'content': (r.content_preview or '')[:200],
                    'time': int(r.started_at or 0),
                    'reason': '处理失败' if r.status == 'failed' else ('处理超时' if r.status == 'timeout' else '发送失败'),
                    'error': (r.error or '')[:200],
                }
            # 2) 私聊里对方发言后一直没有回复
            in_rows = (_without_echo_twins(s.query(Message))
                       .filter(Message.direction == 'in', Message.chat_type == 1,
                               Message.create_time >= int(since_ts), Message.create_time <= cutoff)
                       .order_by(desc(Message.create_time), desc(Message.id)).limit(300).all())
            out = list(failed_chats.values())
            seen_chats = set(failed_chats.keys())
            for m in in_rows:
                if m.chat_id in seen_chats or m.msg_id in dismissed:
                    continue
                if m.chat_id in ex or (inc and m.chat_id not in inc):
                    continue
                if (last_out.get(m.chat_id) or 0) >= (m.create_time or 0):
                    seen_chats.add(m.chat_id)
                    continue
                seen_chats.add(m.chat_id)
                out.append({
                    'msg_id': m.msg_id,
                    'chat_id': m.chat_id,
                    'chat': m.chat_name or names.get(m.chat_id) or m.chat_id,
                    'sender': m.sender_name or m.sender_id or '未知',
                    'content': (m.content or '')[:200],
                    'time': int(m.create_time or 0),
                    'reason': '私聊未回复',
                    'error': '',
                })
                if len(out) >= limit:
                    break
            out.sort(key=lambda x: x['time'], reverse=True)
            return out[:limit]
        finally:
            s.close()

    # ---- SSH 变更命令审批队列 ----
    def ssh_approval_add(self, server_id: str, server_name: str, command: str,
                         risk: str = 'medium', reason: str = '', chat_id: str = '',
                         chat_name: str = '', sender: str = '') -> SshApproval:
        now = int(time.time())
        s = self.Session()
        try:
            if chat_id and not chat_name:
                chat = s.get(Chat, str(chat_id))
                if chat:
                    chat_name = chat.name or ''
            row = SshApproval(
                server_id=str(server_id or '')[:48],
                server_name=str(server_name or '')[:128],
                chat_id=str(chat_id or '')[:32],
                chat_name=str(chat_name or '')[:256],
                sender=str(sender or '')[:256],
                command=(command or '')[:4000],
                risk=str(risk or 'medium')[:16],
                reason=(reason or '')[:1000],
                status='pending',
                exit_code=0,
                output_preview='',
                error='',
                created_at=now,
                decided_at=0,
            )
            s.add(row)
            s.commit()
            s.refresh(row)
            return row
        finally:
            s.close()

    def ssh_approval_get(self, approval_id: int):
        s = self.Session()
        try:
            return s.get(SshApproval, int(approval_id))
        finally:
            s.close()

    def ssh_approval_list(self, status: str = None, server_id: str = None, limit: int = 50) -> list:
        s = self.Session()
        try:
            q = s.query(SshApproval)
            if status and status != 'all':
                q = q.filter(SshApproval.status == status)
            if server_id:
                q = q.filter(SshApproval.server_id == str(server_id))
            return q.order_by(desc(SshApproval.created_at), desc(SshApproval.id)).limit(limit).all()
        finally:
            s.close()

    def ssh_approval_update(self, approval_id: int, status: str = None, exit_code: int = None,
                            output_preview: str = None, error: str = None, decided_at: int = None):
        s = self.Session()
        try:
            row = s.get(SshApproval, int(approval_id))
            if not row:
                return None
            if status is not None:
                row.status = str(status)[:16]
                if status in ('approved', 'rejected', 'failed') and decided_at is None:
                    row.decided_at = int(time.time())
            if decided_at is not None:
                row.decided_at = int(decided_at)
            if exit_code is not None:
                row.exit_code = int(exit_code)
            if output_preview is not None:
                row.output_preview = str(output_preview)[:4000]
            if error is not None:
                row.error = str(error)[:1000]
            s.commit()
            s.refresh(row)
            return row
        finally:
            s.close()

    def ssh_approval_pending_count(self) -> int:
        s = self.Session()
        try:
            return int(s.query(func.count(SshApproval.id)).filter(SshApproval.status == 'pending').scalar() or 0)
        finally:
            s.close()

    # ---- SSH 审计日志 ----
    def ssh_audit_add(self, server_id: str, server_name: str, command: str, decision: str,
                      risk: str = 'low', reason: str = '', chat_id: str = '', chat_name: str = '',
                      sender: str = '', source: str = 'agent', exit_code: int = 0,
                      duration_ms: int = 0, output_preview: str = '', error: str = '') -> SshAuditLog:
        now = int(time.time())
        s = self.Session()
        try:
            if chat_id and not chat_name:
                chat = s.get(Chat, str(chat_id))
                if chat:
                    chat_name = chat.name or ''
            row = SshAuditLog(
                server_id=str(server_id or '')[:48],
                server_name=str(server_name or '')[:128],
                chat_id=str(chat_id or '')[:32],
                chat_name=str(chat_name or '')[:256],
                sender=str(sender or '')[:256],
                source=str(source or 'agent')[:16],
                command=(command or '')[:4000],
                decision=str(decision or '')[:24],
                risk=str(risk or 'low')[:16],
                reason=(reason or '')[:1000],
                exit_code=int(exit_code or 0),
                duration_ms=max(0, int(duration_ms or 0)),
                output_preview=(output_preview or '')[:4000],
                error=(error or '')[:1000],
                created_at=now,
            )
            s.add(row)
            s.commit()
            s.refresh(row)
            return row
        finally:
            s.close()

    def ssh_audit_list(self, server_id: str = None, decision: str = None, limit: int = 50) -> list:
        s = self.Session()
        try:
            q = s.query(SshAuditLog)
            if server_id:
                q = q.filter(SshAuditLog.server_id == str(server_id))
            if decision and decision != 'all':
                q = q.filter(SshAuditLog.decision == decision)
            return q.order_by(desc(SshAuditLog.created_at), desc(SshAuditLog.id)).limit(limit).all()
        finally:
            s.close()
