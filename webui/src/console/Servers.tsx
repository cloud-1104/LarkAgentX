import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  Globe,
  KeyRound,
  Loader2,
  Lock,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Search,
  Server,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  Trash2,
  Users,
  Wifi,
  X,
  XCircle,
} from 'lucide-react'
import { type KeyboardEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  type Account,
  type Chat,
  type SshApproval,
  type SshAuditLog,
  type SshExecResult,
  type SshGuardDecision,
  type SshServer,
  type SshTestResult,
  api,
  enc,
} from '../api'
import { Link } from '../router'
import {
  Avatar,
  Button,
  Card,
  Confirm,
  Dialog,
  Empty,
  Field,
  Input,
  Seg,
  Switch,
  SwitchRow,
  Tag,
  TagInput,
  Textarea,
  attempt,
  cn,
  fmtTime,
  toast,
  usePoll,
} from '../ui'

type SubTab = 'servers' | 'approvals' | 'terminal' | 'audit'
type ApprovalFilter = 'pending' | 'all'

const CHAT_TYPE: Record<number, string> = { 1: '私聊', 2: '群聊', 3: '话题群' }

const AUTH_LABELS: Record<SshServer['auth_type'], string> = {
  password: '密码认证',
  key_file: '密钥文件',
  key_text: '粘贴私钥',
}

const PRESET_COMMANDS = [
  { label: '磁盘 df -h', cmd: 'df -h' },
  { label: '内存 free -m', cmd: 'free -m' },
  { label: '负载 uptime', cmd: 'uptime' },
  { label: '端口 ss -tlnp', cmd: 'ss -tlnp' },
  { label: '容器 docker ps', cmd: 'docker ps' },
  { label: 'Nginx检查 nginx -t', cmd: 'nginx -t' },
] as const

const BLOCKED_RULE_PRESETS = [
  'systemctl stop',
  'docker stop',
  'docker rm',
  'pm2 delete',
  'rm ',
] as const

function RuleCode({ children }: { children: string }) {
  return (
    <code className="rounded-xs bg-fill-2 px-1 py-0.5 font-mono text-micro text-fg-1">
      {children}
    </code>
  )
}

const SOURCE_LABELS: Record<string, string> = {
  agent: 'Agent',
  console: '控制台',
  approval: '审批执行',
  cli: 'CLI',
}

function riskMeta(risk: string): { label: string; cls: string } {
  const r = (risk || '').toLowerCase()
  if (r === 'critical') return { label: '极高危', cls: 'bg-danger-soft text-danger' }
  if (r === 'high') return { label: '高风险', cls: 'bg-danger-soft text-danger' }
  if (r === 'medium') return { label: '中风险', cls: 'bg-warning-soft text-warning' }
  return { label: '低风险', cls: 'bg-fill-2 text-fg-2' }
}

function approvalStatusMeta(status: SshApproval['status']): { label: string; cls: string } {
  if (status === 'pending') return { label: '待审批', cls: 'bg-warning-soft text-warning' }
  if (status === 'approved') return { label: '已批准执行', cls: 'bg-success-soft text-success' }
  if (status === 'rejected') return { label: '已拒绝', cls: 'bg-fill-2 text-fg-2' }
  return { label: '执行失败', cls: 'bg-danger-soft text-danger' }
}

function decisionMeta(decision: string): { label: string; cls: string } {
  const d = (decision || '').toLowerCase()
  if (d === 'allowed' || d === 'allow') return { label: '已放行', cls: 'bg-success-soft text-success' }
  if (d === 'denied' || d === 'deny') return { label: '已拦截', cls: 'bg-danger-soft text-danger' }
  if (d === 'pending_approval' || d === 'require_approval') return { label: '待审批', cls: 'bg-warning-soft text-warning' }
  if (d === 'approved') return { label: '审批执行', cls: 'bg-accent-soft text-accent' }
  if (d === 'rejected') return { label: '已拒绝', cls: 'bg-fill-2 text-fg-2' }
  if (d === 'error' || d === 'failed') return { label: '执行出错', cls: 'bg-danger-soft text-danger' }
  return { label: decision || '未知', cls: 'bg-fill-2 text-fg-2' }
}

function fmtMs(ms?: number): string {
  if (ms === undefined || ms === null || ms < 0) return '—'
  if (ms < 1000) return `${Math.round(ms)}ms`
  return `${(ms / 1000).toFixed(2)}s`
}

function initialSubTab(): SubTab {
  const q = new URLSearchParams(location.search).get('tab') || location.hash.replace(/^#/, '')
  if (q === 'approvals' || q === 'terminal' || q === 'audit' || q === 'servers') return q
  return 'servers'
}

interface ServerFormState {
  id: string
  name: string
  host: string
  port: string
  username: string
  auth_type: SshServer['auth_type']
  password: string
  key_path: string
  private_key: string
  passphrase: string
  description: string
  mode: SshServer['mode']
  enabled: boolean
  allow_external: boolean
  allowed_chats: string[]
  extra_blocked: string[]
  extra_allowed: string[]
  timeout_sec: string
}

const EMPTY_FORM: ServerFormState = {
  id: '',
  name: '',
  host: '',
  port: '22',
  username: 'root',
  auth_type: 'password',
  password: '',
  key_path: '',
  private_key: '',
  passphrase: '',
  description: '',
  mode: 'readonly',
  enabled: true,
  allow_external: false,
  allowed_chats: [],
  extra_blocked: [],
  extra_allowed: [],
  timeout_sec: '20',
}

interface TerminalEntry {
  key: number
  serverId: string
  serverName: string
  command: string
  result: SshExecResult
  ts: number
}

interface PendingBypassCmd {
  serverId: string
  command: string
  risk: string
  reason: string
  approvalId?: number
}

interface GuardState {
  serverId: string
  policyKey: string
  cmd: string
  decision: SshGuardDecision
}

function ChatMultiSelect({
  chats,
  selectedIds,
  onChange,
}: {
  chats: Chat[]
  selectedIds: string[]
  onChange: (next: string[]) => void
}) {
  const [q, setQ] = useState('')
  const selectedSet = useMemo(() => new Set(selectedIds), [selectedIds])
  const knownIds = useMemo(() => new Set(chats.map((c) => c.chat_id)), [chats])
  const orphanIds = useMemo(() => selectedIds.filter((id) => !knownIds.has(id)), [selectedIds, knownIds])

  const filtered = useMemo(() => {
    const kw = q.trim().toLowerCase()
    const base = kw
      ? chats.filter((c) => (c.name || c.chat_id).toLowerCase().includes(kw) || c.chat_id.toLowerCase().includes(kw))
      : chats
    return [...base].sort((x, y) => Number(selectedSet.has(y.chat_id)) - Number(selectedSet.has(x.chat_id)))
  }, [chats, q, selectedSet])

  const toggle = (chatId: string) => {
    if (selectedSet.has(chatId)) onChange(selectedIds.filter((x) => x !== chatId))
    else onChange([...selectedIds, chatId])
  }

  return (
    <div className="flex flex-col gap-2">
      <div className="flex items-center justify-between gap-2 text-caption text-fg-3">
        <span>允许访问的外部会话（已选 {selectedIds.length} 个）</span>
        {selectedIds.length > 0 && (
          <button
            type="button"
            onClick={() => onChange([])}
            className="text-caption text-fg-3 hover:text-fg-1"
          >
            清空已选
          </button>
        )}
      </div>
      <div className="relative">
        <Search className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-fg-4" />
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="搜索群聊或私聊名称 / Chat ID"
          autoComplete="off"
          className="h-8 w-full rounded-full bg-fill-2 pr-3 pl-8 text-small text-fg-1 outline-none ring-1 ring-transparent ring-inset placeholder:text-fg-4 focus:ring-accent-ring"
        />
      </div>
      <div className="max-h-48 overflow-y-auto rounded-md bg-fill-1 p-1.5 ring-1 ring-line-1 ring-inset">
        {orphanIds.map((cid) => (
          <button
            key={cid}
            type="button"
            onClick={() => toggle(cid)}
            className="flex w-full items-center gap-2.5 rounded-sm bg-accent-soft/50 px-2.5 py-1.5 text-left hover:bg-accent-soft"
          >
            <span className="grid size-4 shrink-0 place-items-center rounded-xs bg-accent text-accent-fg">
              <Check className="size-3" />
            </span>
            <span className="min-w-0 flex-1 truncate font-mono text-caption text-fg-1">{cid}</span>
            <Tag>已选</Tag>
          </button>
        ))}
        {filtered.map((c) => {
          const checked = selectedSet.has(c.chat_id)
          const name = c.name || c.chat_id
          return (
            <button
              key={c.chat_id}
              type="button"
              onClick={() => toggle(c.chat_id)}
              className={cn(
                'flex w-full items-center gap-2.5 rounded-sm px-2.5 py-1.5 text-left transition-colors hover:bg-fill-2',
                checked && 'bg-accent-soft/60 hover:bg-accent-soft',
              )}
            >
              <span
                className={cn(
                  'grid size-4 shrink-0 place-items-center rounded-xs transition-colors',
                  checked ? 'bg-accent text-accent-fg' : 'bg-surface-3 ring-1 ring-line-3 ring-inset',
                )}
              >
                {checked && <Check className="size-3" />}
              </span>
              <Avatar src={c.avatar} name={name} size="xs" />
              <span className="min-w-0 flex-1 truncate text-small text-fg-1">{name}</span>
              <Tag className="shrink-0">{CHAT_TYPE[c.chat_type] ?? '会话'}</Tag>
            </button>
          )
        })}
        {!filtered.length && !orphanIds.length && (
          <div className="px-3 py-5 text-center text-caption text-fg-3">
            {chats.length ? '没有匹配的会话' : '暂无同步的会话记录'}
          </div>
        )}
      </div>
      <span className="text-caption text-fg-3">
        留空不选表示对所有已开启 Agent 的外部会话开放；勾选特定群聊/私聊后仅所选会话可调用此服务器。
      </span>
    </div>
  )
}

export function ServersPage({ account: a }: { account: Account }) {
  const [tab, setTab] = useState<SubTab>(initialSubTab)
  const [servers, setServers] = useState<SshServer[] | null>(null)
  const [chats, setChats] = useState<Chat[]>([])
  const [pendingCount, setPendingCount] = useState(0)

  // Server actions
  const [testResults, setTestResults] = useState<Record<string, SshTestResult>>({})
  const [testingIds, setTestingIds] = useState<Record<string, boolean>>({})
  const [togglingIds, setTogglingIds] = useState<Record<string, boolean>>({})
  const [deletingServer, setDeletingServer] = useState<SshServer | null>(null)

  // Add / Edit server dialog
  const [dialogOpen, setDialogOpen] = useState(false)
  const [editingServer, setEditingServer] = useState<SshServer | null>(null)
  const [form, setForm] = useState<ServerFormState>(EMPTY_FORM)
  const [builtinRulesOpen, setBuiltinRulesOpen] = useState(false)
  const [saving, setSaving] = useState(false)

  // Approvals tab
  const [approvalFilter, setApprovalFilter] = useState<ApprovalFilter>('pending')
  const [approvals, setApprovals] = useState<SshApproval[] | null>(null)
  const [approvalsLoading, setApprovalsLoading] = useState(false)
  const [approvalBusy, setApprovalBusy] = useState<Record<number, boolean>>({})
  const [confirmApprove, setConfirmApprove] = useState<SshApproval | null>(null)

  // Terminal tab
  const [termServerId, setTermServerId] = useState('')
  const [command, setCommand] = useState('')
  const [guardState, setGuardState] = useState<GuardState | null>(null)
  const [guardChecking, setGuardChecking] = useState(false)
  const guardSeq = useRef(0)
  const [execRunning, setExecRunning] = useState(false)
  const [lastExec, setLastExec] = useState<TerminalEntry | null>(null)
  const [termHistory, setTermHistory] = useState<TerminalEntry[]>([])
  const termSeq = useRef(0)
  const [pendingBypassCmd, setPendingBypassCmd] = useState<PendingBypassCmd | null>(null)

  // Audit tab
  const [auditServerId, setAuditServerId] = useState('')
  const [auditLogs, setAuditLogs] = useState<SshAuditLog[] | null>(null)
  const [auditLoading, setAuditLoading] = useState(false)
  const [expandedAudit, setExpandedAudit] = useState<Record<number, boolean>>({})

  const sshBase = `/accounts/${enc(a.id)}/ssh`
  const accountRoute = `/a/${enc(a.id)}`

  const loadServers = useCallback(async () => {
    try {
      const list = await api<SshServer[]>('GET', `${sshBase}/servers`)
      const arr = Array.isArray(list) ? list : []
      setServers(arr)
      setTermServerId((cur) => {
        if (cur && arr.some((s) => s.id === cur)) return cur
        const firstEnabled = arr.find((s) => s.enabled) ?? arr[0]
        return firstEnabled ? firstEnabled.id : ''
      })
    } catch {
      /* 忽略瞬时错误 */
    }
  }, [sshBase])

  const loadApprovals = useCallback(
    async (filter: ApprovalFilter = approvalFilter, silent = false) => {
      if (!silent) setApprovalsLoading(true)
      try {
        const qs = filter === 'pending' ? '?status=pending&limit=50' : '?limit=50'
        const list = await api<SshApproval[]>('GET', `${sshBase}/approvals${qs}`)
        const arr = Array.isArray(list) ? list : []
        setApprovals(arr)
        if (filter === 'pending') {
          setPendingCount(arr.length)
        } else {
          setPendingCount(arr.filter((x) => x.status === 'pending').length)
        }
      } catch {
        /* 忽略轮询瞬时错误 */
      } finally {
        if (!silent) setApprovalsLoading(false)
      }
    },
    [sshBase, approvalFilter],
  )

  const loadPendingCount = useCallback(async () => {
    try {
      const list = await api<SshApproval[]>('GET', `${sshBase}/approvals?status=pending&limit=50`)
      if (Array.isArray(list)) setPendingCount(list.length)
    } catch {
      /* ignore */
    }
  }, [sshBase])

  const loadAudit = useCallback(
    async (serverId: string = auditServerId, silent = false) => {
      if (!silent) setAuditLoading(true)
      try {
        const qs = new URLSearchParams({ limit: '50' })
        if (serverId) qs.set('server_id', serverId)
        const list = await api<SshAuditLog[]>('GET', `${sshBase}/audit?${qs}`)
        setAuditLogs(Array.isArray(list) ? list : [])
      } catch {
        /* ignore */
      } finally {
        if (!silent) setAuditLoading(false)
      }
    },
    [sshBase, auditServerId],
  )

  // Initial load on account switch
  useEffect(() => {
    setServers(null)
    setApprovals(null)
    setAuditLogs(null)
    setTestResults({})
    setLastExec(null)
    setTermHistory([])
    setGuardState(null)
    setPendingBypassCmd(null)
    void loadServers()
    void loadPendingCount()
    api<Chat[]>('GET', `/accounts/${enc(a.id)}/chats`)
      .then((list) => setChats(Array.isArray(list) ? list : []))
      .catch(() => {})
  }, [a.id, loadServers, loadPendingCount])

  useEffect(() => {
    if (tab === 'approvals') void loadApprovals(approvalFilter)
    else if (tab === 'audit') void loadAudit(auditServerId)
  }, [tab, approvalFilter, auditServerId, loadApprovals, loadAudit])

  usePoll(() => {
    if (dialogOpen) return
    if (tab === 'approvals') void loadApprovals(approvalFilter, true)
    else if (tab === 'audit') void loadAudit(auditServerId, true)
    else void loadPendingCount()
  }, 6000)

  const selectedServer = useMemo(
    () => (servers ?? []).find((s) => s.id === termServerId) ?? null,
    [servers, termServerId],
  )

  const serverPolicyKey = useMemo(() => {
    if (!selectedServer) return ''
    return [
      selectedServer.mode,
      (selectedServer.extra_blocked || []).join('\0'),
      (selectedServer.extra_allowed || []).join('\0'),
    ].join('\u0001')
  }, [selectedServer])

  const matchedGuard = useMemo(() => {
    const trimmed = command.trim()
    if (!guardState || !selectedServer || !trimmed) return null
    return (
      guardState.serverId === selectedServer.id &&
      guardState.policyKey === serverPolicyKey &&
      guardState.cmd === trimmed
    )
      ? guardState.decision
      : null
  }, [guardState, selectedServer, serverPolicyKey, command])

  // Live debounced guard preview in Terminal tab
  useEffect(() => {
    if (tab !== 'terminal') return
    const trimmed = command.trim()
    setPendingBypassCmd((cur) => (cur?.approvalId ? cur : null))
    if (!trimmed || !selectedServer) {
      guardSeq.current += 1
      setGuardState(null)
      setGuardChecking(false)
      return
    }
    const mySeq = ++guardSeq.current
    const sid = selectedServer.id
    const pKey = serverPolicyKey
    setGuardChecking(true)
    const timer = setTimeout(() => {
      api<SshGuardDecision>('POST', `${sshBase}/guard-check`, {
        command: trimmed,
        mode: selectedServer.mode,
        extra_blocked: selectedServer.extra_blocked || [],
        extra_allowed: selectedServer.extra_allowed || [],
      })
        .then((res) => {
          if (guardSeq.current === mySeq) setGuardState({ serverId: sid, policyKey: pKey, cmd: trimmed, decision: res })
        })
        .catch(() => {
          if (guardSeq.current === mySeq) setGuardState(null)
        })
        .finally(() => {
          if (guardSeq.current === mySeq) setGuardChecking(false)
        })
    }, 250)
    return () => clearTimeout(timer)
  }, [tab, command, selectedServer, serverPolicyKey, sshBase])

  const openCreate = () => {
    setEditingServer(null)
    setForm(EMPTY_FORM)
    setBuiltinRulesOpen(false)
    setDialogOpen(true)
  }

  const openEdit = (s: SshServer) => {
    setEditingServer(s)
    setForm({
      id: s.id,
      name: s.name,
      host: s.host,
      port: String(s.port || 22),
      username: s.username || 'root',
      auth_type: s.auth_type || 'password',
      password: '',
      key_path: s.key_path || '',
      private_key: '',
      passphrase: '',
      description: s.description || '',
      mode: s.mode || 'readonly',
      enabled: Boolean(s.enabled),
      allow_external: Boolean(s.allow_external),
      allowed_chats: [...(s.allowed_chats || [])],
      extra_blocked: [...(s.extra_blocked || [])],
      extra_allowed: [...(s.extra_allowed || [])],
      timeout_sec: String(s.timeout_sec || 20),
    })
    setBuiltinRulesOpen(false)
    setDialogOpen(true)
  }

  const addBlockedPreset = (preset: string) => {
    setForm((f) => {
      if (f.extra_blocked.some((x) => x === preset || x.trim() === preset.trim())) return f
      return { ...f, extra_blocked: [...f.extra_blocked, preset] }
    })
  }

  const submitServer = () =>
    attempt(async () => {
      if (saving) return
      const name = form.name.trim()
      const host = form.host.trim()
      const username = form.username.trim()
      const alias = form.id.trim()
      const port = Number(form.port)
      const timeoutSec = Number(form.timeout_sec)

      if (!name || name.length > 60) {
        toast('请填写 1~60 字的服务器显示名称', true)
        return
      }
      if (!editingServer && alias && !/^[A-Za-z0-9_-]{1,40}$/.test(alias)) {
        toast('别名仅支持 1~40 位字母、数字、- 和 _', true)
        return
      }
      if (!host || host.length > 255) {
        toast('请填写有效的主机地址或 IP', true)
        return
      }
      if (!Number.isInteger(port) || port < 1 || port > 65535) {
        toast('端口必须为 1~65535 的整数', true)
        return
      }
      if (!username || username.length > 64) {
        toast('请填写有效的登录用户名', true)
        return
      }
      if (!Number.isInteger(timeoutSec) || timeoutSec < 5 || timeoutSec > 60) {
        toast('超时时间需在 5~60 秒之间', true)
        return
      }
      if (form.auth_type === 'key_file' && !form.key_path.trim()) {
        toast('请填写本地私钥文件路径', true)
        return
      }
      if ((!editingServer || !editingServer.has_password) && form.auth_type === 'password' && !form.password) {
        toast('请填写 SSH 登录密码', true)
        return
      }
      if ((!editingServer || !editingServer.has_private_key) && form.auth_type === 'key_text' && !form.private_key.trim()) {
        toast('请粘贴私钥内容', true)
        return
      }

      const payload: Record<string, unknown> = {
        name,
        host,
        port,
        username,
        auth_type: form.auth_type,
        key_path: form.auth_type === 'key_file' ? form.key_path.trim() : '',
        description: form.description.trim(),
        mode: form.mode,
        enabled: form.enabled,
        allow_external: form.allow_external,
        allowed_chats: form.allow_external ? form.allowed_chats : [],
        extra_blocked: form.extra_blocked,
        extra_allowed: form.extra_allowed,
        timeout_sec: timeoutSec,
      }
      if (!editingServer && alias) payload.id = alias
      if (form.auth_type === 'password' && form.password) {
        payload.password = form.password
      }
      if (form.auth_type === 'key_text' && form.private_key.trim()) {
        payload.private_key = form.private_key
      }
      if ((form.auth_type === 'key_file' || form.auth_type === 'key_text') && form.passphrase) {
        payload.passphrase = form.passphrase
      }

      setSaving(true)
      try {
        if (editingServer) {
          await api<SshServer>('PUT', `${sshBase}/servers/${enc(editingServer.id)}`, payload)
          toast('已更新服务器配置')
        } else {
          const created = await api<SshServer>('POST', `${sshBase}/servers`, payload)
          if (created?.id) setTermServerId((cur) => cur || created.id)
          toast('已添加服务器（凭据已加密保存）')
        }
        setDialogOpen(false)
        await loadServers()
      } finally {
        setSaving(false)
      }
    })

  const toggleEnabled = (s: SshServer, enabled: boolean) =>
    attempt(async () => {
      setTogglingIds((cur) => ({ ...cur, [s.id]: true }))
      try {
        await api<SshServer>('PUT', `${sshBase}/servers/${enc(s.id)}`, {
          name: s.name,
          host: s.host,
          port: s.port,
          username: s.username,
          auth_type: s.auth_type,
          key_path: s.key_path,
          description: s.description,
          mode: s.mode,
          enabled,
          allow_external: s.allow_external,
          allowed_chats: s.allowed_chats,
          extra_blocked: s.extra_blocked || [],
          extra_allowed: s.extra_allowed || [],
          timeout_sec: s.timeout_sec,
        })
        await loadServers()
        toast(enabled ? `已启用 ${s.name}` : `已停用 ${s.name}`)
      } finally {
        setTogglingIds((cur) => {
          const next = { ...cur }
          delete next[s.id]
          return next
        })
      }
    })

  const testServer = (s: SshServer) =>
    attempt(async () => {
      setTestingIds((cur) => ({ ...cur, [s.id]: true }))
      try {
        const res = await api<SshTestResult>('POST', `${sshBase}/servers/${enc(s.id)}/test`)
        setTestResults((cur) => ({ ...cur, [s.id]: res }))
        if (res.ok) {
          toast(`连接 ${s.name} 成功 (${res.latency_ms}ms)`)
        } else {
          toast(`连接 ${s.name} 失败：${res.error || '未知错误'}`, true)
        }
      } finally {
        setTestingIds((cur) => {
          const next = { ...cur }
          delete next[s.id]
          return next
        })
      }
    })

  const deleteServer = () =>
    attempt(async () => {
      if (!deletingServer) return
      const target = deletingServer
      await api('DELETE', `${sshBase}/servers/${enc(target.id)}`)
      setDeletingServer(null)
      setTestResults((cur) => {
        const next = { ...cur }
        delete next[target.id]
        return next
      })
      toast(`已删除服务器 ${target.name}`)
      await loadServers()
    })

  const openTerminalFor = (s: SshServer) => {
    setTermServerId(s.id)
    setTab('terminal')
  }

  const doApprove = (item: SshApproval) =>
    attempt(async () => {
      setConfirmApprove(null)
      setApprovalBusy((cur) => ({ ...cur, [item.id]: true }))
      try {
        const res = await api<{ ok: boolean; approval?: SshApproval; result?: SshExecResult }>(
          'POST',
          `${sshBase}/approvals/${item.id}/approve`,
        )
        const r = res.result
        const code = r?.exit_code ?? res.approval?.exit_code
        const preview = (r?.stdout || r?.stderr || r?.error || res.approval?.output_preview || res.approval?.error || '')
          .replace(/\s+/g, ' ')
          .trim()
          .slice(0, 80)
        if (res.ok) {
          toast(`命令已批准并执行 (退出码 ${code ?? 0})${preview ? `：${preview}` : ''}`)
        } else {
          toast(`执行失败 (退出码 ${code ?? -1})${preview ? `：${preview}` : ''}`, true)
        }
        await loadApprovals(approvalFilter, true)
      } finally {
        setApprovalBusy((cur) => {
          const next = { ...cur }
          delete next[item.id]
          return next
        })
      }
    })

  const doReject = (item: SshApproval) =>
    attempt(async () => {
      setApprovalBusy((cur) => ({ ...cur, [item.id]: true }))
      try {
        await api('POST', `${sshBase}/approvals/${item.id}/reject`)
        toast('已拒绝该命令请求')
        await loadApprovals(approvalFilter, true)
      } finally {
        setApprovalBusy((cur) => {
          const next = { ...cur }
          delete next[item.id]
          return next
        })
      }
    })

  const runExec = (bypassApproval = false, overrideCmd?: string) =>
    attempt(async () => {
      if (!selectedServer || execRunning) return
      const cmd = (overrideCmd ?? command).trim()
      if (!cmd) return
      const activeGuard = !overrideCmd ? matchedGuard : null
      if (!bypassApproval && activeGuard?.action === 'deny') {
        toast(`已被安全防火墙拦截：${activeGuard.reason || '禁止执行高危命令'}`, true)
        return
      }
      if (!bypassApproval && activeGuard?.action === 'require_approval') {
        setPendingBypassCmd({
          serverId: selectedServer.id,
          command: cmd,
          risk: activeGuard.risk || 'high',
          reason: activeGuard.reason || '变更命令需要人工确认后方可执行',
        })
        toast('该命令属于变更操作，请点击下方「确认执行该变更命令」后再执行')
        return
      }
      setExecRunning(true)
      try {
        const res = await api<SshExecResult>('POST', `${sshBase}/servers/${enc(selectedServer.id)}/exec`, {
          command: cmd,
          bypass_approval: bypassApproval,
        })
        const entry: TerminalEntry = {
          key: ++termSeq.current,
          serverId: selectedServer.id,
          serverName: selectedServer.name,
          command: cmd,
          result: res,
          ts: Math.floor(Date.now() / 1000),
        }
        setLastExec(entry)
        setTermHistory((cur) => [entry, ...cur].slice(0, 12))

        if (res.decision === 'pending_approval' || res.decision === 'require_approval') {
          setPendingBypassCmd({
            serverId: selectedServer.id,
            command: cmd,
            risk: res.risk || 'high',
            reason: res.reason || res.error || '变更命令需要人工确认后方可执行',
            approvalId: res.approval_id,
          })
          toast('该命令属于变更操作，请点击下方确认按钮后再执行')
          void loadPendingCount()
        } else {
          setPendingBypassCmd((cur) => (bypassApproval || !cur?.approvalId ? null : cur))
          if (res.decision === 'denied' || res.decision === 'deny') {
            toast(`命令被硬拦截：${res.reason || res.error || '违反安全规则'}`, true)
          } else if (!res.ok && res.error) {
            toast(res.error, true)
          }
          if (bypassApproval) void loadPendingCount()
        }
      } finally {
        setExecRunning(false)
      }
    })

  const confirmTerminalApproval = (item: PendingBypassCmd) =>
    attempt(async () => {
      if (!selectedServer || execRunning) return
      if (item.approvalId) {
        setExecRunning(true)
        try {
          const res = await api<{ ok: boolean; approval?: SshApproval; result?: SshExecResult }>(
            'POST',
            `${sshBase}/approvals/${item.approvalId}/approve`,
          )
          const execRes: SshExecResult = res.result ?? {
            ok: Boolean(res.ok),
            decision: res.ok ? 'approved' : 'failed',
            exit_code: res.approval?.exit_code ?? (res.ok ? 0 : -1),
            stdout: res.approval?.output_preview ?? '',
            stderr: '',
            duration_ms: 0,
            truncated: false,
            risk: item.risk,
            reason: item.reason,
            approval_id: item.approvalId,
            error: res.approval?.error ?? '',
          }
          const entry: TerminalEntry = {
            key: ++termSeq.current,
            serverId: selectedServer.id,
            serverName: selectedServer.name,
            command: item.command,
            result: execRes,
            ts: Math.floor(Date.now() / 1000),
          }
          setLastExec(entry)
          setTermHistory((cur) => [entry, ...cur].slice(0, 12))
          setPendingBypassCmd(null)
          void loadPendingCount()
          if (res.ok) {
            toast(`已批准并执行 (退出码 ${execRes.exit_code})`)
          } else {
            toast(execRes.error || `执行失败 (退出码 ${execRes.exit_code})`, true)
          }
        } finally {
          setExecRunning(false)
        }
        return
      }
      await runExec(true, item.command)
    })

  const cancelTerminalApproval = (item: PendingBypassCmd) =>
    attempt(async () => {
      if (execRunning) return
      if (item.approvalId) {
        setExecRunning(true)
        try {
          await api('POST', `${sshBase}/approvals/${item.approvalId}/reject`)
          setPendingBypassCmd(null)
          void loadPendingCount()
          toast('已取消并拒绝该待审批命令')
        } finally {
          setExecRunning(false)
        }
        return
      }
      setPendingBypassCmd(null)
    })

  const onCommandKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
      e.preventDefault()
      if (matchedGuard?.action === 'deny') return
      void runExec(false)
    }
  }

  const copyText = (text: string, label = '已复制') => {
    if (!text) return
    navigator.clipboard?.writeText(text).then(
      () => toast(label),
      () => toast('复制失败', true),
    )
  }

  const chatNameById = useMemo(() => {
    const map = new Map<string, string>()
    for (const c of chats) map.set(c.chat_id, c.name || c.chat_id)
    return map
  }, [chats])

  return (
    <div className="page-scroll h-full">
      <div className="fade-in mx-auto flex w-full max-w-[960px] flex-col gap-5 px-6 py-8">
        {/* 页头 */}
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="min-w-0 flex-1">
            <h1 className="text-title font-medium text-fg-1">服务器与安全隔离 (SSH)</h1>
            <p className="mt-1 text-small text-fg-3">
              凭据在本地 Fernet 加密存储，Agent 永不可见主机地址与密钥；所有远程命令均经过确定性安全防火墙分级校验、审批与全链路审计。
            </p>
          </div>
          <Button variant="primary" onClick={openCreate}>
            <Plus />
            添加服务器
          </Button>
        </div>

        {/* 4-Tab 切换栏 */}
        <div className="flex flex-wrap items-center justify-between gap-3">
          <Seg<SubTab>
            value={tab}
            onChange={setTab}
            options={[
              { value: 'servers', label: `服务器列表${servers ? ` (${servers.length})` : ''}` },
              { value: 'approvals', label: `命令审批 (${pendingCount})` },
              { value: 'terminal', label: '安全排查终端' },
              { value: 'audit', label: '审计日志' },
            ]}
          />
          {tab === 'servers' && (
            <Button size="sm" variant="ghost" onClick={() => void loadServers()}>
              <RefreshCw className="size-3.5" />
              刷新
            </Button>
          )}
          {tab === 'approvals' && (
            <div className="flex items-center gap-2">
              <Seg<ApprovalFilter>
                value={approvalFilter}
                onChange={setApprovalFilter}
                options={[
                  { value: 'pending', label: `待审批 (${pendingCount})` },
                  { value: 'all', label: '全部记录' },
                ]}
              />
              <Button size="icon-sm" variant="ghost" aria-label="刷新审批列表" onClick={() => void loadApprovals(approvalFilter)}>
                <RefreshCw className={cn('size-3.5', approvalsLoading && 'spin')} />
              </Button>
            </div>
          )}
          {tab === 'audit' && (
            <div className="flex items-center gap-2">
              <select
                value={auditServerId}
                onChange={(e) => setAuditServerId(e.target.value)}
                aria-label="按服务器筛选审计日志"
                className="h-8 rounded-full bg-fill-2 px-3 text-small text-fg-1 outline-none ring-1 ring-line-2 ring-inset focus:ring-accent-ring"
              >
                <option value="">全部服务器</option>
                {(servers ?? []).map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name} ({s.id})
                  </option>
                ))}
              </select>
              <Button size="icon-sm" variant="ghost" aria-label="刷新审计日志" onClick={() => void loadAudit(auditServerId)}>
                <RefreshCw className={cn('size-3.5', auditLoading && 'spin')} />
              </Button>
            </div>
          )}
        </div>

        {/* ==================== Tab 1: 服务器列表 ==================== */}
        {tab === 'servers' && (
          servers === null ? (
            <div className="flex flex-col gap-3">
              <Card className="h-32 animate-pulse" />
              <Card className="h-32 animate-pulse" />
            </div>
          ) : servers.length === 0 ? (
            <Card>
              <Empty icon={<Server />} title="还没有配置 SSH 服务器">
                添加服务器后，可在控制台或飞书自聊中让 Agent 安全排查磁盘、内存、进程、容器与日志；高危与写入命令由防火墙硬隔离。
                <div className="mt-4">
                  <Button variant="primary" onClick={openCreate}>
                    <Plus />
                    添加第一台服务器
                  </Button>
                </div>
              </Empty>
            </Card>
          ) : (
            <div className="flex flex-col gap-3">
              {servers.map((s) => {
                const testing = Boolean(testingIds[s.id])
                const toggling = Boolean(togglingIds[s.id])
                const testRes = testResults[s.id]
                const scopeBadge = !s.allow_external
                  ? { label: '仅自聊', cls: 'bg-fill-2 text-fg-2', icon: <Lock className="size-3" /> }
                  : s.allowed_chats.length > 0
                    ? { label: `指定 ${s.allowed_chats.length} 个群`, cls: 'bg-accent-soft text-accent', icon: <Users className="size-3" /> }
                    : { label: '外部已开放', cls: 'bg-warning-soft text-warning', icon: <Globe className="size-3" /> }

                return (
                  <Card key={s.id} className={cn('p-5 transition-opacity', !s.enabled && 'opacity-70')}>
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <Server className="size-4 shrink-0 text-fg-3" />
                          <h2 className="truncate text-lead font-medium text-fg-1">{s.name}</h2>
                          <Tag className="font-mono">{s.id}</Tag>
                          {s.mode === 'readonly' ? (
                            <span className="inline-flex h-5 items-center gap-1 rounded-full bg-success-soft px-2 text-micro font-medium text-success">
                              <ShieldCheck className="size-3" />
                              只读排查
                            </span>
                          ) : (
                            <span className="inline-flex h-5 items-center gap-1 rounded-full bg-warning-soft px-2 text-micro font-medium text-warning">
                              <ShieldAlert className="size-3" />
                              写入需审批
                            </span>
                          )}
                          <span className={cn('inline-flex h-5 items-center gap-1 rounded-full px-2 text-micro font-medium', scopeBadge.cls)}>
                            {scopeBadge.icon}
                            {scopeBadge.label}
                          </span>
                          {!s.enabled && <Tag className="bg-danger-soft text-danger">已停用</Tag>}
                        </div>

                        <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-caption text-fg-3">
                          <span className="font-mono text-fg-2">
                            {s.username}@{s.host}:{s.port}
                          </span>
                          <span className="inline-flex items-center gap-1">
                            <KeyRound className="size-3" />
                            {AUTH_LABELS[s.auth_type] ?? s.auth_type}
                            {s.auth_type === 'password' && s.has_password ? ' (已加密)' : ''}
                            {s.auth_type === 'key_text' && s.has_private_key ? ' (已加密)' : ''}
                            {s.auth_type === 'key_file' && s.key_path ? ` · ${s.key_path}` : ''}
                          </span>
                          <span className="tabular">超时 {s.timeout_sec}s</span>
                          {(s.extra_blocked?.length ?? 0) > 0 && (
                            <span className="tabular text-warning">额外拦截 {s.extra_blocked.length} 条规则</span>
                          )}
                          {(s.extra_allowed?.length ?? 0) > 0 && (
                            <span className="tabular text-accent">自定义放行 {s.extra_allowed.length} 条</span>
                          )}
                        </div>

                        {s.description && (
                          <p className="mt-2 text-small text-fg-2">{s.description}</p>
                        )}

                        {s.allow_external && s.allowed_chats.length > 0 && (
                          <div className="mt-2 flex flex-wrap items-center gap-1.5">
                            <span className="text-micro text-fg-3">授权会话：</span>
                            {s.allowed_chats.slice(0, 6).map((cid) => (
                              <Tag key={cid} className="max-w-44 truncate">
                                {chatNameById.get(cid) || cid}
                              </Tag>
                            ))}
                            {s.allowed_chats.length > 6 && <Tag>+{s.allowed_chats.length - 6}</Tag>}
                          </div>
                        )}
                      </div>

                      <div className="flex shrink-0 items-center gap-2">
                        <span className="text-caption text-fg-3">{s.enabled ? '已启用' : '已停用'}</span>
                        <Switch
                          checked={s.enabled}
                          disabled={toggling}
                          onChange={(v) => void toggleEnabled(s, v)}
                          label={`启用服务器 ${s.name}`}
                        />
                      </div>
                    </div>

                    {/* 内联连接测试结果 */}
                    {testRes && (
                      <div
                        className={cn(
                          'mt-3 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-sm px-3.5 py-2 text-caption',
                          testRes.ok ? 'bg-success-soft text-success' : 'bg-danger-soft text-danger',
                        )}
                      >
                        {testRes.ok ? <CheckCircle2 className="size-4 shrink-0" /> : <XCircle className="size-4 shrink-0" />}
                        {testRes.ok ? (
                          <>
                            <span className="font-medium">连接正常</span>
                            <span className="tabular font-mono">{testRes.latency_ms}ms</span>
                            {testRes.hostname && <span className="font-mono">host: {testRes.hostname}</span>}
                            {testRes.uname && <span className="min-w-0 truncate font-mono opacity-85">{testRes.uname}</span>}
                          </>
                        ) : (
                          <span className="min-w-0 flex-1 break-words">连接失败：{testRes.error || '请检查网络、端口或认证凭据'}</span>
                        )}
                      </div>
                    )}

                    {/* 操作按钮栏 */}
                    <div className="mt-4 flex flex-wrap items-center justify-end gap-2 border-t border-line-1 pt-3">
                      <Button size="sm" variant="secondary" disabled={testing} onClick={() => void testServer(s)}>
                        {testing ? <Loader2 className="spin" /> : <Wifi />}
                        测试连接
                      </Button>
                      <Button size="sm" variant="secondary" onClick={() => openTerminalFor(s)}>
                        <Terminal />
                        排查
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => openEdit(s)}>
                        <Pencil />
                        编辑
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => setDeletingServer(s)}>
                        <Trash2 />
                        删除
                      </Button>
                    </div>
                  </Card>
                )
              })}
            </div>
          )
        )}

        {/* ==================== Tab 2: 命令审批 ==================== */}
        {tab === 'approvals' && (
          approvals === null ? (
            <Card className="h-44 animate-pulse" />
          ) : approvals.length === 0 ? (
            <Card>
              <Empty
                icon={<ShieldCheck />}
                title={approvalFilter === 'pending' ? '当前没有待审批的 SSH 命令' : '暂无 SSH 命令审批记录'}
              >
                {approvalFilter === 'pending'
                  ? '当服务器处于「写入需审批」模式且 Agent 尝试执行变更命令时，请求会暂挂在此等待您的人工确认。'
                  : '历史审批和拒绝记录都会按时间倒序保留在这里。'}
              </Empty>
            </Card>
          ) : (
            <div className="flex flex-col gap-3">
              {approvals.map((item) => {
                const st = approvalStatusMeta(item.status)
                const risk = riskMeta(item.risk)
                const isBusy = Boolean(approvalBusy[item.id])
                const isPending = item.status === 'pending'
                return (
                  <Card
                    key={item.id}
                    className={cn('p-5', isPending && 'ring-1 ring-warning/35 ring-inset')}
                  >
                    <div className="flex flex-wrap items-center gap-2 text-caption">
                      <span className={cn('inline-flex h-5 items-center rounded-full px-2 text-micro font-medium', st.cls)}>
                        {st.label}
                      </span>
                      <span className={cn('inline-flex h-5 items-center rounded-full px-2 text-micro font-medium', risk.cls)}>
                        {risk.label}
                      </span>
                      <span className="inline-flex items-center gap-1 text-small font-medium text-fg-1">
                        <Server className="size-3.5 text-fg-3" />
                        {item.server_name || item.server_id}
                      </span>
                      <Tag className="font-mono">{item.server_id}</Tag>
                      {(item.chat_name || item.chat_id) && (
                        item.chat_id ? (
                          <Link
                            to={`${accountRoute}/chats/${enc(item.chat_id)}`}
                            className="text-fg-2 no-underline hover:text-accent"
                          >
                            {item.chat_name || item.chat_id}
                          </Link>
                        ) : (
                          <span className="text-fg-2">{item.chat_name}</span>
                        )
                      )}
                      {item.sender && <span className="text-fg-3">· {item.sender}</span>}
                      <span className="tabular ml-auto text-fg-4">
                        提交 {fmtTime(item.created_at)}
                        {item.decided_at > 0 ? ` · 处理 ${fmtTime(item.decided_at)}` : ''}
                      </span>
                    </div>

                    <div className="relative mt-3">
                      <pre className="overflow-x-auto rounded-sm bg-terminal px-3.5 py-2.5 pr-10 font-mono text-caption text-terminal-fg">
                        <code>$ {item.command}</code>
                      </pre>
                      <button
                        type="button"
                        aria-label="复制命令"
                        onClick={() => copyText(item.command, '已复制命令')}
                        className="press absolute top-2 right-2 grid size-6 place-items-center rounded-xs text-terminal-fg/60 hover:bg-fill-3 hover:text-terminal-fg"
                      >
                        <Copy className="size-3.5" />
                      </button>
                    </div>

                    {item.reason && (
                      <div className="mt-2 flex items-start gap-1.5 text-caption text-warning">
                        <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
                        <span>拦截说明：{item.reason}</span>
                      </div>
                    )}

                    {!isPending && (item.status === 'approved' || item.status === 'failed') && (
                      <div className="mt-2.5 flex flex-wrap items-center gap-2 text-caption text-fg-3">
                        <span
                          className={cn(
                            'tabular inline-flex h-5 items-center rounded-full px-2 font-mono text-micro font-medium',
                            item.exit_code === 0 ? 'bg-success-soft text-success' : 'bg-danger-soft text-danger',
                          )}
                        >
                          exit {item.exit_code}
                        </span>
                      </div>
                    )}

                    {item.error && (
                      <div className="mt-2 rounded-sm bg-danger-soft px-3 py-2 text-caption text-danger">
                        {item.error}
                      </div>
                    )}

                    {item.output_preview && (
                      <pre className="mt-2 max-h-48 overflow-auto rounded-sm bg-fill-2 px-3.5 py-2.5 font-mono text-caption whitespace-pre-wrap break-all text-fg-2">
                        {item.output_preview}
                      </pre>
                    )}

                    {isPending && (
                      <div className="mt-4 flex flex-wrap items-center justify-end gap-2 border-t border-line-1 pt-3">
                        <Button size="sm" variant="ghost" disabled={isBusy} onClick={() => void doReject(item)}>
                          <X />
                          拒绝
                        </Button>
                        <Button size="sm" variant="primary" disabled={isBusy} onClick={() => setConfirmApprove(item)}>
                          {isBusy ? <Loader2 className="spin" /> : <Check />}
                          批准并执行
                        </Button>
                      </div>
                    )}
                  </Card>
                )
              })}
            </div>
          )
        )}

        {/* ==================== Tab 3: 安全排查终端 ==================== */}
        {tab === 'terminal' && (
          !servers || servers.length === 0 ? (
            <Card>
              <Empty icon={<Terminal />} title="暂无可用服务器">
                请先在「服务器列表」中添加至少一台 SSH 服务器，即可在此进行只读诊断或受控命令排查。
                <div className="mt-4">
                  <Button variant="primary" onClick={openCreate}>
                    <Plus />
                    添加服务器
                  </Button>
                </div>
              </Empty>
            </Card>
          ) : (
            <div className="flex flex-col gap-4">
              <Card className="p-5">
                {/* 服务器选择 + 信息 */}
                <div className="flex flex-wrap items-center gap-3">
                  <label className="flex items-center gap-2 text-small font-medium text-fg-1">
                    <Server className="size-4 text-fg-3" />
                    目标服务器
                    <select
                      value={termServerId}
                      onChange={(e) => setTermServerId(e.target.value)}
                      className="h-9 min-w-52 rounded-sm bg-fill-2 px-3 text-small text-fg-1 outline-none ring-1 ring-line-2 ring-inset focus:ring-accent-ring"
                    >
                      {servers.map((s) => (
                        <option key={s.id} value={s.id}>
                          {s.name} ({s.id}){!s.enabled ? ' [已停用]' : ''}
                        </option>
                      ))}
                    </select>
                  </label>

                  {selectedServer && (
                    <div className="flex flex-wrap items-center gap-2 text-caption text-fg-3">
                      <span className="font-mono text-fg-2">
                        {selectedServer.username}@{selectedServer.host}:{selectedServer.port}
                      </span>
                      {selectedServer.mode === 'readonly' ? (
                        <span className="inline-flex h-5 items-center gap-1 rounded-full bg-success-soft px-2 text-micro font-medium text-success">
                          <ShieldCheck className="size-3" />
                          只读排查
                        </span>
                      ) : (
                        <span className="inline-flex h-5 items-center gap-1 rounded-full bg-warning-soft px-2 text-micro font-medium text-warning">
                          <ShieldAlert className="size-3" />
                          写入需审批
                        </span>
                      )}
                      {!selectedServer.enabled && <Tag className="bg-danger-soft text-danger">已停用</Tag>}
                    </div>
                  )}
                </div>

                {/* 常用只读诊断快捷按钮 */}
                <div className="mt-3.5 flex flex-wrap items-center gap-1.5">
                  <span className="mr-1 text-caption text-fg-3">快捷诊断：</span>
                  {PRESET_COMMANDS.map((p) => (
                    <button
                      key={p.cmd}
                      type="button"
                      onClick={() => setCommand(p.cmd)}
                      className={cn(
                        'press inline-flex h-7 items-center rounded-full px-3 text-caption font-medium transition-colors',
                        command.trim() === p.cmd
                          ? 'bg-accent-soft text-accent ring-1 ring-accent-ring ring-inset'
                          : 'bg-fill-2 text-fg-2 hover:bg-fill-3 hover:text-fg-1',
                      )}
                    >
                      {p.label}
                    </button>
                  ))}
                </div>

                {/* 命令输入栏 */}
                <div className="mt-3.5 flex flex-wrap items-center gap-2">
                  <div className="relative flex min-w-60 flex-1 items-center rounded-sm bg-fill-2 ring-1 ring-transparent ring-inset transition-shadow focus-within:bg-transparent focus-within:ring-accent-ring">
                    <span className="pl-3 font-mono text-small font-medium text-fg-3 select-none">$</span>
                    <input
                      value={command}
                      onChange={(e) => setCommand(e.target.value)}
                      onKeyDown={onCommandKeyDown}
                      placeholder="输入待执行的 Linux 排查命令，例如 df -h 或 tail -n 50 /var/log/nginx/error.log"
                      autoComplete="off"
                      spellCheck={false}
                      className="h-10 min-w-0 flex-1 bg-transparent px-2.5 font-mono text-small text-fg-1 outline-none placeholder:font-sans placeholder:text-fg-4"
                    />
                    {command && (
                      <button
                        type="button"
                        aria-label="清空命令"
                        onClick={() => setCommand('')}
                        className="press mr-1.5 grid size-6 place-items-center rounded-full text-fg-3 hover:bg-fill-3 hover:text-fg-1"
                      >
                        <X className="size-3.5" />
                      </button>
                    )}
                  </div>
                  <Button
                    variant="primary"
                    disabled={
                      !selectedServer ||
                      !selectedServer.enabled ||
                      !command.trim() ||
                      execRunning ||
                      matchedGuard?.action === 'deny'
                    }
                    onClick={() => void runExec(false)}
                  >
                    {execRunning ? <Loader2 className="spin" /> : <Play />}
                    执行
                  </Button>
                </div>

                {/* 实时安全预检反馈条 */}
                <div className="mt-3 min-h-7">
                  {!command.trim() ? (
                    <span className="text-caption text-fg-4">
                      输入命令时将实时调用防火墙进行只读白名单与高危拦截预检。
                    </span>
                  ) : guardChecking && !matchedGuard ? (
                    <span className="inline-flex items-center gap-1.5 text-caption text-fg-3">
                      <Loader2 className="spin size-3.5" />
                      正在进行安全防火墙预检…
                    </span>
                  ) : matchedGuard ? (
                    <div className="flex flex-wrap items-center gap-2">
                      {matchedGuard.action === 'allow' && (
                        <span className="inline-flex h-6 items-center gap-1 rounded-full bg-success-soft px-2.5 text-caption font-medium text-success">
                          ✓ 只读放行
                        </span>
                      )}
                      {matchedGuard.action === 'require_approval' && (
                        <span className="inline-flex h-6 items-center gap-1 rounded-full bg-warning-soft px-2.5 text-caption font-medium text-warning">
                          ⚠ 需人工审批
                        </span>
                      )}
                      {matchedGuard.action === 'deny' && (
                        <span className="inline-flex h-6 items-center gap-1 rounded-full bg-danger-soft px-2.5 text-caption font-medium text-danger">
                          ✕ 高危硬拦截
                        </span>
                      )}
                      {matchedGuard.action !== 'allow' && (
                        <span className={cn('inline-flex h-5 items-center rounded-full px-2 text-micro font-medium', riskMeta(matchedGuard.risk).cls)}>
                          {riskMeta(matchedGuard.risk).label}
                        </span>
                      )}
                      {matchedGuard.reason && (
                        <span className={cn('text-caption', matchedGuard.action === 'deny' ? 'text-danger' : matchedGuard.action === 'require_approval' ? 'text-warning' : 'text-fg-3')}>
                          {matchedGuard.reason}
                        </span>
                      )}
                      {matchedGuard.matched && (
                        <Tag className="font-mono">命中: {matchedGuard.matched}</Tag>
                      )}
                      {guardChecking && <Loader2 className="spin size-3.5 text-fg-4" />}
                    </div>
                  ) : null}
                </div>

                {/* 变更命令二次确认横幅（控制台显式确认 bypass_approval: true 或审批已有 approval_id） */}
                {selectedServer &&
                  selectedServer.enabled &&
                  (() => {
                    const activeApproval: PendingBypassCmd | null =
                      pendingBypassCmd && pendingBypassCmd.serverId === selectedServer.id
                        ? pendingBypassCmd
                        : matchedGuard?.action === 'require_approval' && command.trim()
                          ? {
                              serverId: selectedServer.id,
                              command: command.trim(),
                              risk: matchedGuard.risk || 'high',
                              reason: matchedGuard.reason || '检测到运维变更命令，需人工确认后方可执行',
                            }
                          : null
                    if (!activeApproval) return null
                    return (
                      <div className="mt-3 flex flex-wrap items-center justify-between gap-3 rounded-md bg-warning-soft/60 px-4 py-3 ring-1 ring-warning/35 ring-inset">
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-2 text-small font-medium text-warning">
                            <AlertTriangle className="size-4 shrink-0" />
                            <span>
                              {activeApproval.approvalId
                                ? `待审批变更命令 #${activeApproval.approvalId}`
                                : '变更命令需人工确认'}
                            </span>
                            <span className={cn('inline-flex h-5 items-center rounded-full px-2 text-micro font-medium', riskMeta(activeApproval.risk).cls)}>
                              {riskMeta(activeApproval.risk).label}
                            </span>
                          </div>
                          {activeApproval.approvalId && (
                            <code className="mt-1 block truncate font-mono text-caption text-fg-1">
                              $ {activeApproval.command}
                            </code>
                          )}
                          <p className="mt-1 text-caption text-fg-2">{activeApproval.reason}</p>
                        </div>
                        <div className="flex shrink-0 items-center gap-2">
                          {pendingBypassCmd && (
                            <Button
                              size="sm"
                              variant="ghost"
                              disabled={execRunning}
                              onClick={() => void cancelTerminalApproval(activeApproval)}
                            >
                              取消
                            </Button>
                          )}
                          <Button
                            size="sm"
                            variant="danger"
                            disabled={execRunning}
                            onClick={() => void confirmTerminalApproval(activeApproval)}
                          >
                            {execRunning ? <Loader2 className="spin" /> : <Play />}
                            确认执行该变更命令
                          </Button>
                        </div>
                      </div>
                    )
                  })()}
              </Card>

              {/* 终端输出区 */}
              <div className="overflow-hidden rounded-lg bg-terminal text-terminal-fg shadow-raised">
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line-1 px-4 py-2.5 text-caption">
                  <div className="flex min-w-0 items-center gap-2 font-mono">
                    <Terminal className="size-3.5 shrink-0 text-terminal-ok" />
                    {lastExec ? (
                      <span className="truncate text-terminal-fg/90">
                        [{lastExec.serverName}] $ {lastExec.command}
                      </span>
                    ) : (
                      <span className="text-terminal-fg/60">
                        {selectedServer ? `${selectedServer.username}@${selectedServer.host} · 就绪` : '终端就绪'}
                      </span>
                    )}
                  </div>
                  {lastExec && (
                    <div className="flex shrink-0 items-center gap-2">
                      <span
                        className={cn(
                          'tabular inline-flex h-5 items-center rounded-full px-2 font-mono text-micro font-medium',
                          lastExec.result.ok && lastExec.result.exit_code === 0
                            ? 'bg-success-soft text-terminal-ok'
                            : lastExec.result.decision === 'pending_approval'
                              ? 'bg-warning-soft text-warning'
                              : 'bg-danger-soft text-danger',
                        )}
                      >
                        {lastExec.result.decision === 'pending_approval'
                          ? '待确认'
                          : lastExec.result.decision === 'denied' || lastExec.result.decision === 'deny'
                            ? '已拦截'
                            : `exit ${lastExec.result.exit_code}`}
                      </span>
                      <span className="tabular font-mono text-micro text-terminal-fg/60">
                        {fmtMs(lastExec.result.duration_ms)}
                      </span>
                      {lastExec.result.truncated && (
                        <span className="rounded-full bg-warning-soft px-2 py-0.5 text-micro font-medium text-warning">
                          输出已截断
                        </span>
                      )}
                      {(lastExec.result.stdout || lastExec.result.stderr) && (
                        <button
                          type="button"
                          onClick={() =>
                            copyText(
                              [lastExec.result.stdout, lastExec.result.stderr].filter(Boolean).join('\n'),
                              '已复制终端输出',
                            )
                          }
                          className="press inline-flex h-6 items-center gap-1 rounded-xs px-2 text-micro text-terminal-fg/70 hover:bg-fill-3 hover:text-terminal-fg"
                        >
                          <Copy className="size-3" />
                          复制
                        </button>
                      )}
                    </div>
                  )}
                </div>

                <div className="max-h-[460px] min-h-56 overflow-auto p-4 font-mono text-caption leading-relaxed">
                  {execRunning ? (
                    <div className="flex items-center gap-2 text-terminal-fg/70">
                      <Loader2 className="spin size-4" />
                      <span>正在通过 SSH 远程执行，请稍候…</span>
                    </div>
                  ) : !lastExec ? (
                    <div className="text-terminal-fg/50">
                      选择一个快捷诊断命令或在上方输入只读排查命令后点击「执行」。所有输出都会自动脱敏私钥与凭据字段。
                      <span className="terminal-caret" aria-hidden="true" />
                    </div>
                  ) : (
                    <div className="flex flex-col gap-3">
                      {lastExec.result.error && (
                        <div className="rounded-xs bg-danger-soft px-3 py-2 text-danger">
                          {lastExec.result.error}
                        </div>
                      )}
                      {lastExec.result.stdout && (
                        <pre className="m-0 whitespace-pre-wrap break-all text-terminal-fg">
                          {lastExec.result.stdout}
                        </pre>
                      )}
                      {lastExec.result.stderr && (
                        <div>
                          <div className="mb-1 text-micro font-medium text-warning">stderr</div>
                          <pre className="m-0 whitespace-pre-wrap break-all text-danger">
                            {lastExec.result.stderr}
                          </pre>
                        </div>
                      )}
                      {!lastExec.result.stdout && !lastExec.result.stderr && !lastExec.result.error && (
                        <div className="text-terminal-fg/50">(命令执行完成，无标准输出)</div>
                      )}
                    </div>
                  )}
                </div>
              </div>

              {/* 本次会话执行记录 */}
              {termHistory.length > 1 && (
                <Card className="overflow-hidden">
                  <div className="flex items-center justify-between px-5 pt-3.5 pb-2">
                    <span className="text-small font-medium text-fg-1">本次排查记录</span>
                    <span className="tabular text-caption text-fg-3">最近 {termHistory.length} 条</span>
                  </div>
                  <ul className="divide-y divide-line-1">
                    {termHistory.map((h) => {
                      const active = lastExec?.key === h.key
                      const dec = decisionMeta(h.result.decision)
                      return (
                        <li key={h.key}>
                          <button
                            type="button"
                            onClick={() => {
                              setLastExec(h)
                              setCommand(h.command)
                              setTermServerId(h.serverId)
                            }}
                            className={cn(
                              'flex w-full items-center gap-3 px-5 py-2 text-left transition-colors hover:bg-fill-1',
                              active && 'bg-fill-1',
                            )}
                          >
                            <span className={cn('inline-flex h-5 shrink-0 items-center rounded-full px-2 text-micro font-medium', dec.cls)}>
                              {dec.label}
                            </span>
                            <Tag className="shrink-0 font-mono">{h.serverId}</Tag>
                            <span className="min-w-0 flex-1 truncate font-mono text-caption text-fg-1">$ {h.command}</span>
                            <span className="tabular shrink-0 font-mono text-micro text-fg-3">
                              exit {h.result.exit_code} · {fmtMs(h.result.duration_ms)}
                            </span>
                            <span className="tabular shrink-0 text-micro text-fg-4">{fmtTime(h.ts)}</span>
                          </button>
                        </li>
                      )
                    })}
                  </ul>
                </Card>
              )}
            </div>
          )
        )}

        {/* ==================== Tab 4: 审计日志 ==================== */}
        {tab === 'audit' && (
          auditLogs === null ? (
            <Card className="h-56 animate-pulse" />
          ) : auditLogs.length === 0 ? (
            <Card>
              <Empty icon={<Clock />} title="暂无 SSH 审计日志">
                通过 Agent、控制台安全终端或命令审批发起的所有远程调用（包括被防火墙拦截的命令）都会完整记录在此。
              </Empty>
            </Card>
          ) : (
            <Card className="overflow-hidden">
              <div className="hidden grid-cols-[96px_124px_76px_1fr_92px_72px] items-center gap-3 border-b border-line-1 bg-fill-1 px-4 py-2 text-micro font-medium text-fg-3 md:grid">
                <span>时间</span>
                <span>服务器 / 来源</span>
                <span>发起人</span>
                <span>命令</span>
                <span>判定</span>
                <span className="text-right">耗时</span>
              </div>
              <ul className="divide-y divide-line-1">
                {auditLogs.map((log) => {
                  const dec = decisionMeta(log.decision)
                  const risk = riskMeta(log.risk)
                  const expanded = Boolean(expandedAudit[log.id])
                  const hasDetail = Boolean(log.output_preview || log.error || log.reason || log.command.length > 48)
                  return (
                    <li key={log.id}>
                      <button
                        type="button"
                        onClick={() =>
                          setExpandedAudit((cur) => ({ ...cur, [log.id]: !cur[log.id] }))
                        }
                        className="flex w-full flex-col gap-1.5 px-4 py-3 text-left transition-colors hover:bg-fill-1 md:grid md:grid-cols-[96px_124px_76px_1fr_92px_72px] md:items-center md:gap-3"
                      >
                        <div className="flex items-center gap-1.5 text-caption text-fg-3">
                          {hasDetail ? (
                            expanded ? <ChevronDown className="size-3.5 shrink-0" /> : <ChevronRight className="size-3.5 shrink-0" />
                          ) : (
                            <span className="size-3.5 shrink-0" />
                          )}
                          <span className="tabular truncate">{fmtTime(log.created_at)}</span>
                        </div>

                        <div className="flex min-w-0 items-center gap-1.5 md:flex-col md:items-start md:gap-0.5">
                          <span className="max-w-full truncate text-small font-medium text-fg-1">
                            {log.server_name || log.server_id}
                          </span>
                          <Tag className="shrink-0">{SOURCE_LABELS[log.source] ?? log.source}</Tag>
                        </div>

                        <div className="min-w-0 truncate text-caption text-fg-2" title={[log.chat_name || log.chat_id, log.sender].filter(Boolean).join(' · ')}>
                          {log.sender || log.chat_name || '控制台'}
                        </div>

                        <div className="min-w-0">
                          <div className="truncate font-mono text-caption text-fg-1" title={log.command}>
                            $ {log.command}
                          </div>
                          {log.reason && (
                            <div className="mt-0.5 truncate text-micro text-fg-3">{log.reason}</div>
                          )}
                        </div>

                        <div className="flex flex-wrap items-center gap-1">
                          <span className={cn('inline-flex h-5 items-center rounded-full px-2 text-micro font-medium', dec.cls)}>
                            {dec.label}
                          </span>
                          {(log.risk === 'high' || log.risk === 'critical') && (
                            <span className={cn('inline-flex h-4 items-center rounded-full px-1.5 text-micro font-medium', risk.cls)}>
                              {risk.label}
                            </span>
                          )}
                        </div>

                        <div className="tabular text-right font-mono text-caption text-fg-3">
                          {log.duration_ms > 0 ? fmtMs(log.duration_ms) : '—'}
                        </div>
                      </button>

                      {expanded && (
                        <div className="flex flex-col gap-2.5 border-t border-line-1 bg-fill-1 px-5 py-3.5 text-caption">
                          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-fg-3">
                            <span>服务器：{log.server_name || log.server_id} ({log.server_id})</span>
                            <span>来源：{SOURCE_LABELS[log.source] ?? log.source}</span>
                            {(log.chat_name || log.chat_id) && (
                              <span>
                                会话：
                                {log.chat_id ? (
                                  <Link to={`${accountRoute}/chats/${enc(log.chat_id)}`} className="text-accent no-underline hover:underline">
                                    {log.chat_name || log.chat_id}
                                  </Link>
                                ) : (
                                  log.chat_name
                                )}
                              </span>
                            )}
                            {log.sender && <span>触发者：{log.sender}</span>}
                            <span className="tabular font-mono">exit {log.exit_code}</span>
                            <span className="tabular font-mono">耗时 {fmtMs(log.duration_ms)}</span>
                          </div>

                          <pre className="m-0 overflow-x-auto rounded-sm bg-terminal px-3.5 py-2 font-mono text-caption text-terminal-fg">
                            <code>$ {log.command}</code>
                          </pre>

                          {log.reason && (
                            <div className="text-fg-2">
                              <span className="font-medium text-fg-1">防火墙说明：</span>
                              {log.reason}
                            </div>
                          )}

                          {log.error && (
                            <div className="rounded-sm bg-danger-soft px-3 py-2 text-danger">
                              {log.error}
                            </div>
                          )}

                          {log.output_preview && (
                            <div>
                              <div className="mb-1 text-micro font-medium text-fg-3">输出摘要（已自动脱敏）</div>
                              <pre className="m-0 max-h-52 overflow-auto rounded-sm bg-terminal px-3.5 py-2.5 font-mono text-caption whitespace-pre-wrap break-all text-terminal-fg">
                                {log.output_preview}
                              </pre>
                            </div>
                          )}
                        </div>
                      )}
                    </li>
                  )
                })}
              </ul>
            </Card>
          )
        )}
      </div>

      {/* ==================== 添加 / 编辑服务器弹窗 ==================== */}
      <Dialog
        open={dialogOpen}
        onClose={() => setDialogOpen(false)}
        title={editingServer ? `编辑服务器 · ${editingServer.name}` : '添加 SSH 服务器'}
        width="max-w-2xl"
      >
        <div className="flex flex-col gap-4">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="显示名称">
              <Input
                value={form.name}
                maxLength={60}
                onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
                placeholder="例如：生产 API 节点 1"
              />
            </Field>
            <Field
              label="服务器别名 (ID)"
              hint={editingServer ? '别名创建后不可修改' : 'Agent 调用时的短标识，留空自动生成；仅字母/数字/-/_'}
            >
              <Input
                value={form.id}
                maxLength={40}
                disabled={Boolean(editingServer)}
                onChange={(e) => setForm((f) => ({ ...f, id: e.target.value }))}
                placeholder="例如：prod-api-1"
                className="font-mono"
              />
            </Field>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[1fr_96px_140px]">
            <Field label="主机地址 (IP / 域名)">
              <Input
                value={form.host}
                maxLength={255}
                onChange={(e) => setForm((f) => ({ ...f, host: e.target.value }))}
                placeholder="10.0.1.10 或 srv.internal"
                className="font-mono"
              />
            </Field>
            <Field label="端口">
              <Input
                type="number"
                min={1}
                max={65535}
                value={form.port}
                onChange={(e) => setForm((f) => ({ ...f, port: e.target.value }))}
                className="tabular font-mono"
              />
            </Field>
            <Field label="用户名">
              <Input
                value={form.username}
                maxLength={64}
                onChange={(e) => setForm((f) => ({ ...f, username: e.target.value }))}
                placeholder="root"
                className="font-mono"
              />
            </Field>
          </div>

          {/* 认证方式 */}
          <div className="flex flex-col gap-3 rounded-md bg-fill-1 p-3.5 ring-1 ring-line-1 ring-inset">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-small font-medium text-fg-1">SSH 认证凭据</span>
              <Seg<SshServer['auth_type']>
                value={form.auth_type}
                onChange={(v) => setForm((f) => ({ ...f, auth_type: v }))}
                options={[
                  { value: 'password', label: '密码' },
                  { value: 'key_file', label: '密钥文件' },
                  { value: 'key_text', label: '粘贴私钥' },
                ]}
              />
            </div>

            {form.auth_type === 'password' && (
              <Field
                label={
                  <span className="flex items-center gap-2">
                    登录密码
                    {editingServer?.has_password && <Tag className="bg-success-soft text-success">已加密保存</Tag>}
                  </span>
                }
              >
                <Input
                  type="password"
                  value={form.password}
                  maxLength={1000}
                  onChange={(e) => setForm((f) => ({ ...f, password: e.target.value }))}
                  placeholder={editingServer?.has_password ? '留空保持原密钥/密码不变' : '输入 SSH 登录密码'}
                />
              </Field>
            )}

            {form.auth_type === 'key_file' && (
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <Field label="本机私钥文件路径">
                  <Input
                    value={form.key_path}
                    maxLength={500}
                    onChange={(e) => setForm((f) => ({ ...f, key_path: e.target.value }))}
                    placeholder="~/.ssh/id_ed25519"
                    className="font-mono"
                  />
                </Field>
                <Field
                  label={
                    <span className="flex items-center gap-2">
                      私钥口令 (可选)
                      {editingServer?.has_passphrase && <Tag className="bg-success-soft text-success">已保存</Tag>}
                    </span>
                  }
                >
                  <Input
                    type="password"
                    value={form.passphrase}
                    maxLength={1000}
                    onChange={(e) => setForm((f) => ({ ...f, passphrase: e.target.value }))}
                    placeholder={editingServer?.has_passphrase ? '留空保持原密钥/密码不变' : '无口令则留空'}
                  />
                </Field>
              </div>
            )}

            {form.auth_type === 'key_text' && (
              <div className="flex flex-col gap-3">
                <Field
                  label={
                    <span className="flex items-center gap-2">
                      私钥内容 (PEM / OpenSSH)
                      {editingServer?.has_private_key && <Tag className="bg-success-soft text-success">已加密保存</Tag>}
                    </span>
                  }
                >
                  <Textarea
                    rows={4}
                    value={form.private_key}
                    maxLength={20000}
                    onChange={(e) => setForm((f) => ({ ...f, private_key: e.target.value }))}
                    placeholder={
                      editingServer?.has_private_key
                        ? '留空保持原密钥/密码不变'
                        : '-----BEGIN OPENSSH PRIVATE KEY-----\n...'
                    }
                    className="font-mono text-caption"
                  />
                </Field>
                <Field
                  label={
                    <span className="flex items-center gap-2">
                      私钥口令 (可选)
                      {editingServer?.has_passphrase && <Tag className="bg-success-soft text-success">已保存</Tag>}
                    </span>
                  }
                >
                  <Input
                    type="password"
                    value={form.passphrase}
                    maxLength={1000}
                    onChange={(e) => setForm((f) => ({ ...f, passphrase: e.target.value }))}
                    placeholder={editingServer?.has_passphrase ? '留空保持原密钥/密码不变' : '无口令则留空'}
                  />
                </Field>
              </div>
            )}
          </div>

          <Field
            label="用途与环境说明"
            hint="Agent 提示词中仅包含别名、名称、安全模式与该说明，绝不暴露主机 IP、用户名或任何凭据。"
          >
            <Input
              value={form.description}
              maxLength={500}
              onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
              placeholder="例如：华东区订单服务与 Nginx 网关，用于日常日志与容器状态排查"
            />
          </Field>

          {/* 安全策略 */}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[1fr_140px]">
            <div className="flex flex-col gap-1.5">
              <span className="text-small font-medium text-fg-1">安全隔离模式</span>
              <div>
                <Seg<SshServer['mode']>
                  value={form.mode}
                  onChange={(v) => setForm((f) => ({ ...f, mode: v }))}
                  options={[
                    { value: 'readonly', label: '只读排查' },
                    { value: 'confirm_write', label: '写入需审批' },
                  ]}
                />
              </div>
              <span className="text-caption text-fg-3">
                {form.mode === 'readonly'
                  ? '严格白名单仅放行只读诊断命令，所有写入、提权、重定向与高危命令一律硬拦截。'
                  : '只读命令直接放行；运维变更需控制台人工审批执行；毁灭性高危命令始终硬拦截不可绕过。'}
              </span>
            </div>
            <Field label="命令超时 (秒)" hint="范围 5~60 秒">
              <Input
                type="number"
                min={5}
                max={60}
                value={form.timeout_sec}
                onChange={(e) => setForm((f) => ({ ...f, timeout_sec: e.target.value }))}
                className="tabular font-mono"
              />
            </Field>
          </div>

          {/* 开关与外部会话范围 */}
          <div className="divide-y divide-line-1 rounded-md bg-fill-1 px-4 ring-1 ring-line-1 ring-inset">
            <SwitchRow
              title="启用该服务器"
              hint="停用后 Agent 和排查终端均无法连接此服务器"
              checked={form.enabled}
              onChange={(v) => setForm((f) => ({ ...f, enabled: v }))}
            />
            <SwitchRow
              title="允许外部会话调用"
              hint="默认关闭（仅你自己与机器人自聊可用）。开启后可按群聊/私聊细粒度授权"
              checked={form.allow_external}
              onChange={(v) => setForm((f) => ({ ...f, allow_external: v }))}
            />
            {form.allow_external && (
              <div className="py-3">
                <ChatMultiSelect
                  chats={chats}
                  selectedIds={form.allowed_chats}
                  onChange={(next) => setForm((f) => ({ ...f, allowed_chats: next }))}
                />
              </div>
            )}
          </div>

          {/* 已内置默认安全拦截规则（可折叠） */}
          <div className="overflow-hidden rounded-md bg-fill-1 ring-1 ring-line-1 ring-inset">
            <button
              type="button"
              aria-expanded={builtinRulesOpen}
              onClick={() => setBuiltinRulesOpen((v) => !v)}
              className="flex w-full items-center justify-between gap-3 px-4 py-3 text-left transition-colors hover:bg-fill-2"
            >
              <span className="flex min-w-0 items-center gap-2">
                <ShieldCheck className="size-4 shrink-0 text-success" />
                <span className="text-small font-medium text-fg-1">
                  已内置默认安全拦截规则（无需手动填写即生效）
                </span>
              </span>
              <span className="flex shrink-0 items-center gap-1.5 text-caption text-fg-3">
                <span>{builtinRulesOpen ? '收起' : '查看 3 层防护'}</span>
                {builtinRulesOpen ? <ChevronDown className="size-4" /> : <ChevronRight className="size-4" />}
              </span>
            </button>
            {builtinRulesOpen && (
              <div className="flex flex-col gap-2.5 border-t border-line-1 px-4 py-3 text-caption leading-relaxed text-fg-2">
                <div className="flex flex-col gap-1">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="inline-flex h-5 items-center rounded-full bg-danger-soft px-2 text-micro font-medium text-danger">
                      1. 绝对高危硬拦截
                    </span>
                    <span className="text-micro text-fg-3">所有模式不可绕过</span>
                  </div>
                  <p className="m-0">
                    <RuleCode>rm -rf /</RuleCode> 及关键系统路径（含 <RuleCode>..</RuleCode> 穿越）、
                    <RuleCode>mkfs</RuleCode>/<RuleCode>dd</RuleCode>/<RuleCode>fdisk</RuleCode>、
                    <RuleCode>shutdown</RuleCode>/<RuleCode>reboot</RuleCode>、
                    <RuleCode>curl | bash</RuleCode>、<RuleCode>crontab -r</RuleCode>、
                    <RuleCode>iptables -F</RuleCode>、<RuleCode>DROP DATABASE/TABLE</RuleCode>、
                    <RuleCode>FLUSHALL</RuleCode> 等。
                  </p>
                </div>

                <div className="flex flex-col gap-1 border-t border-line-1 pt-2.5">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="inline-flex h-5 items-center rounded-full bg-warning-soft px-2 text-micro font-medium text-warning">
                      2. 敏感凭据防泄露
                    </span>
                    <span className="text-micro text-fg-3">所有模式禁止读取</span>
                  </div>
                  <p className="m-0">
                    <RuleCode>/etc/shadow</RuleCode>、SSH 私钥、
                    <RuleCode>*.pem</RuleCode>/<RuleCode>*.key</RuleCode>、
                    <RuleCode>.env</RuleCode>、<RuleCode>/proc/*/environ</RuleCode>、云/数据库凭证文件。
                  </p>
                </div>

                <div className="flex flex-col gap-1 border-t border-line-1 pt-2.5">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="inline-flex h-5 items-center rounded-full bg-success-soft px-2 text-micro font-medium text-success">
                      3. 只读排查白名单
                    </span>
                    <span className="text-micro text-fg-3">默认</span>
                  </div>
                  <p className="m-0">
                    放行常见 Linux/Docker/Nginx/Systemd/日志查询、递归只读 <RuleCode>docker exec</RuleCode>、纯{' '}
                    <RuleCode>SELECT/SHOW/DESC/EXPLAIN</RuleCode> 查库与只读 <RuleCode>redis-cli</RuleCode>
                    ；拦截写入重定向、子 Shell、解释器与变更操作。
                  </p>
                </div>
              </div>
            )}
          </div>

          <div className="flex flex-col gap-1.5">
            <label htmlFor="ssh-extra-blocked" className="text-small font-medium text-fg-1">
              额外禁止命令规则（自定义黑名单）
            </label>
            <TagInput
              id="ssh-extra-blocked"
              value={form.extra_blocked}
              onChange={(v) => setForm((f) => ({ ...f, extra_blocked: v }))}
              placeholder="输入关键词或正则后回车，如 systemctl stop"
            />
            <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
              <span className="text-micro text-fg-3">常用快速添加：</span>
              {BLOCKED_RULE_PRESETS.map((preset) => {
                const added = form.extra_blocked.some((x) => x === preset || x.trim() === preset.trim())
                return (
                  <button
                    key={preset}
                    type="button"
                    disabled={added}
                    onClick={() => addBlockedPreset(preset)}
                    className={cn(
                      'press inline-flex h-6 items-center gap-1 rounded-full px-2.5 font-mono text-micro font-medium transition-colors',
                      added
                        ? 'bg-fill-1 text-fg-4 ring-1 ring-line-1 ring-inset'
                        : 'bg-fill-2 text-fg-2 hover:bg-fill-3 hover:text-fg-1',
                    )}
                  >
                    {added ? (
                      <>
                        <Check className="size-3 text-success" />
                        <span>{preset.trim()}</span>
                      </>
                    ) : (
                      <span>+ {preset}</span>
                    )}
                  </button>
                )
              })}
            </div>
            <span className="text-caption text-fg-3">
              支持关键词或正则表达式，命中规则的命令在任何模式下都会被硬拦截。
            </span>
          </div>

          <div className="flex flex-col gap-1.5">
            <label htmlFor="ssh-extra-allowed" className="text-small font-medium text-fg-1">
              自定义放行命令前缀（可选）
            </label>
            <TagInput
              id="ssh-extra-allowed"
              value={form.extra_allowed}
              onChange={(v) => setForm((f) => ({ ...f, extra_allowed: v }))}
              placeholder="输入命令或脚本前缀后回车，如 /opt/app/scripts/status.sh"
            />
            <span className="text-caption text-fg-3">
              仅在只读模式下生效，用于放行自定义的只读排查脚本；仍受绝对高危黑名单与敏感文件保护约束。
            </span>
          </div>

          <div className="mt-2 flex justify-end gap-2">
            <Button onClick={() => setDialogOpen(false)}>取消</Button>
            <Button variant="primary" disabled={saving} onClick={() => void submitServer()}>
              {saving && <Loader2 className="spin" />}
              {editingServer ? '保存修改' : '添加服务器'}
            </Button>
          </div>
        </div>
      </Dialog>

      {/* 删除服务器确认 */}
      <Confirm
        open={Boolean(deletingServer)}
        onClose={() => setDeletingServer(null)}
        title="删除 SSH 服务器"
        body={
          deletingServer ? (
            <>
              确定要删除服务器 <b className="font-medium text-fg-1">{deletingServer.name}</b>（
              <code className="font-mono text-caption">{deletingServer.id}</code>）及其加密凭据吗？历史审计日志不会被删除。
            </>
          ) : null
        }
        ok="确认删除"
        onOk={() => void deleteServer()}
      />

      {/* 批准执行变更命令确认 */}
      <Dialog
        open={Boolean(confirmApprove)}
        onClose={() => setConfirmApprove(null)}
        title="确认批准并执行 SSH 命令"
        width="max-w-lg"
      >
        {confirmApprove && (
          <div className="flex flex-col gap-3">
            <p className="text-body text-fg-2">
              即将在服务器 <b className="font-medium text-fg-1">{confirmApprove.server_name || confirmApprove.server_id}</b>（
              <code className="font-mono text-caption">{confirmApprove.server_id}</code>）上执行以下变更命令：
            </p>
            <pre className="m-0 overflow-x-auto rounded-sm bg-terminal px-3.5 py-2.5 font-mono text-caption text-terminal-fg">
              <code>$ {confirmApprove.command}</code>
            </pre>
            <div className="flex flex-wrap items-center gap-2 text-caption">
              <span className={cn('inline-flex h-5 items-center rounded-full px-2 text-micro font-medium', riskMeta(confirmApprove.risk).cls)}>
                {riskMeta(confirmApprove.risk).label}
              </span>
              {confirmApprove.reason && <span className="text-warning">{confirmApprove.reason}</span>}
            </div>
            <div className="mt-3 flex justify-end gap-2">
              <Button onClick={() => setConfirmApprove(null)}>取消</Button>
              <Button variant="danger" onClick={() => void doApprove(confirmApprove)}>
                确认执行
              </Button>
            </div>
          </div>
        )}
      </Dialog>
    </div>
  )
}
