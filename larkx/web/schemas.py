"""web API 的请求体。字段在这里严格校验,路由里只管业务。"""
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

IdList = Field(default_factory=list, max_length=200)
Region = Literal['feishu', 'lark']
MemoryScope = Literal['personal', 'chat', 'project']
TakeoverMode = Literal['auto', 'human_first', 'assist']
TodoRole = Literal['assigned_to_me', 'my_commitment', 'follow_up']
TodoPriority = Literal['high', 'medium', 'low']
TodoStatus = Literal['pending_confirm', 'open', 'snoozed', 'done', 'ignored']
SshAuthType = Literal['password', 'key_file', 'key_text']
SshMode = Literal['readonly', 'confirm_write']


class AccountCreate(BaseModel):
    name: str = Field('', max_length=40)
    region: Region = 'feishu'


class AddAccount(BaseModel):
    region: Region = 'feishu'


class LoginStart(BaseModel):
    region: Optional[Region] = None


class CookieLogin(BaseModel):
    cookie: str = Field(..., min_length=10, max_length=20000)
    region: Optional[Region] = None


class TriggersIn(BaseModel):
    prefix: str = Field('', max_length=64)
    chat_types: List[Literal['p2p', 'group', 'topic_group']] = IdList
    include_chats: List[str] = IdList
    exclude_chats: List[str] = IdList
    include_senders: List[str] = IdList
    exclude_senders: List[str] = IdList
    keywords: List[str] = IdList
    group_at_only: bool = False
    dm_enabled: bool = True              # 别人私聊我时是否处理
    self_chat_enabled: bool = False      # 「和自己的会话」里亲手发的是否处理


class SettingsIn(BaseModel):
    remark: str = Field('', max_length=40)                # 备注名,可留空(留空显示飞书里的姓名)
    autostart: bool = False
    agent_backend: Literal['claude', 'codex', 'agy', 'none']
    # 模型名会作为命令行参数传给 agent CLI,不允许以 - 开头,免得被当成别的开关
    agent_model: str = Field('', max_length=100, pattern=r'^([A-Za-z0-9][A-Za-z0-9_.:/-]*)?$')
    workdir: str = Field('', max_length=500)
    allowed_dirs: List[str] = Field(default_factory=list, max_length=50)
    agent_timeout: int = Field(7200, ge=0, le=86400)        # 秒;0 = 不限
    system_prompt: str = Field('', max_length=8000)
    context_scope: Literal['anchor', 'chat', 'global'] = 'anchor'
    mark_read: bool = True
    reply_in_topic: bool = True                           # 话题里的消息: 回到话题 / 发到外面的主会话
    reply_mode: Literal['direct', 'quote', 'thread'] = 'direct'   # 主会话的消息: 直接发 / 引用 / 开话题
    reply_signature: str = Field('', max_length=100)      # 加在 agent 发的消息末尾
    ack_reaction: bool = False       # 交给 agent 的消息先点个 👌
    deny_reply: str = Field('', max_length=500)           # 不在「只处理这些发送者」里的人触发时回的话
    memory_enabled: bool = False
    memory_review_at: str = Field('00:00', pattern=r'^(([01]\d|2[0-3]):[0-5]\d)?$')   # 每日回顾时间,空 = 不回顾
    # 消息合并
    coalesce_seconds: int = Field(5, ge=0, le=60)
    coalesce_max_seconds: int = Field(20, ge=0, le=300)
    # 人工接管与回复前检查
    takeover_mode: TakeoverMode = 'human_first'
    takeover_pause_minutes: int = Field(10, ge=0, le=1440)
    pre_reply_human_check: bool = True
    # 防 AI 互相无限回复
    anti_loop_enabled: bool = True
    anti_loop_max_turns: int = Field(3, ge=1, le=20)
    anti_loop_window_seconds: int = Field(300, ge=30, le=3600)
    anti_loop_cooldown_seconds: int = Field(600, ge=30, le=86400)
    anti_loop_chat_max_replies: int = Field(12, ge=2, le=100)
    anti_loop_ai_markers: List[str] = Field(default_factory=lambda: ['数字分身', 'AI助理', 'AI 助理', 'AI助手', 'AI 助手', 'AI回复', '-bot', '🤖'], max_length=50)
    # Agent 执行卡住判定阈值(秒)
    stuck_threshold_seconds: int = Field(180, ge=30, le=7200)
    # 自动日报/周报
    daily_report_at: str = Field('', pattern=r'^(([01]\d|2[0-3]):[0-5]\d)?$')
    weekly_report_day: int = Field(4, ge=0, le=6)
    weekly_report_at: str = Field('', pattern=r'^(([01]\d|2[0-3]):[0-5]\d)?$')
    report_send_self: bool = True
    report_git_repos: List[str] = Field(default_factory=list, max_length=30)
    # 附件自动下载与媒体缓存清理
    file_auto_download: bool = True
    file_max_mb: int = Field(100, ge=1, le=500)
    media_retention_days: int = Field(7, ge=0, le=365)
    triggers: TriggersIn = Field(default_factory=TriggersIn)


class MediaCleanupIn(BaseModel):
    clear_all: bool = False


class SendIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=10000)
    root_id: Optional[str] = Field(None, max_length=64, pattern=r'^[A-Za-z0-9_-]+$')


class HistoryIn(BaseModel):
    count: int = Field(50, ge=1, le=200)


class ChatAgentIn(BaseModel):
    enabled: bool


class ChatPromptIn(BaseModel):
    prompt: str = Field('', max_length=8000)


class ResetIn(BaseModel):
    anchor: str = Field('', max_length=64)


class SessionInterruptIn(BaseModel):
    session_key: str = Field(..., min_length=1, max_length=120)


class MemoryIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    scope: MemoryScope = 'personal'
    target: str = Field('', max_length=64)


class ProjectCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    description: str = Field('', max_length=300)
    chats: List[str] = Field(default_factory=list, max_length=200)


class ProjectUpdateIn(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=60)
    description: Optional[str] = Field(None, max_length=300)
    chats: Optional[List[str]] = Field(None, max_length=200)


class ChatProjectsIn(BaseModel):
    project_ids: List[str] = Field(default_factory=list, max_length=50)


class TakeoverPauseIn(BaseModel):
    pause_minutes: int = Field(0, ge=0, le=1440)
    reason: str = Field('', max_length=200)


class DraftUpdateIn(BaseModel):
    content: str = Field(..., min_length=1, max_length=10000)


class DraftSendIn(BaseModel):
    content: Optional[str] = Field(None, min_length=1, max_length=10000)


class MissedDismissIn(BaseModel):
    msg_id: str = Field(..., min_length=1, max_length=64)
    chat_id: str = Field('', max_length=64)


class TodoCreateIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=256)
    detail: str = Field('', max_length=4000)
    source_chat_id: str = Field('', max_length=64)
    source_chat_name: str = Field('', max_length=256)
    source_sender: str = Field('', max_length=256)
    role: TodoRole = 'assigned_to_me'
    priority: TodoPriority = 'medium'
    due_text: str = Field('', max_length=64)
    due_at: int = Field(0, ge=0)
    status: TodoStatus = 'open'


class TodoUpdateIn(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=256)
    detail: Optional[str] = Field(None, max_length=4000)
    role: Optional[TodoRole] = None
    priority: Optional[TodoPriority] = None
    due_text: Optional[str] = Field(None, max_length=64)
    due_at: Optional[int] = Field(None, ge=0)
    status: Optional[TodoStatus] = None


class ReportGenerateIn(BaseModel):
    kind: Literal['daily', 'weekly'] = 'daily'


class ReportUpdateIn(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=256)
    content: Optional[str] = Field(None, max_length=50000)


class ReportSendIn(BaseModel):
    chat_id: str = Field(..., min_length=1, max_length=64)
    content: Optional[str] = Field(None, max_length=50000)


class SshServerIn(BaseModel):
    id: Optional[str] = Field(None, max_length=40, pattern=r'^[A-Za-z0-9_-]{1,40}$')
    name: str = Field(..., min_length=1, max_length=60)
    host: str = Field(..., min_length=1, max_length=255)
    port: int = Field(22, ge=1, le=65535)
    username: str = Field('root', min_length=1, max_length=64)
    auth_type: SshAuthType = 'password'
    password: Optional[str] = Field(None, max_length=1000)
    key_path: str = Field('', max_length=500)
    private_key: Optional[str] = Field(None, max_length=20000)
    passphrase: Optional[str] = Field(None, max_length=1000)
    description: str = Field('', max_length=500)
    mode: SshMode = 'readonly'
    enabled: bool = True
    allow_external: bool = False
    allowed_chats: List[str] = Field(default_factory=list, max_length=200)
    extra_blocked: List[str] = Field(default_factory=list, max_length=100)
    extra_allowed: List[str] = Field(default_factory=list, max_length=50)
    timeout_sec: int = Field(20, ge=5, le=60)


class SshExecIn(BaseModel):
    command: str = Field(..., min_length=1, max_length=2000)
    bypass_approval: bool = False


class SshGuardCheckIn(BaseModel):
    command: str = Field(..., min_length=1, max_length=2000)
    mode: SshMode = 'readonly'
    extra_blocked: List[str] = Field(default_factory=list, max_length=100)
    extra_allowed: List[str] = Field(default_factory=list, max_length=50)


class LoginIn(BaseModel):
    token: str = Field(..., max_length=500)
