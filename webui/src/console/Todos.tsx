import {
  AlertTriangle, ArrowUpRight, CalendarClock, Check, CheckCircle2,
  ChevronDown, Clock, ListTodo, Loader2, Pencil, Plus, RotateCcw,
  Search, Sparkles, Trash2, XCircle,
} from 'lucide-react'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { type Account, type Chat, type TodoItem, type TodosResponse, api, enc } from '../api'
import { Link } from '../router'
import {
  Button, Card, Confirm, Dialog, Empty, Field, Input, MenuContent,
  MenuItem, MenuRoot, MenuTrigger, Seg, Tag, Textarea, Tip,
  attempt, cn, fmtTime, isActive, toast, usePoll,
} from '../ui'

type StatusFilter = 'pending_confirm' | 'open' | 'snoozed' | 'done' | 'ignored' | 'all'
type RoleFilter = 'all' | TodoItem['role']

const STATUS_META: Record<TodoItem['status'], { label: string; cls: string }> = {
  pending_confirm: { label: '待确认', cls: 'bg-accent-soft text-accent' },
  open: { label: '待处理', cls: 'bg-fill-2 text-fg-2' },
  snoozed: { label: '已延期', cls: 'bg-warning-soft text-warning' },
  done: { label: '已完成', cls: 'bg-success-soft text-success' },
  ignored: { label: '已忽略', cls: 'bg-fill-1 text-fg-3' },
}

const ROLE_META: Record<TodoItem['role'], { label: string; cls: string }> = {
  assigned_to_me: { label: '别人交代', cls: 'bg-accent-soft text-accent' },
  my_commitment: { label: '我的承诺', cls: 'bg-success-soft text-success' },
  follow_up: { label: '待跟进', cls: 'bg-warning-soft text-warning' },
}

const PRIORITY_META: Record<TodoItem['priority'], { label: string; dot: string; tag: string; rank: number }> = {
  high: { label: '高', dot: 'bg-danger', tag: 'bg-danger-soft text-danger', rank: 0 },
  medium: { label: '中', dot: 'bg-warning', tag: 'bg-warning-soft text-warning', rank: 1 },
  low: { label: '低', dot: 'bg-fg-4', tag: 'bg-fill-2 text-fg-2', rank: 2 },
}

const STATUS_RANK: Record<TodoItem['status'], number> = {
  pending_confirm: 0,
  open: 1,
  snoozed: 2,
  done: 3,
  ignored: 4,
}

const pad = (n: number) => String(n).padStart(2, '0')

function fmtDue(ts: number): string {
  if (!ts) return ''
  const d = new Date(ts * 1000)
  const now = new Date()
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`
  if (d.toDateString() === now.toDateString()) return `今天 ${hm}`
  const tom = new Date(now)
  tom.setDate(now.getDate() + 1)
  if (d.toDateString() === tom.toDateString()) return `明天 ${hm}`
  const yest = new Date(now)
  yest.setDate(now.getDate() - 1)
  if (d.toDateString() === yest.toDateString()) return `昨天 ${hm}`
  if (d.getFullYear() === now.getFullYear()) return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`
}

function toDatetimeLocal(ts: number): string {
  if (!ts) return ''
  const d = new Date(ts * 1000)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function fromDatetimeLocal(val: string): number {
  if (!val) return 0
  const d = new Date(val)
  const ms = d.getTime()
  return Number.isFinite(ms) && ms > 0 ? Math.floor(ms / 1000) : 0
}

function computeSnooze(preset: '2h' | 'tomorrow9' | '1d'): { due_at: number; due_text: string } {
  const nowSec = Math.floor(Date.now() / 1000)
  if (preset === '2h') {
    const due_at = nowSec + 2 * 3600
    return { due_at, due_text: fmtDue(due_at) }
  }
  if (preset === 'tomorrow9') {
    const d = new Date()
    d.setDate(d.getDate() + 1)
    d.setHours(9, 0, 0, 0)
    const due_at = Math.floor(d.getTime() / 1000)
    return { due_at, due_text: '明天 09:00' }
  }
  const due_at = nowSec + 24 * 3600
  return { due_at, due_text: fmtDue(due_at) }
}

interface FormState {
  title: string
  detail: string
  role: TodoItem['role']
  priority: TodoItem['priority']
  due_text: string
  due_local: string
  status: TodoItem['status']
  source_chat_id: string
  source_sender: string
}

const EMPTY_FORM: FormState = {
  title: '',
  detail: '',
  role: 'assigned_to_me',
  priority: 'medium',
  due_text: '',
  due_local: '',
  status: 'open',
  source_chat_id: '',
  source_sender: '',
}

export function TodosPage({ account: a }: { account: Account }) {
  const [data, setData] = useState<TodosResponse | null>(null)
  const [chats, setChats] = useState<Chat[]>([])
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
  const [roleFilter, setRoleFilter] = useState<RoleFilter>('all')
  const [overdueOnly, setOverdueOnly] = useState(false)
  const [query, setQuery] = useState('')
  const [extracting, setExtracting] = useState(false)
  const [nowSec, setNowSec] = useState(() => Math.floor(Date.now() / 1000))

  const [dialogOpen, setDialogOpen] = useState(false)
  const [editingTodo, setEditingTodo] = useState<TodoItem | null>(null)
  const [form, setForm] = useState<FormState>(EMPTY_FORM)
  const [saving, setSaving] = useState(false)
  const [deleting, setDeleting] = useState<TodoItem | null>(null)

  const base = `/accounts/${enc(a.id)}/todos`

  const load = useCallback(async () => {
    try {
      const qs = new URLSearchParams({ status: statusFilter, role: roleFilter })
      const res = await api<TodosResponse>('GET', `${base}?${qs}`)
      setData(res)
    } catch {
      /* 忽略轮询瞬时错误 */
    }
  }, [base, statusFilter, roleFilter])

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    api<Chat[]>('GET', `/accounts/${enc(a.id)}/chats`)
      .then((list) => setChats(Array.isArray(list) ? list : []))
      .catch(() => {})
  }, [a.id])

  usePoll(() => {
    setNowSec(Math.floor(Date.now() / 1000))
    if (!dialogOpen) void load()
  }, 6000)

  const counts = data?.counts || {}
  const totalCount =
    (counts.pending_confirm || 0) +
    (counts.open || 0) +
    (counts.snoozed || 0) +
    (counts.done || 0) +
    (counts.ignored || 0)
  const overdueCount = counts.overdue || 0

  const isOverdue = useCallback(
    (t: TodoItem) => (t.status === 'open' || t.status === 'snoozed') && t.due_at > 0 && t.due_at < nowSec,
    [nowSec],
  )

  const shownItems = useMemo(() => {
    let list = data?.items || []
    if (overdueOnly) {
      list = list.filter(isOverdue)
    }
    const kw = query.trim().toLowerCase()
    if (kw) {
      list = list.filter(
        (t) =>
          t.title.toLowerCase().includes(kw) ||
          (t.detail || '').toLowerCase().includes(kw) ||
          (t.source_chat_name || '').toLowerCase().includes(kw) ||
          (t.source_sender || '').toLowerCase().includes(kw),
      )
    }
    return [...list].sort((x, y) => {
      const rx = STATUS_RANK[x.status] ?? 9
      const ry = STATUS_RANK[y.status] ?? 9
      if (rx !== ry) return rx - ry
      const ox = isOverdue(x) ? 0 : 1
      const oy = isOverdue(y) ? 0 : 1
      if (ox !== oy) return ox - oy
      const px = PRIORITY_META[x.priority]?.rank ?? 1
      const py = PRIORITY_META[y.priority]?.rank ?? 1
      if (px !== py) return px - py
      return (y.updated_at || y.created_at) - (x.updated_at || x.created_at)
    })
  }, [data, overdueOnly, query, isOverdue])

  const extractFromChats = () => attempt(async () => {
    setExtracting(true)
    try {
      await api('POST', `${base}/extract`)
      toast('已开始从近期聊天提取待办，完成后列表将自动更新')
    } finally {
      setExtracting(false)
    }
  })

  const updateTodo = (id: number, patch: Partial<Pick<TodoItem, 'title' | 'detail' | 'role' | 'priority' | 'due_text' | 'due_at' | 'status'>>, okMsg?: string) =>
    attempt(async () => {
      await api('PUT', `${base}/${id}`, patch)
      await load()
      if (okMsg) toast(okMsg)
    })

  const snoozeTodo = (t: TodoItem, preset: '2h' | 'tomorrow9' | '1d') => {
    const { due_at, due_text } = computeSnooze(preset)
    void updateTodo(t.id, { due_at, due_text, status: 'snoozed' }, `已延期至 ${due_text}`)
  }

  const openCreate = () => {
    setEditingTodo(null)
    setForm(EMPTY_FORM)
    setDialogOpen(true)
  }

  const openEdit = (t: TodoItem) => {
    setEditingTodo(t)
    setForm({
      title: t.title,
      detail: t.detail || '',
      role: t.role,
      priority: t.priority,
      due_text: t.due_text || '',
      due_local: toDatetimeLocal(t.due_at),
      status: t.status,
      source_chat_id: t.source_chat_id || '',
      source_sender: t.source_sender || '',
    })
    setDialogOpen(true)
  }

  const submitForm = () => attempt(async () => {
    const title = form.title.trim()
    if (!title || saving) return
    setSaving(true)
    try {
      const due_at = fromDatetimeLocal(form.due_local)
      const due_text = form.due_text.trim() || (due_at ? fmtDue(due_at) : '')
      if (editingTodo) {
        await api('PUT', `${base}/${editingTodo.id}`, {
          title,
          detail: form.detail.trim(),
          role: form.role,
          priority: form.priority,
          due_text,
          due_at,
          status: form.status,
        })
        toast('待办已更新')
      } else {
        const pickedChat = chats.find((c) => c.chat_id === form.source_chat_id)
        await api('POST', base, {
          title,
          detail: form.detail.trim(),
          role: form.role,
          priority: form.priority,
          due_text,
          due_at,
          status: 'open',
          source_chat_id: form.source_chat_id,
          source_chat_name: pickedChat?.name || '',
          source_sender: form.source_sender.trim(),
        })
        toast('已新建待办')
      }
      setDialogOpen(false)
      await load()
    } finally {
      setSaving(false)
    }
  })

  const confirmDelete = () => attempt(async () => {
    if (!deleting) return
    await api('DELETE', `${base}/${deleting.id}`)
    setDeleting(null)
    await load()
    toast('已删除待办')
  })

  const statusPills: { id: StatusFilter; label: string; count: number; accent?: boolean }[] = [
    { id: 'pending_confirm', label: '待确认', count: counts.pending_confirm || 0, accent: (counts.pending_confirm || 0) > 0 },
    { id: 'open', label: '待处理', count: counts.open || 0 },
    { id: 'snoozed', label: '已延期', count: counts.snoozed || 0 },
    { id: 'done', label: '已完成', count: counts.done || 0 },
    { id: 'ignored', label: '已忽略', count: counts.ignored || 0 },
    { id: 'all', label: '全部', count: totalCount },
  ]

  return (
    <div className="page-scroll h-full">
      <div className="fade-in mx-auto flex w-full max-w-[980px] flex-col gap-4 px-6 py-8">
        {/* 页头 */}
        <div className="flex flex-wrap items-center gap-x-4 gap-y-3">
          <div className="min-w-0 flex-1">
            <h1 className="text-title font-medium">智能待办中心</h1>
            <p className="text-small text-fg-3">自动从飞书聊天提取他人交代、个人承诺与待跟进事项，也支持随时手动管理。</p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Tip
              label={
                a.backend === 'none'
                  ? '未接入 Agent，无法自动提取待办'
                  : isActive(a.state)
                    ? '扫描最近聊天记录并提取未完成待办'
                    : '账号运行中才可从聊天提取'
              }
            >
              <span>
                <Button onClick={extractFromChats} disabled={extracting || !isActive(a.state) || a.backend === 'none'}>
                  {extracting ? <Loader2 className="spin" /> : <Sparkles />}
                  从聊天提取
                </Button>
              </span>
            </Tip>
            <Button variant="primary" onClick={openCreate}>
              <Plus />新建待办
            </Button>
          </div>
        </div>

        {/* 状态 KPI 筛选条 */}
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
          {statusPills.map((p) => {
            const active = statusFilter === p.id && !overdueOnly
            return (
              <button
                key={p.id}
                type="button"
                onClick={() => { setStatusFilter(p.id); setOverdueOnly(false) }}
                className={cn(
                  'press flex flex-col items-start rounded-md px-3.5 py-2.5 text-left transition-colors',
                  active
                    ? 'bg-surface-3 shadow-raised ring-1 ring-accent ring-inset'
                    : 'bg-surface-3/80 shadow-raised hover:bg-fill-1',
                )}
              >
                <span className={cn('text-caption', active ? 'font-medium text-accent' : p.accent ? 'font-medium text-warning' : 'text-fg-3')}>
                  {p.label}
                </span>
                <span className={cn('tabular mt-0.5 text-title font-medium', active ? 'text-fg-1' : p.accent ? 'text-warning' : 'text-fg-1')}>
                  {p.count}
                </span>
              </button>
            )
          })}
        </div>

        {/* 角色筛选 + 逾期快捷过滤 + 搜索 */}
        <div className="flex flex-wrap items-center gap-2.5">
          <Seg<RoleFilter>
            value={roleFilter}
            onChange={setRoleFilter}
            options={[
              { value: 'all', label: '全部角色' },
              { value: 'assigned_to_me', label: '别人交代' },
              { value: 'my_commitment', label: '我的承诺' },
              { value: 'follow_up', label: '待跟进' },
            ]}
          />

          {overdueCount > 0 && (
            <button
              type="button"
              onClick={() => {
                if (!overdueOnly) setStatusFilter('all')
                setOverdueOnly((v) => !v)
              }}
              className={cn(
                'press inline-flex h-8 items-center gap-1.5 rounded-full px-3 text-small font-medium transition-colors',
                overdueOnly
                  ? 'bg-danger text-invert-fg'
                  : 'bg-danger-soft text-danger hover:bg-danger/15',
              )}
            >
              <AlertTriangle className="size-3.5" />
              <span className="tabular">已逾期 {overdueCount}</span>
            </button>
          )}

          <div className="relative ml-auto w-full sm:w-56">
            <Search className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-fg-4" />
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="筛选标题、群聊或发送人"
              autoComplete="off"
              className="h-8 w-full rounded-full bg-fill-2 pr-3 pl-8 text-small text-fg-1 outline-none ring-1 ring-transparent ring-inset placeholder:text-fg-4 focus:ring-accent-ring"
            />
          </div>
        </div>

        {/* 待办列表 */}
        {data === null ? (
          <Card className="h-44 animate-pulse" />
        ) : !shownItems.length ? (
          <Card>
            <Empty icon={<ListTodo />} title={overdueOnly ? '没有已逾期的待办' : '当前筛选下没有待办'}>
              {totalCount === 0
                ? '可以点击右上角「从聊天提取」让 Agent 自动梳理最近会话中的待办，或手动新建一条。'
                : '切换上方状态或角色筛选查看其他待办事项。'}
            </Empty>
          </Card>
        ) : (
          <div className="flex flex-col gap-2.5">
            {shownItems.map((t) => {
              const prio = PRIORITY_META[t.priority] || PRIORITY_META.medium
              const role = ROLE_META[t.role] || ROLE_META.assigned_to_me
              const st = STATUS_META[t.status] || STATUS_META.open
              const overdue = isOverdue(t)
              const finished = t.status === 'done' || t.status === 'ignored'
              const dueLabel = t.due_at > 0 ? fmtDue(t.due_at) : t.due_text

              return (
                <Card
                  key={t.id}
                  className={cn(
                    'flex flex-col gap-3 p-4 transition-colors sm:flex-row sm:items-start sm:gap-4',
                    overdue && 'ring-1 ring-danger/35 ring-inset',
                    t.status === 'pending_confirm' && 'ring-1 ring-accent/25 ring-inset',
                  )}
                >
                  <div className="flex min-w-0 flex-1 flex-col gap-1.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className={cn('inline-flex h-5 items-center gap-1.5 rounded-full px-2 text-micro font-medium', prio.tag)}>
                        <span className={cn('size-1.5 rounded-full', prio.dot)} aria-hidden="true" />
                        {prio.label}优
                      </span>
                      <span className={cn('inline-flex h-5 items-center rounded-full px-2 text-micro font-medium', role.cls)}>
                        {role.label}
                      </span>
                      <span className={cn('inline-flex h-5 items-center rounded-full px-2 text-micro font-medium', st.cls)}>
                        {st.label}
                      </span>
                      {t.created_by && t.created_by !== 'user' && (
                        <Tag>AI 提取</Tag>
                      )}
                      {overdue && (
                        <span className="inline-flex h-5 items-center gap-1 rounded-full bg-danger-soft px-2 text-micro font-medium text-danger">
                          <AlertTriangle className="size-3" />已逾期
                        </span>
                      )}
                    </div>

                    <div className={cn('text-body font-medium break-words', finished && 'text-fg-3 line-through')}>
                      {t.title}
                    </div>

                    {t.detail && (
                      <p className="text-small text-fg-2 whitespace-pre-wrap break-words">{t.detail}</p>
                    )}

                    <div className="mt-0.5 flex flex-wrap items-center gap-x-3 gap-y-1.5 text-caption text-fg-3">
                      {dueLabel && (
                        <span className={cn('tabular inline-flex items-center gap-1', overdue ? 'font-medium text-danger' : 'text-fg-2')}>
                          <Clock className="size-3.5 shrink-0" />
                          {dueLabel}
                          {t.due_text && t.due_at > 0 && t.due_text !== dueLabel && (
                            <span className="text-fg-3">（{t.due_text}）</span>
                          )}
                        </span>
                      )}

                      {t.source_chat_id ? (
                        <Link
                          to={`/a/${enc(a.id)}/chats/${enc(t.source_chat_id)}`}
                          className="inline-flex items-center gap-1 text-accent no-underline hover:underline"
                        >
                          <span className="max-w-44 truncate">{t.source_chat_name || t.source_chat_id}</span>
                          <ArrowUpRight className="size-3 shrink-0" />
                        </Link>
                      ) : t.source_chat_name ? (
                        <span>{t.source_chat_name}</span>
                      ) : null}

                      {t.source_sender && (
                        <span>提出人：{t.source_sender}</span>
                      )}

                      {t.status === 'done' && t.completed_at > 0 && (
                        <span className="tabular text-success">完成于 {fmtTime(t.completed_at)}</span>
                      )}
                    </div>
                  </div>

                  {/* 快捷操作区 */}
                  <div className="flex shrink-0 flex-wrap items-center gap-1.5 sm:justify-end">
                    {t.status === 'pending_confirm' && (
                      <>
                        <Button size="sm" variant="primary" onClick={() => void updateTodo(t.id, { status: 'open' }, '已确认纳入待办')}>
                          <Check />确认
                        </Button>
                        <Button size="sm" variant="ghost" onClick={() => void updateTodo(t.id, { status: 'ignored' }, '已忽略该待办')}>
                          <XCircle />忽略
                        </Button>
                      </>
                    )}

                    {(t.status === 'open' || t.status === 'snoozed') && (
                      <>
                        <Button size="sm" variant="secondary" onClick={() => void updateTodo(t.id, { status: 'done' }, '已标记完成')}>
                          <CheckCircle2 className="text-success" />完成
                        </Button>
                        <MenuRoot>
                          <MenuTrigger asChild>
                            <Button size="sm" variant="ghost">
                              <CalendarClock />延期<ChevronDown className="size-3" />
                            </Button>
                          </MenuTrigger>
                          <MenuContent align="end">
                            <MenuItem onSelect={() => snoozeTodo(t, '2h')}>
                              <Clock className="size-3.5 text-fg-3" />
                              <span>延后 2 小时</span>
                            </MenuItem>
                            <MenuItem onSelect={() => snoozeTodo(t, 'tomorrow9')}>
                              <CalendarClock className="size-3.5 text-fg-3" />
                              <span>明天 09:00</span>
                            </MenuItem>
                            <MenuItem onSelect={() => snoozeTodo(t, '1d')}>
                              <CalendarClock className="size-3.5 text-fg-3" />
                              <span>延后 1 天（+24h）</span>
                            </MenuItem>
                          </MenuContent>
                        </MenuRoot>
                        <Button size="sm" variant="ghost" onClick={() => void updateTodo(t.id, { status: 'ignored' }, '已忽略该待办')}>
                          忽略
                        </Button>
                      </>
                    )}

                    {(t.status === 'done' || t.status === 'ignored') && (
                      <Button size="sm" variant="secondary" onClick={() => void updateTodo(t.id, { status: 'open' }, '已重新打开待办')}>
                        <RotateCcw />重新打开
                      </Button>
                    )}

                    <Button size="icon-sm" variant="ghost" aria-label="编辑待办" onClick={() => openEdit(t)}>
                      <Pencil />
                    </Button>
                    <Button
                      size="icon-sm"
                      variant="ghost"
                      aria-label="删除待办"
                      className="hover:bg-danger-soft hover:text-danger"
                      onClick={() => setDeleting(t)}
                    >
                      <Trash2 />
                    </Button>
                  </div>
                </Card>
              )
            })}
          </div>
        )}
      </div>

      {/* 新建 / 编辑待办 Dialog */}
      <Dialog open={dialogOpen} onClose={() => setDialogOpen(false)} title={editingTodo ? '编辑待办' : '新建待办'} width="max-w-lg">
        <div className="flex flex-col gap-4">
          <Field label="待办标题">
            <Input
              value={form.title}
              maxLength={256}
              onChange={(e) => setForm((f) => ({ ...f, title: e.target.value }))}
              placeholder="例如：确认新版发布清单并同步项目群"
              autoFocus
            />
          </Field>

          <Field label="补充说明">
            <Textarea
              value={form.detail}
              maxLength={4000}
              onChange={(e) => setForm((f) => ({ ...f, detail: e.target.value }))}
              placeholder="记录上下文、交付物或依赖人（可选）"
            />
          </Field>

          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div className="flex flex-col gap-1.5">
              <span className="text-small font-medium text-fg-1">归属角色</span>
              <Seg<TodoItem['role']>
                value={form.role}
                onChange={(v) => setForm((f) => ({ ...f, role: v }))}
                options={[
                  { value: 'assigned_to_me', label: '别人交代' },
                  { value: 'my_commitment', label: '我的承诺' },
                  { value: 'follow_up', label: '待跟进' },
                ]}
              />
            </div>

            <div className="flex flex-col gap-1.5">
              <span className="text-small font-medium text-fg-1">优先级</span>
              <Seg<TodoItem['priority']>
                value={form.priority}
                onChange={(v) => setForm((f) => ({ ...f, priority: v }))}
                options={[
                  { value: 'high', label: '高' },
                  { value: 'medium', label: '中' },
                  { value: 'low', label: '低' },
                ]}
              />
            </div>
          </div>

          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <Field label="截止提醒时间" hint="到达设定时间后可自动触发提醒。">
              <div className="flex items-center gap-1.5">
                <input
                  type="datetime-local"
                  value={form.due_local}
                  onChange={(e) => setForm((f) => ({ ...f, due_local: e.target.value }))}
                  className="h-9 w-full rounded-sm bg-fill-2 px-3 text-small text-fg-1 outline-none ring-1 ring-transparent ring-inset focus:bg-transparent focus:ring-accent-ring"
                />
                {form.due_local && (
                  <Button size="sm" variant="ghost" onClick={() => setForm((f) => ({ ...f, due_local: '' }))}>
                    清除
                  </Button>
                )}
              </div>
            </Field>

            <Field label="截止说明" hint="如「周五下班前」「发布前」（可选）。">
              <Input
                value={form.due_text}
                maxLength={64}
                onChange={(e) => setForm((f) => ({ ...f, due_text: e.target.value }))}
                placeholder="例如：明天 18:00 前"
              />
            </Field>
          </div>

          {!editingTodo ? (
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <Field label="关联会话（可选）">
                <select
                  value={form.source_chat_id}
                  onChange={(e) => setForm((f) => ({ ...f, source_chat_id: e.target.value }))}
                  className="h-9 w-full rounded-sm bg-fill-2 px-3 text-small text-fg-1 outline-none ring-1 ring-transparent ring-inset focus:bg-transparent focus:ring-accent-ring"
                >
                  <option value="">不关联会话</option>
                  {chats.map((c) => (
                    <option key={c.chat_id} value={c.chat_id}>
                      {c.name || c.chat_id}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label="提出人 / 相关人（可选）">
                <Input
                  value={form.source_sender}
                  maxLength={256}
                  onChange={(e) => setForm((f) => ({ ...f, source_sender: e.target.value }))}
                  placeholder="例如：产品经理 / 张三"
                />
              </Field>
            </div>
          ) : (
            <div className="flex flex-col gap-1.5">
              <span className="text-small font-medium text-fg-1">状态</span>
              <Seg<TodoItem['status']>
                value={form.status}
                onChange={(v) => setForm((f) => ({ ...f, status: v }))}
                options={[
                  { value: 'pending_confirm', label: '待确认' },
                  { value: 'open', label: '待处理' },
                  { value: 'snoozed', label: '已延期' },
                  { value: 'done', label: '已完成' },
                  { value: 'ignored', label: '已忽略' },
                ]}
              />
            </div>
          )}

          <div className="flex justify-end gap-2 pt-2">
            <Button variant="ghost" onClick={() => setDialogOpen(false)}>取消</Button>
            <Button variant="primary" disabled={!form.title.trim() || saving} onClick={submitForm}>
              {saving ? <Loader2 className="spin" /> : <Check />}
              {editingTodo ? '保存修改' : '创建待办'}
            </Button>
          </div>
        </div>
      </Dialog>

      <Confirm
        open={!!deleting}
        onClose={() => setDeleting(null)}
        title="删除待办"
        body={`确定要删除「${deleting?.title ?? ''}」吗？删除后无法恢复。`}
        ok="删除"
        onOk={confirmDelete}
      />
    </div>
  )
}
