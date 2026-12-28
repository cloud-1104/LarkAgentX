/** 控制台的后端接口。类型和 larkx/web/manager.py 的返回一一对应。 */

export type AccountState =
  | 'no_login' | 'stopped' | 'idle' | 'starting' | 'connecting' | 'running' | 'reconnecting' | 'login_required' | 'error'

export interface Account {
  id: string
  name: string
  remark: string
  company: string
  avatar: string
  region: string
  region_label: string
  autostart: boolean
  has_credentials: boolean
  user_id: string
  saved_at: number
  state: AccountState
  error: string
  backend: string
  memory: boolean
  queue: { busy: number; queued: number; coalescing?: number; stuck?: number }
}

export interface Meta {
  version: string
  app_version?: string
  backends: { id: string; label: string; installed: boolean }[]
  regions: { id: string; label: string }[]
  auth_required: boolean
}

export interface SelfUpdateState {
  supported: boolean
  state: 'idle' | 'downloading' | 'ready' | 'applying' | 'error'
  version: string
  asset_name: string
  downloaded_bytes: number
  total_bytes: number
  percent: number
  downloaded_path: string
  error: string
}

export interface UpdateInfo {
  current: string
  latest: string
  has_update: boolean
  url: string
  download_url: string
  asset_name: string
  notes: string
  published_at: string
  releases_url: string
  repo_url: string
  error: string
  self_update?: SelfUpdateState
}

export interface Runtime {
  id: string
  label: string
  binary: string
  installed: boolean
  path: string
  version: string
}

export interface ModelOption {
  id: string
  label: string
}

export interface ModelsResponse {
  backend: string
  source: string
  models: ModelOption[]
}

export interface LiveRun {
  session_key: string
  chat_id: string
  chat_name: string
  anchor: string
  sender_name: string
  kind: string
  preview: string
  stage: 'running' | 'coalescing'
  started_at: number
  elapsed_sec: number
  queued: number
  merged_count: number
  stuck: boolean
  stuck_threshold: number
  pid: number
}

export interface LoopBlock {
  scope: 'chat' | 'pair'
  chat_id: string
  chat_name: string
  sender_id: string
  until: number
  remaining_sec: number
  reason: string
}

export interface SendFailure {
  id: number
  chat_id: string
  chat: string
  anchor: string
  source: string
  content_preview: string
  error: string
  created_at: number
}

export interface MissedMessage {
  msg_id: string
  chat_id: string
  chat: string
  sender: string
  content: string
  time: number
  reason: string
  error: string
}

export interface ReplyDraft {
  id: number
  chat_id: string
  chat: string
  anchor: string
  quote_id: string
  markdown: boolean
  content: string
  trigger_sender: string
  trigger_preview: string
  status: 'pending' | 'sent' | 'discarded'
  created_at: number
  updated_at: number
  sent_msg_id: string
}

export interface TakeoverInfo {
  chat_id: string
  chat?: string
  paused: boolean
  paused_until: number
  remaining_sec: number
  last_human_at?: number
  reason: string
}

export interface DailyBriefing {
  id: number
  date_key: string
  summary: string
  important_items: { level: string; chat: string; chat_id: string; title: string; detail: string }[]
  followups: { who: string; chat: string; chat_id: string; content: string }[]
  stats: Record<string, number>
  created_at: number
}

export interface SshServer {
  id: string
  name: string
  host: string
  port: number
  username: string
  auth_type: 'password' | 'key_file' | 'key_text'
  key_path: string
  has_password: boolean
  has_private_key: boolean
  has_passphrase: boolean
  description: string
  mode: 'readonly' | 'confirm_write'
  enabled: boolean
  allow_external: boolean
  allowed_chats: string[]
  extra_blocked: string[]
  extra_allowed: string[]
  timeout_sec: number
  created_at: number
  updated_at: number
}

export interface SshGuardDecision {
  action: 'allow' | 'require_approval' | 'deny'
  risk: 'low' | 'medium' | 'high' | 'critical'
  reason: string
  matched: string
}

export interface SshTestResult {
  ok: boolean
  latency_ms: number
  hostname: string
  uname: string
  error: string
}

export interface SshExecResult {
  ok: boolean
  decision: string
  exit_code: number
  stdout: string
  stderr: string
  duration_ms: number
  truncated: boolean
  risk: string
  reason: string
  approval_id?: number
  error: string
}

export interface SshApproval {
  id: number
  server_id: string
  server_name: string
  chat_id: string
  chat_name: string
  sender: string
  command: string
  risk: string
  reason: string
  status: 'pending' | 'approved' | 'rejected' | 'failed'
  exit_code: number
  output_preview: string
  error: string
  created_at: number
  decided_at: number
}

export interface SshAuditLog {
  id: number
  server_id: string
  server_name: string
  chat_id: string
  chat_name: string
  sender: string
  source: string
  command: string
  decision: string
  risk: string
  reason: string
  exit_code: number
  duration_ms: number
  output_preview: string
  error: string
  created_at: number
}

export interface OverviewMetrics {
  pending_count: number
  coalescing_count: number
  draft_count: number
  avg_duration_ms: number
  p95_duration_ms: number
  send_failures_7d: number
  missed_count: number
  skipped_human_7d: number
  skipped_loop_7d: number
  todo_open: number
  todo_pending: number
  todo_overdue: number
  ssh_pending_approvals?: number
}

export interface Overview {
  counts: { in: number; out: number }
  chats: number
  sessions: { key: string; chat_id: string; anchor: string; started: boolean; msg_count: number; last_active: string }[]
  recent: { id: number; time: number; direction: string; chat_id: string; chat: string; sender: string; sender_id: string; type: string; content: string }[]
  days: { date: string; in: number; out: number }[]
  metrics?: OverviewMetrics
  live?: {
    busy: number
    queued: number
    coalescing: number
    stuck: number
    active: LiveRun[]
    loop_blocks: LoopBlock[]
  }
  send_failures?: SendFailure[]
  missed?: MissedMessage[]
  drafts?: ReplyDraft[]
  ssh_approvals?: SshApproval[]
  latest_briefing?: DailyBriefing | null
  takeovers?: TakeoverInfo[]
}

export interface Chat {
  chat_id: string
  name: string
  chat_type: number
  count: number
  last_time: number
  last_sender: string
  last_direction: string
  last_content: string
  peer_id: string
  avatar: string
  agent_enabled: boolean
  has_prompt?: boolean
  takeover?: { paused: boolean; paused_until: number; remaining_sec: number; reason: string }
  project_ids?: string[]
  pending_drafts?: number
}

export interface Topic {
  anchor: string
  count: number
  last_time: number
  title: string
}

export interface Message {
  id: number
  msg_id: string
  time: number
  direction: string
  sender: string
  sender_id: string
  type: string
  content: string
  anchor: string
  agent: boolean
}

export interface Triggers {
  prefix: string
  chat_types: string[]
  include_chats: string[]
  exclude_chats: string[]
  include_senders: string[]
  exclude_senders: string[]
  keywords: string[]
  group_at_only: boolean
  dm_enabled: boolean
  self_chat_enabled: boolean
}

export interface Settings {
  remark: string
  autostart: boolean
  agent_backend: string
  agent_model: string
  workdir: string
  allowed_dirs: string[]
  agent_timeout: number
  system_prompt: string
  context_scope: string
  mark_read: boolean
  reply_in_topic: boolean
  reply_mode: string
  reply_signature: string
  ack_reaction: boolean
  deny_reply: string
  memory_enabled: boolean
  memory_review_at: string
  coalesce_seconds: number
  coalesce_max_seconds: number
  takeover_mode: 'auto' | 'human_first' | 'assist'
  takeover_pause_minutes: number
  pre_reply_human_check: boolean
  anti_loop_enabled: boolean
  anti_loop_max_turns: number
  anti_loop_window_seconds: number
  anti_loop_cooldown_seconds: number
  anti_loop_chat_max_replies: number
  anti_loop_ai_markers: string[]
  stuck_threshold_seconds: number
  daily_report_at: string
  weekly_report_day: number
  weekly_report_at: string
  report_send_self: boolean
  report_git_repos: string[]
  file_auto_download: boolean
  file_max_mb: number
  media_retention_days: number
  triggers: Triggers
}

export interface MediaUsage {
  files: number
  bytes: number
}

export interface MediaCleanupResult {
  removed_files: number
  removed_dirs: number
  freed_bytes: number
  remaining_files: number
  remaining_bytes: number
}

export interface Person {
  id: string
  name: string
  desc: string
  avatar: string
}

export interface MemoryProject {
  id: string
  name: string
  description: string
  chats: string[]
  count: number
  used: number
  limit: number
}

export interface ChatMemorySummary {
  chat_id: string
  chat_name: string
  count: number
  used: number
  limit: number
}

export interface MemoryData {
  scope?: 'personal' | 'chat' | 'project'
  target?: string
  entries: string[]
  used: number
  limit: number
  last_review: string
  projects?: MemoryProject[]
  chat_memories?: ChatMemorySummary[]
}

export interface Task {
  id: number
  kind: 'once' | 'daily'
  when: string
  next_run: number
  chat_id: string
  chat: string
  anchor: string
  content: string
  created_by: string
  last_run_at?: number
  last_status?: string
  last_error?: string
  last_duration_ms?: number
  run_count?: number
}

export interface TaskRun {
  id: number
  task_id: number
  chat_id: string
  chat: string
  anchor: string
  kind: string
  content: string
  status: string
  started_at: number
  finished_at: number
  duration_ms: number
  error: string
  output_preview: string
}

export interface TodoItem {
  id: number
  title: string
  detail: string
  source_chat_id: string
  source_chat_name: string
  source_msg_id: string
  source_anchor: string
  source_sender: string
  role: 'assigned_to_me' | 'my_commitment' | 'follow_up'
  priority: 'high' | 'medium' | 'low'
  due_text: string
  due_at: number
  status: 'pending_confirm' | 'open' | 'snoozed' | 'done' | 'ignored'
  created_by: string
  created_at: number
  updated_at: number
  completed_at: number
}

export interface TodosResponse {
  items: TodoItem[]
  counts: Record<string, number>
}

export interface WorkReport {
  id: number
  kind: 'daily' | 'weekly'
  period_key: string
  title: string
  content: string
  evidence: {
    period_key?: string
    start_at?: number
    end_at?: number
    message_count?: number
    chats?: { chat_id: string; chat_name: string; count: number }[]
    commits?: { repo: string; hash: string; author: string; time: string; subject: string }[]
    done_todos?: { id: number; title: string; chat: string }[]
    open_todos?: { id: number; title: string; status: string; due: string; chat: string }[]
  }
  status: 'draft' | 'sent'
  target_chat_id: string
  target_chat_name: string
  sent_msg_id: string
  created_at: number
  updated_at: number
  sent_at: number
}

export interface LoginSnapshot {
  state: 'idle' | 'starting' | 'waiting' | 'scanned' | 'success' | 'failed'
  message: string
  qr: string
  attempt: number
  account_id: string
}

export interface LogLine {
  seq: number
  time: string
  level: string
  text: string
}

// ---------- 访问令牌: 换成 HttpOnly cookie,之后的请求都靠 cookie,令牌不出现在网址里 ----------
/** 用访问令牌换 cookie。令牌不对时抛错。 */
export async function login(token: string): Promise<void> {
  const res = await fetch('/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token }) })
  if (!res.ok) throw new Error(res.status === 401 ? '访问令牌不对' : `${res.status} ${res.statusText}`)
}

// lark web 打印的链接带 #token=(旧版是 ?token=):取出来换 cookie,地址栏里抹掉
const linkToken = new URLSearchParams(location.hash.slice(1)).get('token') || new URLSearchParams(location.search).get('token')
if (linkToken) history.replaceState(null, '', location.pathname)
// 第一批请求等 cookie 换好再发,免得先弹出令牌输入框
const ready: Promise<unknown> = linkToken ? login(linkToken).catch(() => undefined) : Promise.resolve()

export class TokenRequired extends Error {}

let onTokenRequired: () => void = () => {}
export function onUnauthorized(fn: () => void) {
  onTokenRequired = fn
}

function errorText(data: unknown, res: Response): string {
  const d = (data as { detail?: unknown } | null)?.detail
  if (Array.isArray(d)) return d.map((e: { loc?: unknown[]; msg?: string }) => `${(e.loc || []).slice(1).join('.')}: ${e.msg}`).join('; ')
  return typeof d === 'string' ? d : `${res.status} ${res.statusText}`
}

export async function api<T = unknown>(method: string, path: string, body?: unknown): Promise<T> {
  await ready
  const headers: Record<string, string> = {}
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const res = await fetch('/api' + path, { method, headers, body: body !== undefined ? JSON.stringify(body) : undefined })
  let data: unknown = null
  try {
    data = await res.json()
  } catch {
    /* 空响应 */
  }
  if (res.status === 401) {
    onTokenRequired()
    throw new TokenRequired('需要访问令牌')
  }
  if (!res.ok) throw new Error(errorText(data, res))
  return data as T
}

export const enc = encodeURIComponent
