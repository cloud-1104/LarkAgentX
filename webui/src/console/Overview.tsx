import {
  Activity,
  AlertCircle,
  AlertTriangle,
  ArrowRight,
  Check,
  Clock,
  FileText,
  History,
  Loader2,
  Pause,
  Play,
  RotateCw,
  Send,
  Server,
  ShieldAlert,
  Sparkles,
  Square,
  StopCircle,
  Terminal,
  Trash2,
  X,
} from 'lucide-react'
import { useEffect, useState } from 'react'
import {
  type Account,
  type Overview as OverviewData,
  type ReplyDraft,
  type SshApproval,
  type SshExecResult,
  type Task,
  type TaskRun,
  api,
  enc,
} from '../api'
import { Link, navigate } from '../router'
import { useConsole } from '../store'
import {
  AccountAvatar,
  Avatar,
  Button,
  Card,
  Dialog,
  Empty,
  StateBadge,
  Tag,
  Textarea,
  attempt,
  cn,
  fmtTime,
  isActive,
  toast,
  typeLabel,
  usePoll,
} from '../ui'
import { LoginPanel } from './Login'

const BACKEND_LABEL: Record<string, string> = {
  claude: 'Claude Code',
  codex: 'Codex',
  agy: 'Antigravity',
  none: '未接入 Agent',
}

const KIND_LABEL: Record<string, string> = {
  message: '消息',
  task: '定时任务',
  review: '每日回顾',
  report: '工作报告',
  todo_extract: '提取待办',
}

const SOURCE_LABEL: Record<string, string> = {
  agent: 'Agent',
  web: '控制台',
  draft: '草稿',
  report: '日报',
  cli: 'CLI',
}

const TASK_STATUS: Record<string, { label: string; cls: string }> = {
  success: { label: '成功', cls: 'bg-success-soft text-success' },
  failed: { label: '失败', cls: 'bg-danger-soft text-danger' },
  error: { label: '失败', cls: 'bg-danger-soft text-danger' },
  running: { label: '运行中', cls: 'bg-accent-soft text-accent' },
  cancelled: { label: '已取消', cls: 'bg-warning-soft text-warning' },
  expired: { label: '已过期', cls: 'bg-warning-soft text-warning' },
}

function fmtDuration(ms?: number): string {
  if (!ms || ms <= 0) return '—'
  if (ms < 1000) return `${Math.round(ms)}ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`
  const m = Math.floor(ms / 60_000)
  const s = Math.round((ms % 60_000) / 1000)
  return s ? `${m}m${s}s` : `${m}m`
}

function fmtSec(sec: number): string {
  const s = Math.max(0, Math.floor(sec))
  if (s < 60) return `${s}s`
  if (s < 3600) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s`
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  return `${h}h ${m}m`
}

function fmtCountdown(targetTs: number, nowSec: number): string {
  if (!targetTs) return ''
  const diff = targetTs - nowSec
  if (diff <= 0) return '即将执行'
  if (diff < 60) return `${diff} 秒后`
  if (diff < 3600) return `${Math.ceil(diff / 60)} 分钟后`
  if (diff < 86400) {
    const h = Math.floor(diff / 3600)
    const m = Math.floor((diff % 3600) / 60)
    return m ? `${h} 小时 ${m} 分后` : `${h} 小时后`
  }
  return `${Math.floor(diff / 86400)} 天后`
}

function importanceTone(level: string): string {
  const l = (level || '').toLowerCase()
  if (l === 'high' || l === 'urgent' || l === 'p0' || l === '高' || l === '重要') return 'bg-danger-soft text-danger'
  if (l === 'medium' || l === 'p1' || l === '中') return 'bg-warning-soft text-warning'
  return 'bg-accent-soft text-accent'
}

function sshRiskBadge(risk: string): { label: string; cls: string } {
  const r = (risk || '').toLowerCase()
  if (r === 'critical') return { label: '极高危', cls: 'bg-danger-soft text-danger' }
  if (r === 'high') return { label: '高风险', cls: 'bg-danger-soft text-danger' }
  if (r === 'medium') return { label: '中风险', cls: 'bg-warning-soft text-warning' }
  return { label: '低风险', cls: 'bg-fill-2 text-fg-2' }
}

/**
 * 近 7 天收发： 分组柱形。规范来自 dataviz: 柱宽封顶 24px、顶部 4px 圆角、相邻柱留 2px 缝、
 * 发丝网格、两个系列必有图例、每天一个悬停提示，另有一张给读屏器的表。两色已跑过校验脚本。
 */
function WeekChart({ days }: { days: OverviewData['days'] }) {
  const [hover, setHover] = useState<number | null>(null)
  const peak = Math.max(1, ...days.flatMap((d) => [d.in, d.out]))
  const step = peak <= 4 ? 1 : peak <= 20 ? 5 : peak <= 100 ? 25 : 10 ** Math.floor(Math.log10(peak))
  const top = Math.ceil(peak / step) * step
  const ticks = top % 2 === 0 ? [top, top / 2, 0] : [top, 0] // 消息数是整数,刻度不能出现 0.5
  const empty = days.every((d) => !d.in && !d.out)
  const H = 136
  const total = days.reduce((n, d) => ({ in: n.in + d.in, out: n.out + d.out }), { in: 0, out: 0 })
  return (
    <Card>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 px-5 pt-4">
        <h2 className="flex-1 text-body font-medium">近 7 天消息</h2>
        <span className="flex items-center gap-1.5 text-caption text-fg-2">
          <i className="size-2 rounded-[2px] bg-chart-in" />
          收到 <b className="tabular font-medium text-fg-1">{total.in}</b>
        </span>
        <span className="flex items-center gap-1.5 text-caption text-fg-2">
          <i className="size-2 rounded-[2px] bg-chart-out" />
          发出 <b className="tabular font-medium text-fg-1">{total.out}</b>
        </span>
      </div>
      <div className="relative mt-3 px-5 pb-3" aria-hidden="true">
        <div className="relative ml-7" style={{ height: H }}>
          {ticks.map((t) => (
            <div key={t} className="absolute inset-x-0 border-t border-line-1" style={{ top: H - (t / top) * H }}>
              <span className="tabular absolute -top-2 -left-7 w-5 text-right text-micro text-fg-4">{t}</span>
            </div>
          ))}
          {empty && <div className="absolute inset-0 grid place-items-center text-caption text-fg-3">近 7 天没有消息</div>}
          <div className="absolute inset-0 grid grid-cols-7">
            {days.map((d, i) => (
              <div
                key={d.date}
                className={cn('relative flex items-end justify-center gap-0.5 rounded-t-sm', hover === i && 'bg-fill-1')}
                onMouseEnter={() => setHover(i)}
                onMouseLeave={() => setHover(null)}
              >
                {[
                  [d.in, 'bg-chart-in'],
                  [d.out, 'bg-chart-out'],
                ].map(([n, color]) => (
                  <i
                    key={color as string}
                    className={cn('block w-full max-w-5 rounded-t-xs', color as string)}
                    style={{ height: (n as number) ? Math.max(2, ((n as number) / top) * H) : 0 }}
                  />
                ))}
                {hover === i && (
                  <div className="pointer-events-none absolute bottom-full z-10 mb-1 rounded-sm bg-invert px-2 py-1 text-caption whitespace-nowrap text-invert-fg">
                    {d.date} · 收到 {d.in} · 发出 {d.out}
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>
        <div className="mt-1.5 ml-7 grid grid-cols-7">
          {days.map((d) => (
            <span key={d.date} className="tabular text-center text-micro text-fg-3">
              {d.date}
            </span>
          ))}
        </div>
      </div>
      <table className="sr-only">
        <caption>近 7 天每天收到和发出的消息数</caption>
        <thead>
          <tr>
            <th>日期</th>
            <th>收到</th>
            <th>发出</th>
          </tr>
        </thead>
        <tbody>
          {days.map((d) => (
            <tr key={d.date}>
              <td>{d.date}</td>
              <td>{d.in}</td>
              <td>{d.out}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Card>
  )
}

/** 定时任务: agent 或 lark task add 创建,到点后交给创建它的那个会话处理 */
function Tasks({ account: a }: { account: Account }) {
  const [tasks, setTasks] = useState<Task[] | null>(null)
  const [nowSec, setNowSec] = useState(() => Math.floor(Date.now() / 1000))
  const [runsOpen, setRunsOpen] = useState(false)
  const [runsTaskId, setRunsTaskId] = useState<number | null>(null)
  const [runs, setRuns] = useState<TaskRun[] | null>(null)
  const [runsLoading, setRunsLoading] = useState(false)
  const base = `/accounts/${enc(a.id)}/tasks`
  const load = () => api<Task[]>('GET', base).then(setTasks).catch(() => undefined)
  useEffect(() => void load(), [a.id])
  usePoll(() => void load(), 10000)

  useEffect(() => {
    const t = setInterval(() => setNowSec(Math.floor(Date.now() / 1000)), 15_000)
    return () => clearInterval(t)
  }, [])

  const loadRuns = async (taskId: number | null) => {
    setRunsLoading(true)
    try {
      const qs = taskId ? `?task_id=${taskId}&limit=50` : '?limit=50'
      const data = await api<TaskRun[]>('GET', `${base}/runs${qs}`)
      setRuns(data)
    } catch {
      setRuns([])
    } finally {
      setRunsLoading(false)
    }
  }

  const openRuns = (taskId: number | null = null) => {
    setRunsTaskId(taskId)
    setRunsOpen(true)
    void loadRuns(taskId)
  }

  const remove = (t: Task) =>
    attempt(async () => {
      await api('DELETE', `${base}/${t.id}`)
      await load()
      toast('已删除定时任务')
    })

  return (
    <Card>
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 px-5 pt-4 pb-2">
        <div className="flex flex-wrap items-baseline gap-x-3">
          <h2 className="text-body font-medium">定时任务</h2>
          <span className="text-caption text-fg-3">账号运行时才会执行</span>
        </div>
        <Button size="sm" variant="ghost" onClick={() => openRuns(null)}>
          <History className="size-3.5" />
          执行历史
        </Button>
      </div>
      {tasks && !tasks.length ? (
        <p className="px-5 pb-4 text-small text-fg-3">
          还没有定时任务。可以在飞书里让 Agent 安排，比如「30 分钟后提醒我交周报」，也可以用 lark task add 创建。
        </p>
      ) : (
        <ul className="divide-y divide-line-1 pb-1">
          {tasks?.map((t) => {
            const st = TASK_STATUS[t.last_status || ''] ?? { label: '未执行', cls: 'bg-fill-2 text-fg-3' }
            const countdown = fmtCountdown(t.next_run, nowSec)
            return (
              <li key={t.id} className="flex flex-wrap items-center gap-x-3 gap-y-1.5 px-5 py-2.5">
                <div className="w-36 shrink-0">
                  <div className="tabular text-small font-medium text-fg-1">{t.when}</div>
                  {t.next_run > 0 && (
                    <div className="tabular text-micro text-fg-3" title={`下次执行：${fmtTime(t.next_run)}`}>
                      下次 {fmtTime(t.next_run)} · {countdown}
                    </div>
                  )}
                </div>
                <div className="min-w-0 flex-1">
                  <div className="truncate text-small text-fg-1" title={t.content}>
                    {t.content}
                  </div>
                  <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-micro text-fg-3">
                    <span className={cn('inline-flex h-4 items-center rounded-full px-2 font-medium', st.cls)} title={t.last_error || undefined}>
                      {st.label}
                    </span>
                    {(t.run_count ?? 0) > 0 && <span className="tabular">已执行 {t.run_count} 次</span>}
                    {t.last_run_at ? <span className="tabular">上次 {fmtTime(t.last_run_at)}</span> : null}
                    {t.last_duration_ms ? <span className="tabular">耗时 {fmtDuration(t.last_duration_ms)}</span> : null}
                    {t.last_error && (
                      <span className="max-w-64 truncate text-danger" title={t.last_error}>
                        {t.last_error}
                      </span>
                    )}
                  </div>
                </div>
                <Tag className="hidden max-w-32 truncate md:inline-flex">{t.chat}</Tag>
                <div className="flex shrink-0 items-center gap-0.5">
                  <Button size="icon-sm" variant="ghost" aria-label="查看该任务执行历史" title="查看执行历史" onClick={() => openRuns(t.id)}>
                    <History />
                  </Button>
                  <Button size="icon-sm" variant="ghost" aria-label="删除这个定时任务" onClick={() => remove(t)}>
                    <Trash2 />
                  </Button>
                </div>
              </li>
            )
          })}
        </ul>
      )}
      <Dialog
        open={runsOpen}
        onClose={() => setRunsOpen(false)}
        title={runsTaskId ? `定时任务 #${runsTaskId} 执行历史` : '定时任务执行历史'}
        width="max-w-2xl"
      >
        <div className="flex flex-col gap-3">
          {runsTaskId !== null && (
            <div className="flex items-center justify-between text-caption text-fg-3">
              <span>仅显示任务 #{runsTaskId} 的记录</span>
              <Button
                size="sm"
                variant="ghost"
                onClick={() => {
                  setRunsTaskId(null)
                  void loadRuns(null)
                }}
              >
                查看全部任务
              </Button>
            </div>
          )}
          {runsLoading ? (
            <div className="grid h-40 place-items-center text-fg-3">
              <Loader2 className="spin size-5" />
            </div>
          ) : !runs?.length ? (
            <Empty icon={<Clock />} title="暂无执行记录">
              定时任务触发后，执行状态、耗时和输出摘要会记录在这里。
            </Empty>
          ) : (
            <ul className="max-h-[60vh] divide-y divide-line-1 overflow-y-auto rounded-md bg-fill-1">
              {runs.map((r) => {
                const st = TASK_STATUS[r.status] ?? { label: r.status || '未知', cls: 'bg-fill-2 text-fg-2' }
                return (
                  <li key={r.id} className="flex flex-col gap-1 px-4 py-3 text-small">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className={cn('inline-flex h-5 items-center rounded-full px-2 text-micro font-medium', st.cls)}>{st.label}</span>
                      <span className="min-w-0 flex-1 truncate font-medium text-fg-1">{r.content || `任务 #${r.task_id}`}</span>
                      {r.chat && <Tag className="max-w-32 truncate">{r.chat}</Tag>}
                    </div>
                    <div className="tabular flex flex-wrap items-center gap-x-3 gap-y-0.5 text-caption text-fg-3">
                      <span>开始 {fmtTime(r.started_at)}</span>
                      {r.finished_at > 0 && <span>耗时 {fmtDuration(r.duration_ms)}</span>}
                      <span>{r.kind === 'daily' ? '每日重复' : '单次任务'}</span>
                    </div>
                    {r.error && <div className="rounded-xs bg-danger-soft px-2.5 py-1 text-caption text-danger">{r.error}</div>}
                    {r.output_preview && <div className="line-clamp-2 text-caption text-fg-2">{r.output_preview}</div>}
                  </li>
                )
              })}
            </ul>
          )}
        </div>
      </Dialog>
    </Card>
  )
}

export function Overview({ account: a }: { account: Account }) {
  const { refresh } = useConsole()
  const [data, setData] = useState<OverviewData | null>(null)
  const [fetchedAt, setFetchedAt] = useState<number>(() => Date.now())
  const [tickMs, setTickMs] = useState<number>(() => Date.now())
  const [login, setLogin] = useState(false)
  const [draftEdits, setDraftEdits] = useState<Record<number, string>>({})
  const [busyKey, setBusyKey] = useState<Record<string, boolean>>({})

  const load = () =>
    api<OverviewData>('GET', `/accounts/${enc(a.id)}/overview`)
      .then((res) => {
        setData(res)
        setFetchedAt(Date.now())
      })
      .catch(() => {})

  useEffect(() => {
    setDraftEdits({})
    void load()
  }, [a.id])
  usePoll(() => void load(), 5000)

  const live = data?.live
  const activeRuns = live?.active ?? []
  const loopBlocks = live?.loop_blocks ?? []
  const takeovers = data?.takeovers ?? []
  const drafts = data?.drafts ?? []
  const sshApprovals = data?.ssh_approvals ?? []
  const sendFailures = data?.send_failures ?? []
  const missed = data?.missed ?? []
  const briefing = data?.latest_briefing ?? null
  const needsTick = activeRuns.length > 0 || loopBlocks.length > 0 || takeovers.length > 0

  useEffect(() => {
    if (!needsTick) return
    setTickMs(Date.now())
    const t = setInterval(() => setTickMs(Date.now()), 1000)
    return () => clearInterval(t)
  }, [needsTick, fetchedAt])

  const deltaSec = needsTick ? Math.max(0, Math.floor((tickMs - fetchedAt) / 1000)) : 0

  const withBusy = async (key: string, fn: () => Promise<void>) => {
    setBusyKey((cur) => ({ ...cur, [key]: true }))
    try {
      await fn()
    } finally {
      setBusyKey((cur) => {
        const next = { ...cur }
        delete next[key]
        return next
      })
    }
  }

  const act = (what: 'start' | 'stop' | 'restart') =>
    attempt(async () => {
      await api('POST', `/accounts/${enc(a.id)}/${what}`)
      await refresh()
      await load()
    })

  const interruptRun = (sessionKey: string) =>
    attempt(() =>
      withBusy(`int:${sessionKey}`, async () => {
        await api('POST', `/accounts/${enc(a.id)}/sessions/interrupt`, { session_key: sessionKey })
        toast('已发送终止任务指令')
        await load()
        await refresh()
      }),
    )

  const resetAntiLoop = (chatId: string) =>
    attempt(() =>
      withBusy(`loop:${chatId}`, async () => {
        await api('POST', `/accounts/${enc(a.id)}/antiloop/${enc(chatId)}/reset`)
        toast('已解除防循环熔断')
        await load()
      }),
    )

  const resumeTakeover = (chatId: string) =>
    attempt(() =>
      withBusy(`take:${chatId}`, async () => {
        await api('PUT', `/accounts/${enc(a.id)}/chats/${enc(chatId)}/takeover`, { pause_minutes: 0, reason: '' })
        toast('已恢复 AI 自动回复')
        await load()
      }),
    )

  const sendDraft = (d: ReplyDraft) =>
    attempt(() =>
      withBusy(`draft:${d.id}`, async () => {
        const content = (draftEdits[d.id] ?? d.content).trim()
        if (!content) {
          toast('草稿内容不能为空', true)
          return
        }
        await api('POST', `/accounts/${enc(a.id)}/drafts/${d.id}/send`, { content })
        setDraftEdits((cur) => {
          const next = { ...cur }
          delete next[d.id]
          return next
        })
        toast('草稿已发送')
        await load()
      }),
    )

  const discardDraft = (id: number) =>
    attempt(() =>
      withBusy(`draft:${id}`, async () => {
        await api('DELETE', `/accounts/${enc(a.id)}/drafts/${id}`)
        setDraftEdits((cur) => {
          const next = { ...cur }
          delete next[id]
          return next
        })
        toast('已丢弃草稿')
        await load()
      }),
    )

  const dismissFailure = (id: number) =>
    attempt(() =>
      withBusy(`fail:${id}`, async () => {
        await api('DELETE', `/accounts/${enc(a.id)}/send-failures/${id}`)
        toast('已清除失败记录')
        await load()
      }),
    )

  const dismissMissed = (msgId: string, chatId: string) =>
    attempt(() =>
      withBusy(`miss:${msgId}`, async () => {
        await api('POST', `/accounts/${enc(a.id)}/missed/dismiss`, { msg_id: msgId, chat_id: chatId })
        toast('已忽略该提醒')
        await load()
      }),
    )

  const approveSsh = (item: SshApproval) =>
    attempt(() =>
      withBusy(`ssh:${item.id}`, async () => {
        const res = await api<{ ok: boolean; approval?: SshApproval; result?: SshExecResult }>(
          'POST',
          `/accounts/${enc(a.id)}/ssh/approvals/${item.id}/approve`,
        )
        const r = res.result
        const code = r?.exit_code ?? res.approval?.exit_code
        const rawOut = r?.stdout || r?.stderr || r?.error || res.approval?.output_preview || res.approval?.error || ''
        const snippet = rawOut.replace(/\s+/g, ' ').trim().slice(0, 80)
        if (res.ok) {
          toast(`SSH 命令已执行 (退出码 ${code ?? 0})${snippet ? `：${snippet}` : ''}`)
        } else {
          toast(`SSH 命令执行失败 (退出码 ${code ?? -1})${snippet ? `：${snippet}` : ''}`, true)
        }
        await load()
      }),
    )

  const rejectSsh = (item: SshApproval) =>
    attempt(() =>
      withBusy(`ssh:${item.id}`, async () => {
        await api('POST', `/accounts/${enc(a.id)}/ssh/approvals/${item.id}/reject`)
        toast('已拒绝该 SSH 命令请求')
        await load()
      }),
    )

  const running = isActive(a.state)
  const base = `/a/${enc(a.id)}`
  const m = data?.metrics
  const pendingCount = m?.pending_count ?? 0
  const coalescingCount = m?.coalescing_count ?? live?.coalescing ?? 0
  const draftCount = m?.draft_count ?? drafts.length
  const sshPendingCount = m?.ssh_pending_approvals ?? sshApprovals.length
  const pendingTotal = pendingCount + coalescingCount + draftCount + sshPendingCount
  const failCount = m?.send_failures_7d ?? sendFailures.length
  const missedCount = m?.missed_count ?? missed.length

  const queueBits: string[] = []
  if (running) {
    if (a.queue.busy > 0) queueBits.push(`处理中 ${a.queue.busy}`)
    if (a.queue.queued > 0) queueBits.push(`排队 ${a.queue.queued}`)
    if ((a.queue.coalescing ?? 0) > 0) queueBits.push(`合并 ${a.queue.coalescing}`)
    if ((a.queue.stuck ?? 0) > 0) queueBits.push(`疑似卡住 ${a.queue.stuck}`)
  }

  const showLiveCard = running || activeRuns.length > 0 || loopBlocks.length > 0 || takeovers.length > 0
  const hasTodoSummary = Boolean(m && (m.todo_open > 0 || m.todo_pending > 0 || m.todo_overdue > 0))
  const hasGuardSummary = Boolean(m && (m.skipped_human_7d > 0 || m.skipped_loop_7d > 0))
  const hasKpiFooter = hasTodoSummary || hasGuardSummary || sshPendingCount > 0

  return (
    <div className="page-scroll h-full">
      <div className="fade-in mx-auto flex w-full max-w-[960px] flex-col gap-4 px-6 py-8">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-3">
          <AccountAvatar account={a} size="xl" />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="truncate text-title font-medium">{a.name}</h1>
              <StateBadge state={a.state} />
            </div>
            <p className="truncate text-small text-fg-3">
              {[a.company, a.region_label, BACKEND_LABEL[a.backend] ?? a.backend].filter(Boolean).join(' · ')}
              {queueBits.length > 0 && ` · ${queueBits.join('，')}`}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {running ? (
              <>
                <Button onClick={() => act('restart')}>
                  <RotateCw />
                  重启
                </Button>
                <Button onClick={() => act('stop')}>
                  <Square />
                  停止
                </Button>
              </>
            ) : (
              a.has_credentials &&
              a.state !== 'login_required' && (
                <Button variant="primary" onClick={() => act('start')}>
                  <Play />
                  启动
                </Button>
              )
            )}
            {!running && (
              <Button variant={a.has_credentials && a.state !== 'login_required' ? 'ghost' : 'primary'} onClick={() => setLogin(true)}>
                {a.has_credentials ? '重新登录' : '扫码登录'}
              </Button>
            )}
          </div>
        </div>

        {a.error && !['running', 'reconnecting'].includes(a.state) && (
          <div className="flex items-start gap-2.5 rounded-md bg-danger-soft px-4 py-3 text-small text-danger">
            <AlertCircle className="mt-0.5 size-4 shrink-0" />
            <span className="min-w-0 flex-1 break-words whitespace-pre-line">
              {a.state === 'login_required' ? '登录已失效，请重新扫码登录。' : a.error}
            </span>
          </div>
        )}

        {/* KPI 指标条 */}
        {data ? (
          <Card className="overflow-hidden">
            <div className="grid grid-cols-2 divide-y divide-line-1 sm:grid-cols-3 lg:grid-cols-6 lg:divide-x lg:divide-y-0">
              <div className="px-4 py-3.5">
                <div className="tabular text-heading font-medium text-fg-1">{data.counts.in.toLocaleString()}</div>
                <div className="text-caption text-fg-3">收到消息</div>
                <div className="tabular mt-0.5 text-micro text-fg-4">{data.chats} 个会话</div>
              </div>
              <div className="px-4 py-3.5">
                <div className="tabular text-heading font-medium text-fg-1">{data.counts.out.toLocaleString()}</div>
                <div className="text-caption text-fg-3">发出消息</div>
                <div className="tabular mt-0.5 text-micro text-fg-4">{data.sessions.length} 个 Agent 会话</div>
              </div>
              <div className={cn('px-4 py-3.5', pendingTotal > 0 && 'bg-warning-soft/40')}>
                <div className={cn('tabular text-heading font-medium', pendingTotal > 0 ? 'text-warning' : 'text-fg-1')}>
                  {pendingTotal.toLocaleString()}
                </div>
                <div className="text-caption text-fg-3">待处理</div>
                <div className="tabular mt-0.5 truncate text-micro text-fg-4">
                  {pendingTotal > 0
                    ? [
                        pendingCount > 0 && `排队 ${pendingCount}`,
                        coalescingCount > 0 && `合并 ${coalescingCount}`,
                        draftCount > 0 && `草稿 ${draftCount}`,
                        sshPendingCount > 0 && `SSH审批 ${sshPendingCount}`,
                      ]
                        .filter(Boolean)
                        .join(' · ')
                    : '排队+合并+草稿+审批'}
                </div>
              </div>
              <div className="px-4 py-3.5">
                <div className="tabular text-heading font-medium text-fg-1">{fmtDuration(m?.avg_duration_ms)}</div>
                <div className="text-caption text-fg-3">平均耗时</div>
                <div className="tabular mt-0.5 text-micro text-fg-4">
                  {m?.p95_duration_ms ? `P95 ${fmtDuration(m.p95_duration_ms)}` : '近 7 天统计'}
                </div>
              </div>
              <div className={cn('px-4 py-3.5', failCount > 0 && 'bg-danger-soft/50')}>
                <div className={cn('tabular text-heading font-medium', failCount > 0 ? 'text-danger' : 'text-fg-1')}>
                  {failCount.toLocaleString()}
                </div>
                <div className="text-caption text-fg-3">发送失败 (7天)</div>
                <div className="mt-0.5 text-micro text-fg-4">{failCount > 0 ? '需要留意或重试' : '发送正常'}</div>
              </div>
              <div className={cn('px-4 py-3.5', missedCount > 0 && 'bg-warning-soft/50')}>
                <div className={cn('tabular text-heading font-medium', missedCount > 0 ? 'text-warning' : 'text-fg-1')}>
                  {missedCount.toLocaleString()}
                </div>
                <div className="text-caption text-fg-3">疑似漏回 (24h)</div>
                <div className="mt-0.5 text-micro text-fg-4">{missedCount > 0 ? '建议检查会话' : '暂无异常'}</div>
              </div>
            </div>
            {hasKpiFooter && (
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 border-t border-line-1 bg-fill-1 px-4 py-2 text-caption text-fg-3">
                {sshPendingCount > 0 && (
                  <Link
                    to={`${base}/servers`}
                    className="inline-flex items-center gap-1.5 text-warning no-underline hover:underline"
                  >
                    <Terminal className="size-3.5" />
                    <span className="tabular rounded-full bg-warning-soft px-2 py-0.5 text-micro font-medium text-warning">
                      SSH 待审批 {sshPendingCount}
                    </span>
                  </Link>
                )}
                {hasTodoSummary && m && (
                  <Link to={`${base}/todos`} className="inline-flex items-center gap-2 text-fg-2 no-underline hover:text-fg-1">
                    <span>待办：</span>
                    <span className="tabular">进行中 {m.todo_open}</span>
                    {m.todo_pending > 0 && <span className="tabular rounded-full bg-accent-soft px-1.5 py-0.5 text-micro text-accent">待确认 {m.todo_pending}</span>}
                    {m.todo_overdue > 0 && <span className="tabular rounded-full bg-danger-soft px-1.5 py-0.5 text-micro text-danger">已逾期 {m.todo_overdue}</span>}
                  </Link>
                )}
                {hasGuardSummary && m && (
                  <span className="tabular ml-auto">
                    近 7 天风控：人工接管跳过 {m.skipped_human_7d} · 防循环拦截 {m.skipped_loop_7d}
                  </span>
                )}
              </div>
            )}
          </Card>
        ) : (
          <Card className="h-[104px] animate-pulse" />
        )}

        {/* Agent 实时执行状态 + 熔断 + 人工接管 */}
        {showLiveCard && (
          <Card className="overflow-hidden">
            <div className="flex flex-wrap items-center justify-between gap-2 px-5 pt-4 pb-3">
              <div className="flex items-center gap-2">
                <Activity className={cn('size-4', activeRuns.length > 0 ? 'text-accent' : 'text-fg-3')} />
                <h2 className="text-body font-medium">Agent 执行状态</h2>
                {activeRuns.length > 0 && (
                  <span className="tabular rounded-full bg-accent-soft px-2 py-0.5 text-micro font-medium text-accent">
                    {activeRuns.length} 项进行中
                  </span>
                )}
              </div>
              {activeRuns.length === 0 && loopBlocks.length === 0 && takeovers.length === 0 && (
                <span className="inline-flex items-center gap-1.5 text-caption text-fg-3">
                  <span className="size-2 rounded-full bg-success" aria-hidden="true" />
                  当前空闲，等待新消息
                </span>
              )}
            </div>

            {activeRuns.length > 0 && (
              <ul className="divide-y divide-line-1 border-t border-line-1">
                {activeRuns.map((r) => {
                  const elapsed = r.elapsed_sec + deltaSec
                  const isStuck = r.stuck || (r.stage === 'running' && r.stuck_threshold > 0 && elapsed >= r.stuck_threshold)
                  const isBusy = Boolean(busyKey[`int:${r.session_key}`])
                  return (
                    <li key={`${r.session_key}-${r.stage}`} className={cn('flex flex-wrap items-start gap-3 px-5 py-3', isStuck && 'bg-danger-soft/35')}>
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span
                            className={cn(
                              'inline-flex h-5 items-center gap-1 rounded-full px-2 text-micro font-medium',
                              r.stage === 'coalescing' ? 'bg-accent-soft text-accent' : 'bg-success-soft text-success',
                            )}
                          >
                            <span className={cn('pulse-dot size-1.5 rounded-full', r.stage === 'coalescing' ? 'bg-accent' : 'bg-success')} />
                            {r.stage === 'coalescing' ? '合并等待中' : '执行中'}
                          </span>
                          <Tag>{KIND_LABEL[r.kind] ?? r.kind}</Tag>
                          {r.chat_id ? (
                            <Link to={`${base}/chats/${enc(r.chat_id)}`} className="truncate text-small font-medium text-fg-1 no-underline hover:text-accent">
                              {r.chat_name || r.chat_id}
                            </Link>
                          ) : (
                            <span className="truncate text-small font-medium text-fg-1">{r.chat_name || '系统任务'}</span>
                          )}
                          {r.sender_name && <span className="text-caption text-fg-3">· {r.sender_name}</span>}
                          {r.merged_count > 1 && <Tag className="bg-accent-soft text-accent">合并 {r.merged_count} 条</Tag>}
                          {r.queued > 0 && <Tag>排队 +{r.queued}</Tag>}
                          {isStuck && (
                            <span className="inline-flex h-5 items-center gap-1 rounded-full bg-danger-soft px-2 text-micro font-medium text-danger">
                              <AlertTriangle className="size-3" />
                              可能已卡住
                            </span>
                          )}
                        </div>
                        {r.preview && <p className="mt-1 truncate text-caption text-fg-2">{r.preview}</p>}
                      </div>
                      <div className="flex shrink-0 items-center gap-2.5 self-center">
                        <span className={cn('tabular font-mono text-caption', isStuck ? 'font-medium text-danger' : 'text-fg-2')}>
                          {fmtSec(elapsed)}
                        </span>
                        <Button
                          size="sm"
                          variant={isStuck ? 'danger' : 'secondary'}
                          disabled={isBusy}
                          onClick={() => void interruptRun(r.session_key)}
                        >
                          {isBusy ? <Loader2 className="spin" /> : <StopCircle />}
                          终止任务
                        </Button>
                      </div>
                    </li>
                  )
                })}
              </ul>
            )}

            {loopBlocks.length > 0 && (
              <div className="border-t border-line-1 px-5 py-3">
                <div className="mb-2 flex items-center gap-1.5 text-caption font-medium text-warning">
                  <ShieldAlert className="size-3.5" />
                  防 AI 无限循环熔断（{loopBlocks.length}）
                </div>
                <ul className="flex flex-col gap-2">
                  {loopBlocks.map((b) => {
                    const rem = Math.max(0, b.remaining_sec - deltaSec)
                    const isBusy = Boolean(busyKey[`loop:${b.chat_id}`])
                    return (
                      <li key={`${b.scope}-${b.chat_id}-${b.sender_id}`} className="flex flex-wrap items-center gap-2 rounded-sm bg-warning-soft/50 px-3 py-2 text-small">
                        <Tag className="bg-warning-soft text-warning">{b.scope === 'chat' ? '会话熔断' : '双向熔断'}</Tag>
                        <Link to={`${base}/chats/${enc(b.chat_id)}`} className="font-medium text-fg-1 no-underline hover:text-accent">
                          {b.chat_name || b.chat_id}
                        </Link>
                        <span className="min-w-0 flex-1 truncate text-caption text-fg-2">{b.reason}</span>
                        <span className="tabular font-mono text-caption text-warning">剩余 {fmtSec(rem)}</span>
                        <Button size="sm" variant="secondary" disabled={isBusy} onClick={() => void resetAntiLoop(b.chat_id)}>
                          {isBusy && <Loader2 className="spin" />}
                          解除熔断
                        </Button>
                      </li>
                    )
                  })}
                </ul>
              </div>
            )}

            {takeovers.length > 0 && (
              <div className="border-t border-line-1 px-5 py-3">
                <div className="mb-2 flex items-center gap-1.5 text-caption font-medium text-fg-2">
                  <Pause className="size-3.5 text-warning" />
                  人工接管暂停中（{takeovers.length}）
                </div>
                <ul className="flex flex-col gap-2">
                  {takeovers.map((t) => {
                    const rem = Math.max(0, t.remaining_sec - deltaSec)
                    const isBusy = Boolean(busyKey[`take:${t.chat_id}`])
                    return (
                      <li key={t.chat_id} className="flex flex-wrap items-center gap-2 rounded-sm bg-fill-1 px-3 py-2 text-small">
                        <Link to={`${base}/chats/${enc(t.chat_id)}`} className="font-medium text-fg-1 no-underline hover:text-accent">
                          {t.chat || t.chat_id}
                        </Link>
                        <span className="min-w-0 flex-1 truncate text-caption text-fg-3">{t.reason || '检测到本人已手动介入'}</span>
                        <span className="tabular font-mono text-caption text-warning">剩余 {fmtSec(rem)}</span>
                        <Button size="sm" variant="secondary" disabled={isBusy} onClick={() => void resumeTakeover(t.chat_id)}>
                          {isBusy ? <Loader2 className="spin" /> : <Play />}
                          恢复 AI
                        </Button>
                      </li>
                    )
                  })}
                </ul>
              </div>
            )}
          </Card>
        )}

        {/* SSH 变更命令待审批 */}
        {sshApprovals.length > 0 && (
          <Card className="overflow-hidden ring-1 ring-warning/35 ring-inset">
            <div className="flex flex-wrap items-center justify-between gap-2 bg-warning-soft/40 px-5 pt-4 pb-3">
              <div className="flex items-center gap-2">
                <ShieldAlert className="size-4 text-warning" />
                <h2 className="text-body font-medium text-fg-1">SSH 变更命令待审批</h2>
                <span className="tabular rounded-full bg-warning-soft px-2 py-0.5 text-micro font-medium text-warning">
                  {sshApprovals.length}
                </span>
              </div>
              <Link
                to={`${base}/servers`}
                className="inline-flex items-center gap-1 text-small text-fg-2 no-underline hover:text-fg-1"
              >
                服务器管理 <ArrowRight className="size-3.5" />
              </Link>
            </div>
            <ul className="divide-y divide-line-1 border-t border-line-1">
              {sshApprovals.map((item) => {
                const isBusy = Boolean(busyKey[`ssh:${item.id}`])
                const risk = sshRiskBadge(item.risk)
                return (
                  <li key={item.id} className="flex flex-col gap-2.5 px-5 py-3.5">
                    <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-caption">
                      <span className="inline-flex items-center gap-1 text-small font-medium text-fg-1">
                        <Server className="size-3.5 text-fg-3" />
                        {item.server_name || item.server_id}
                      </span>
                      <Tag className="font-mono">{item.server_id}</Tag>
                      <span className={cn('inline-flex h-5 items-center rounded-full px-2 text-micro font-medium', risk.cls)}>
                        {risk.label}
                      </span>
                      {(item.chat_name || item.chat_id) && (
                        item.chat_id ? (
                          <Link
                            to={`${base}/chats/${enc(item.chat_id)}`}
                            className="text-fg-2 no-underline hover:text-accent"
                          >
                            来自 {item.chat_name || item.chat_id}
                          </Link>
                        ) : (
                          <span className="text-fg-2">来自 {item.chat_name}</span>
                        )
                      )}
                      {item.sender && <span className="text-fg-3">· {item.sender}</span>}
                      <span className="tabular ml-auto text-fg-4">{fmtTime(item.created_at)}</span>
                    </div>
                    <pre className="overflow-x-auto rounded-sm bg-terminal px-3.5 py-2.5 font-mono text-caption text-terminal-fg">
                      <code>$ {item.command}</code>
                    </pre>
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="min-w-0 flex-1 text-caption text-warning">
                        拦截原因：{item.reason || '检测到非只读变更命令，需人工确认'}
                      </span>
                      <div className="flex shrink-0 items-center gap-2">
                        <Button size="sm" variant="ghost" disabled={isBusy} onClick={() => void rejectSsh(item)}>
                          <X />
                          拒绝
                        </Button>
                        <Button size="sm" variant="primary" disabled={isBusy} onClick={() => void approveSsh(item)}>
                          {isBusy ? <Loader2 className="spin" /> : <Check />}
                          批准并执行
                        </Button>
                      </div>
                    </div>
                  </li>
                )
              })}
            </ul>
          </Card>
        )}

        {/* 待确认回复草稿 */}
        {drafts.length > 0 && (
          <Card className="overflow-hidden">
            <div className="flex items-center justify-between gap-2 px-5 pt-4 pb-3">
              <div className="flex items-center gap-2">
                <FileText className="size-4 text-accent" />
                <h2 className="text-body font-medium">待确认回复草稿</h2>
                <span className="tabular rounded-full bg-accent-soft px-2 py-0.5 text-micro font-medium text-accent">{drafts.length}</span>
              </div>
              <span className="text-caption text-fg-3">辅助草稿模式下生成，可修改后直接发出</span>
            </div>
            <ul className="divide-y divide-line-1 border-t border-line-1">
              {drafts.map((d) => {
                const value = draftEdits[d.id] ?? d.content
                const isBusy = Boolean(busyKey[`draft:${d.id}`])
                return (
                  <li key={d.id} className="flex flex-col gap-2.5 px-5 py-3.5">
                    <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-caption">
                      <Link to={`${base}/chats/${enc(d.chat_id)}`} className="text-small font-medium text-fg-1 no-underline hover:text-accent">
                        {d.chat || d.chat_id}
                      </Link>
                      {d.trigger_sender && <span className="text-fg-3">回复 {d.trigger_sender}</span>}
                      {d.trigger_preview && <span className="min-w-0 flex-1 truncate text-fg-3">「{d.trigger_preview}」</span>}
                      <span className="tabular ml-auto text-fg-4">{fmtTime(d.created_at)}</span>
                    </div>
                    <Textarea
                      value={value}
                      onChange={(e) => setDraftEdits((cur) => ({ ...cur, [d.id]: e.target.value }))}
                      rows={3}
                      className="min-h-18 text-small"
                    />
                    <div className="flex items-center justify-end gap-2">
                      <Button size="sm" variant="ghost" disabled={isBusy} onClick={() => void discardDraft(d.id)}>
                        <Trash2 />
                        丢弃
                      </Button>
                      <Button size="sm" variant="primary" disabled={isBusy || !value.trim()} onClick={() => void sendDraft(d)}>
                        {isBusy ? <Loader2 className="spin" /> : <Send />}
                        确认发送
                      </Button>
                    </div>
                  </li>
                )
              })}
            </ul>
          </Card>
        )}

        {/* 发送失败 */}
        {sendFailures.length > 0 && (
          <Card className="overflow-hidden">
            <div className="flex items-center justify-between gap-2 px-5 pt-4 pb-3">
              <div className="flex items-center gap-2">
                <AlertCircle className="size-4 text-danger" />
                <h2 className="text-body font-medium">发送失败</h2>
                <span className="tabular rounded-full bg-danger-soft px-2 py-0.5 text-micro font-medium text-danger">{sendFailures.length}</span>
              </div>
              <span className="text-caption text-fg-3">近 7 天发送出错记录</span>
            </div>
            <ul className="divide-y divide-line-1 border-t border-line-1">
              {sendFailures.map((f) => {
                const isBusy = Boolean(busyKey[`fail:${f.id}`])
                return (
                  <li key={f.id} className="flex flex-wrap items-start gap-3 px-5 py-3">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        {f.chat_id ? (
                          <Link to={`${base}/chats/${enc(f.chat_id)}`} className="text-small font-medium text-fg-1 no-underline hover:text-accent">
                            {f.chat || f.chat_id}
                          </Link>
                        ) : (
                          <span className="text-small font-medium text-fg-1">{f.chat || '未知会话'}</span>
                        )}
                        <Tag>{SOURCE_LABEL[f.source] ?? f.source}</Tag>
                        <span className="tabular text-caption text-fg-4">{fmtTime(f.created_at)}</span>
                      </div>
                      {f.content_preview && <p className="mt-0.5 truncate text-caption text-fg-2">{f.content_preview}</p>}
                      <p className="mt-0.5 text-caption text-danger">{f.error}</p>
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      {f.chat_id && (
                        <Link to={`${base}/chats/${enc(f.chat_id)}`} className="px-2 text-caption text-fg-3 no-underline hover:text-fg-1">
                          查看会话
                        </Link>
                      )}
                      <Button size="icon-sm" variant="ghost" aria-label="清除记录" disabled={isBusy} onClick={() => void dismissFailure(f.id)}>
                        {isBusy ? <Loader2 className="spin" /> : <X />}
                      </Button>
                    </div>
                  </li>
                )
              })}
            </ul>
          </Card>
        )}

        {/* 疑似漏回消息 */}
        {missed.length > 0 && (
          <Card className="overflow-hidden">
            <div className="flex items-center justify-between gap-2 px-5 pt-4 pb-3">
              <div className="flex items-center gap-2">
                <AlertTriangle className="size-4 text-warning" />
                <h2 className="text-body font-medium">疑似漏回消息</h2>
                <span className="tabular rounded-full bg-warning-soft px-2 py-0.5 text-micro font-medium text-warning">{missed.length}</span>
              </div>
              <span className="text-caption text-fg-3">近 24 小时执行失败或私聊长时间未回复</span>
            </div>
            <ul className="divide-y divide-line-1 border-t border-line-1">
              {missed.map((item) => {
                const isBusy = Boolean(busyKey[`miss:${item.msg_id}`])
                const isErr = item.reason.includes('失败') || item.reason.includes('超时')
                return (
                  <li key={item.msg_id} className="flex flex-wrap items-start gap-3 px-5 py-3">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <Link to={`${base}/chats/${enc(item.chat_id)}`} className="text-small font-medium text-fg-1 no-underline hover:text-accent">
                          {item.chat || item.chat_id}
                        </Link>
                        {item.sender && <span className="text-caption text-fg-3">{item.sender}</span>}
                        <span className={cn('inline-flex h-5 items-center rounded-full px-2 text-micro font-medium', isErr ? 'bg-danger-soft text-danger' : 'bg-warning-soft text-warning')}>
                          {item.reason}
                        </span>
                        <span className="tabular text-caption text-fg-4">{fmtTime(item.time)}</span>
                      </div>
                      {item.content && <p className="mt-0.5 truncate text-caption text-fg-2">{item.content}</p>}
                      {item.error && <p className="mt-0.5 text-caption text-danger">{item.error}</p>}
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      <Button size="sm" variant="secondary" onClick={() => navigate(`${base}/chats/${enc(item.chat_id)}`)}>
                        去回复
                      </Button>
                      <Button size="sm" variant="ghost" disabled={isBusy} onClick={() => void dismissMissed(item.msg_id, item.chat_id)}>
                        {isBusy ? <Loader2 className="spin" /> : '忽略'}
                      </Button>
                    </div>
                  </li>
                )
              })}
            </ul>
          </Card>
        )}

        {/* 最新每日工作简报 */}
        {briefing && (
          <Card className="p-5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Sparkles className="size-4 text-accent" />
                <h2 className="text-body font-medium">最新每日工作简报</h2>
                <Tag className="tabular">{briefing.date_key}</Tag>
              </div>
              <Link to={`${base}/memory`} className="inline-flex items-center gap-1 text-small text-fg-3 no-underline hover:text-fg-1">
                查看记忆与简报 <ArrowRight className="size-3.5" />
              </Link>
            </div>
            {briefing.summary && <p className="mt-2.5 text-small leading-relaxed whitespace-pre-wrap text-fg-2">{briefing.summary}</p>}
            {briefing.important_items?.length > 0 && (
              <ul className="mt-3 flex flex-col gap-1.5">
                {briefing.important_items.slice(0, 5).map((it, idx) => (
                  <li key={idx} className="flex flex-wrap items-baseline gap-2 rounded-sm bg-fill-1 px-3 py-2 text-small">
                    <span className={cn('inline-flex h-5 shrink-0 items-center rounded-full px-2 text-micro font-medium', importanceTone(it.level))}>
                      {it.level || '重点'}
                    </span>
                    <span className="font-medium text-fg-1">{it.title}</span>
                    {it.detail && <span className="min-w-0 flex-1 text-caption text-fg-2">{it.detail}</span>}
                    {it.chat_id ? (
                      <Link to={`${base}/chats/${enc(it.chat_id)}`} className="shrink-0 text-caption text-accent no-underline hover:underline">
                        {it.chat || it.chat_id}
                      </Link>
                    ) : (
                      it.chat && <Tag>{it.chat}</Tag>
                    )}
                  </li>
                ))}
              </ul>
            )}
            {briefing.followups?.length > 0 && (
              <div className="mt-3 border-t border-line-1 pt-2.5 text-caption text-fg-3">
                <span className="font-medium text-fg-2">待跟进：</span>
                {briefing.followups.slice(0, 3).map((fu, idx) => (
                  <span key={idx}>
                    {idx > 0 && ' · '}
                    {fu.who ? `${fu.who}：` : ''}
                    {fu.content}
                  </span>
                ))}
              </div>
            )}
          </Card>
        )}

        {data ? <WeekChart days={data.days} /> : <Card className="h-[230px] animate-pulse" />}

        <Tasks account={a} />

        <Card>
          <div className="flex items-center justify-between px-5 pt-4 pb-2">
            <h2 className="text-body font-medium">最近消息</h2>
            <Link to={`${base}/chats`} className="inline-flex items-center gap-1 text-small text-fg-3 no-underline hover:text-fg-1">
              全部聊天记录 <ArrowRight className="size-3.5" />
            </Link>
          </div>
          {data && !data.recent.length ? (
            <Empty title="还没有消息">启动账号后，收到的消息会出现在这里。</Empty>
          ) : (
            <ul className="pb-2">
              {data?.recent.map((m) => (
                <li key={m.id}>
                  <button
                    type="button"
                    onClick={() => navigate(`${base}/chats/${enc(m.chat_id)}`)}
                    className="flex w-full items-center gap-3 px-5 py-2 text-left hover:bg-fill-1"
                  >
                    <Avatar
                      src={m.direction === 'out' ? a.avatar : m.sender_id ? `/api/accounts/${enc(a.id)}/avatars/user/${m.sender_id}` : ''}
                      name={m.direction === 'out' ? a.name : m.sender}
                      size="sm"
                    />
                    <span className="w-28 shrink-0 truncate text-small font-medium">{m.direction === 'out' ? '我' : m.sender}</span>
                    <span className="min-w-0 flex-1 truncate text-small text-fg-2">{m.content || typeLabel(m.type)}</span>
                    <Tag className="hidden max-w-32 truncate md:inline-flex">{m.chat}</Tag>
                    <span className="tabular w-20 shrink-0 text-right text-caption text-fg-3">{fmtTime(m.time)}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>
      <Dialog open={login} onClose={() => setLogin(false)} title="扫码登录">
        {login && (
          <LoginPanel
            accountId={a.id}
            region={a.region}
            onDone={async () => {
              setLogin(false)
              await refresh()
              toast('登录成功')
            }}
          />
        )}
      </Dialog>
    </div>
  )
}
