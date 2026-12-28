from datetime import datetime
from sqlalchemy import BigInteger, Column, DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import declarative_base
Base = declarative_base()


class Message(Base):
    __tablename__ = 'messages'
    id = Column(Integer, primary_key=True, autoincrement=True)
    msg_id = Column(String(32), nullable=False)
    chat_id = Column(String(32), nullable=False, index=True)
    chat_name = Column(String(256), default='')
    chat_type = Column(Integer, default=0)
    scope = Column(String(8), default='chat')
    anchor = Column(String(32), default='', index=True)
    root_id = Column(String(32), default='')
    parent_id = Column(String(32), default='')
    sender_id = Column(String(32), default='')
    sender_name = Column(String(256), default='')
    msg_type = Column(Integer, default=0)
    msg_type_name = Column(String(32), default='')
    content = Column(Text, default='')
    content_data = Column(Text, default='')
    position = Column(Integer, default=0)
    create_time = Column(BigInteger, default=0)
    direction = Column(String(4), default='in')
    stored_at = Column(DateTime, default=datetime.now)
    __table_args__ = (UniqueConstraint('msg_id', 'chat_id', name='uq_msg_chat'), Index('ix_chat_anchor_time', 'chat_id', 'anchor', 'create_time'))


class Chat(Base):
    __tablename__ = 'chats'
    chat_id = Column(String(32), primary_key=True)
    name = Column(String(256), default='')
    chat_type = Column(Integer, default=0)
    last_position = Column(Integer, default=0)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class AgentSession(Base):
    __tablename__ = 'agent_sessions'

    session_key = Column(String(80), primary_key=True)
    chat_id = Column(String(32), default='', index=True)
    anchor = Column(String(32), default='')
    agent_session_id = Column(String(64), default='')
    started = Column(Integer, default=0)
    msg_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.now)
    last_active = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class PendingMessage(Base):
    """交给 agent、还没处理完的消息。处理完就删;重启后接着处理。"""
    __tablename__ = 'pending_messages'
    id = Column(Integer, primary_key=True, autoincrement=True)
    session_key = Column(String(80), nullable=False)
    payload = Column(Text, nullable=False)
    created_at = Column(BigInteger, default=0)


class Task(Base):
    """定时任务。once: 到 run_at 执行一次;daily: 每天 daily_at(HH:MM)执行。到点后交给创建它的那个会话的 agent。"""
    __tablename__ = 'tasks'
    id = Column(Integer, primary_key=True, autoincrement=True)
    chat_id = Column(String(32), nullable=False)
    anchor = Column(String(32), default='')
    kind = Column(String(8), nullable=False)
    run_at = Column(BigInteger, default=0)
    daily_at = Column(String(5), default='')
    content = Column(Text, nullable=False)
    created_by = Column(String(8), default='user')
    created_at = Column(DateTime, default=datetime.now)
    last_run_at = Column(BigInteger, default=0)
    last_status = Column(String(16), default='')
    last_error = Column(Text, default='')
    last_duration_ms = Column(Integer, default=0)
    run_count = Column(Integer, default=0)


class TaskRun(Base):
    """定时任务执行历史。"""
    __tablename__ = 'task_runs'
    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, default=0, index=True)
    chat_id = Column(String(32), default='')
    chat_name = Column(String(256), default='')
    anchor = Column(String(32), default='')
    kind = Column(String(8), default='once')
    content = Column(Text, default='')
    status = Column(String(16), default='running')
    started_at = Column(BigInteger, default=0, index=True)
    finished_at = Column(BigInteger, default=0)
    duration_ms = Column(Integer, default=0)
    error = Column(Text, default='')
    output_preview = Column(Text, default='')


class AgentRun(Base):
    """Agent 每次执行的追踪记录: 耗时、结果、是否回复、错误原因。"""
    __tablename__ = 'agent_runs'
    id = Column(Integer, primary_key=True, autoincrement=True)
    session_key = Column(String(80), default='', index=True)
    chat_id = Column(String(32), default='', index=True)
    chat_name = Column(String(256), default='')
    anchor = Column(String(32), default='')
    sender_id = Column(String(32), default='')
    sender_name = Column(String(256), default='')
    msg_ids = Column(Text, default='[]')
    content_preview = Column(Text, default='')
    kind = Column(String(16), default='message')
    status = Column(String(20), default='running', index=True)
    started_at = Column(BigInteger, default=0, index=True)
    finished_at = Column(BigInteger, default=0)
    duration_ms = Column(Integer, default=0)
    replied = Column(Integer, default=0)
    reply_failed = Column(Integer, default=0)
    error = Column(Text, default='')


class SendFailure(Base):
    """消息发送失败记录。"""
    __tablename__ = 'send_failures'
    id = Column(Integer, primary_key=True, autoincrement=True)
    chat_id = Column(String(32), default='', index=True)
    chat_name = Column(String(256), default='')
    anchor = Column(String(32), default='')
    source = Column(String(16), default='agent')
    content_preview = Column(Text, default='')
    error = Column(Text, default='')
    created_at = Column(BigInteger, default=0, index=True)


class ReplyDraft(Base):
    """辅助审核模式下 Agent 生成的回复草稿,等待人工确认后发送。"""
    __tablename__ = 'reply_drafts'
    id = Column(Integer, primary_key=True, autoincrement=True)
    chat_id = Column(String(32), nullable=False, index=True)
    chat_name = Column(String(256), default='')
    anchor = Column(String(32), default='')
    quote_id = Column(String(32), default='')
    markdown = Column(Integer, default=1)
    mentions_json = Column(Text, default='[]')
    content = Column(Text, default='')
    trigger_sender = Column(String(256), default='')
    trigger_preview = Column(Text, default='')
    status = Column(String(16), default='pending', index=True)
    created_at = Column(BigInteger, default=0, index=True)
    updated_at = Column(BigInteger, default=0)
    sent_msg_id = Column(String(32), default='')


class ChatTakeover(Base):
    """会话级人工接管状态: 记录本人最后手工回复时间与暂停自动回复截止时间。"""
    __tablename__ = 'chat_takeovers'
    chat_id = Column(String(32), primary_key=True)
    paused_until = Column(BigInteger, default=0)
    reason = Column(String(256), default='')
    last_human_at = Column(BigInteger, default=0)
    updated_at = Column(BigInteger, default=0)


class TodoItem(Base):
    """智能待办事项: 自动提取或手动创建,关联原始会话与消息。"""
    __tablename__ = 'todos'
    id = Column(Integer, primary_key=True, autoincrement=True)
    title = Column(String(256), nullable=False)
    detail = Column(Text, default='')
    source_chat_id = Column(String(32), default='', index=True)
    source_chat_name = Column(String(256), default='')
    source_msg_id = Column(String(32), default='')
    source_anchor = Column(String(32), default='')
    source_sender = Column(String(256), default='')
    role = Column(String(20), default='assigned_to_me')
    priority = Column(String(12), default='medium')
    due_text = Column(String(64), default='')
    due_at = Column(BigInteger, default=0)
    status = Column(String(20), default='open', index=True)
    reminded = Column(Integer, default=0)
    created_by = Column(String(16), default='user')
    created_at = Column(BigInteger, default=0, index=True)
    updated_at = Column(BigInteger, default=0)
    completed_at = Column(BigInteger, default=0)


class WorkReport(Base):
    """自动生成的工作日报/周报。"""
    __tablename__ = 'work_reports'
    id = Column(Integer, primary_key=True, autoincrement=True)
    kind = Column(String(12), default='daily', index=True)
    period_key = Column(String(32), default='', index=True)
    title = Column(String(256), default='')
    content = Column(Text, default='')
    evidence_json = Column(Text, default='{}')
    status = Column(String(16), default='draft')
    target_chat_id = Column(String(32), default='')
    sent_msg_id = Column(String(32), default='')
    created_at = Column(BigInteger, default=0, index=True)
    updated_at = Column(BigInteger, default=0)
    sent_at = Column(BigInteger, default=0)


class DailyBriefing(Base):
    """每日回顾生成的工作简报与重要事项提取。"""
    __tablename__ = 'daily_briefings'
    id = Column(Integer, primary_key=True, autoincrement=True)
    date_key = Column(String(16), default='', index=True)
    summary = Column(Text, default='')
    important_items_json = Column(Text, default='[]')
    followups_json = Column(Text, default='[]')
    stats_json = Column(Text, default='{}')
    created_at = Column(BigInteger, default=0, index=True)


class MissedDismissal(Base):
    """在控制台被手动忽略/标记已处理的疑似漏回消息。"""
    __tablename__ = 'missed_dismissals'
    msg_id = Column(String(32), primary_key=True)
    chat_id = Column(String(32), default='')
    dismissed_at = Column(BigInteger, default=0)


class AgentSent(Base):
    """agent 发出的消息,聊天记录里据此标出来。"""
    __tablename__ = 'agent_sent'
    msg_id = Column(String(32), primary_key=True)
    chat_id = Column(String(32), default='')


class ChatPrompt(Base):
    """单个会话(群聊/私聊)的专属规则/提示词,每轮处理该会话消息时都会附上。"""
    __tablename__ = 'chat_prompts'
    chat_id = Column(String(32), primary_key=True)
    prompt = Column(Text, default='')
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class SshApproval(Base):
    """SSH 变更命令人工审批队列(写入需审批模式下拦截的待确认命令)。"""
    __tablename__ = 'ssh_approvals'
    id = Column(Integer, primary_key=True, autoincrement=True)
    server_id = Column(String(48), nullable=False, index=True)
    server_name = Column(String(128), default='')
    chat_id = Column(String(32), default='', index=True)
    chat_name = Column(String(256), default='')
    sender = Column(String(256), default='')
    command = Column(Text, nullable=False)
    risk = Column(String(16), default='medium')
    reason = Column(Text, default='')
    status = Column(String(16), default='pending', index=True)
    exit_code = Column(Integer, default=0)
    output_preview = Column(Text, default='')
    error = Column(Text, default='')
    created_at = Column(BigInteger, default=0, index=True)
    decided_at = Column(BigInteger, default=0)


class SshAuditLog(Base):
    """SSH 远端命令安全审计日志(记录所有放行/拦截/审批/执行结果)。"""
    __tablename__ = 'ssh_audit_logs'
    id = Column(Integer, primary_key=True, autoincrement=True)
    server_id = Column(String(48), default='', index=True)
    server_name = Column(String(128), default='')
    chat_id = Column(String(32), default='', index=True)
    chat_name = Column(String(256), default='')
    sender = Column(String(256), default='')
    source = Column(String(16), default='agent', index=True)
    command = Column(Text, default='')
    decision = Column(String(24), default='', index=True)
    risk = Column(String(16), default='low')
    reason = Column(Text, default='')
    exit_code = Column(Integer, default=0)
    duration_ms = Column(Integer, default=0)
    output_preview = Column(Text, default='')
    error = Column(Text, default='')
    created_at = Column(BigInteger, default=0, index=True)
