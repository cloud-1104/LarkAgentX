import {
  ArrowUpRight, CalendarRange, Check, ChevronDown, ChevronRight,
  Copy, Database, FileText, GitCommitHorizontal, ListChecks, Loader2,
  MessageSquare, Save, Search, Send, Sparkles, Trash2,
} from 'lucide-react'
import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { type Account, type Chat, type WorkReport, api, enc } from '../api'
import { Link } from '../router'
import {
  Avatar, Button, Card, Confirm, Dialog, Empty, Input, Seg, Tag,
  attempt, cn, fmtTime, toast, usePoll,
} from '../ui'

type KindFilter = 'all' | 'daily' | 'weekly'
type ViewMode = 'edit' | 'split' | 'preview'

const CHAT_TYPE: Record<number, string> = { 1: '私聊', 2: '群聊', 3: '话题群' }

const TODO_STATUS_LABEL: Record<string, string> = {
  pending_confirm: '待确认',
  open: '待处理',
  snoozed: '已延期',
  done: '已完成',
  ignored: '已忽略',
}

interface GenerateResponse {
  mode: 'async' | 'sync'
  report?: WorkReport
  message?: string
}

interface SendResponse {
  ok: boolean
  msg_id: string
  report: WorkReport
}

function renderInline(text: string): ReactNode[] {
  const tokenRe = /(\*\*[^*]+\*\*|`[^`]+`|\*[^*\n]+\*|\[[^\]]+\]\(https?:\/\/[^)\s]+\))/g
  const parts = text.split(tokenRe)
  return parts.map((p, i) => {
    if (p.startsWith('**') && p.endsWith('**') && p.length > 4) {
      return <strong key={i} className="font-semibold text-fg-1">{p.slice(2, -2)}</strong>
    }
    if (p.startsWith('`') && p.endsWith('`') && p.length > 2) {
      return <code key={i} className="rounded-xs bg-fill-3 px-1.5 py-0.5 font-mono text-caption text-fg-1">{p.slice(1, -1)}</code>
    }
    if (p.startsWith('*') && p.endsWith('*') && p.length > 2) {
      return <em key={i} className="italic">{p.slice(1, -1)}</em>
    }
    const linkMatch = p.match(/^\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)$/)
    if (linkMatch) {
      return (
        <a key={i} href={linkMatch[2]} target="_blank" rel="noreferrer" className="text-accent underline hover:text-accent-strong">
          {linkMatch[1]}
        </a>
      )
    }
    return <span key={i}>{p}</span>
  })
}

function MarkdownPreview({ text }: { text: string }) {
  const blocks = useMemo(() => {
    const lines = (text || '').split(/\r?\n/)
    const out: ReactNode[] = []
    let i = 0
    while (i < lines.length) {
      const raw = lines[i]!
      const trimmed = raw.trim()

      // 代码块
      if (trimmed.startsWith('```')) {
        const codeLines: string[] = []
        i++
        while (i < lines.length && !lines[i]!.trim().startsWith('```')) {
          codeLines.push(lines[i]!)
          i++
        }
        i++ // skip closing fence
        out.push(
          <pre key={`code-${i}`} className="my-2 overflow-x-auto rounded-sm bg-fill-2 p-3 font-mono text-caption text-fg-1">
            <code>{codeLines.join('\n')}</code>
          </pre>,
        )
        continue
      }

      if (!trimmed) {
        out.push(<div key={`sp-${i}`} className="h-2" />)
        i++
        continue
      }

      if (/^-{3,}$|^\*{3,}$/.test(trimmed)) {
        out.push(<hr key={`hr-${i}`} className="my-3 border-line-2" />)
        i++
        continue
      }

      if (trimmed.startsWith('#### ')) {
        out.push(<h4 key={`h4-${i}`} className="mt-3 mb-1 text-small font-semibold text-fg-1">{renderInline(trimmed.slice(5))}</h4>)
        i++
        continue
      }
      if (trimmed.startsWith('### ')) {
        out.push(<h3 key={`h3-${i}`} className="mt-3.5 mb-1 text-body font-semibold text-fg-1">{renderInline(trimmed.slice(4))}</h3>)
        i++
        continue
      }
      if (trimmed.startsWith('## ')) {
        out.push(<h2 key={`h2-${i}`} className="mt-4 mb-1.5 text-lead font-semibold text-fg-1">{renderInline(trimmed.slice(3))}</h2>)
        i++
        continue
      }
      if (trimmed.startsWith('# ')) {
        out.push(<h1 key={`h1-${i}`} className="mt-2 mb-2 text-title font-semibold text-fg-1">{renderInline(trimmed.slice(2))}</h1>)
        i++
        continue
      }

      if (trimmed.startsWith('> ')) {
        out.push(
          <blockquote key={`bq-${i}`} className="my-1.5 border-l-2 border-accent pl-3 text-small text-fg-2">
            {renderInline(trimmed.slice(2))}
          </blockquote>,
        )
        i++
        continue
      }

      const ulMatch = raw.match(/^(\s*)[-*•]\s+(.*)$/)
      if (ulMatch) {
        const indent = Math.min(3, Math.floor((ulMatch[1]?.length || 0) / 2))
        out.push(
          <div key={`ul-${i}`} className="flex items-start gap-2 text-small text-fg-1" style={{ paddingLeft: `${indent * 16 + 4}px` }}>
            <span className="mt-2 size-1.5 shrink-0 rounded-full bg-fg-3" aria-hidden="true" />
            <span className="min-w-0 flex-1 break-words">{renderInline(ulMatch[2]!)}</span>
          </div>,
        )
        i++
        continue
      }

      const olMatch = raw.match(/^(\s*)(\d+)\.\s+(.*)$/)
      if (olMatch) {
        const indent = Math.min(3, Math.floor((olMatch[1]?.length || 0) / 2))
        out.push(
          <div key={`ol-${i}`} className="flex items-start gap-2 text-small text-fg-1" style={{ paddingLeft: `${indent * 16 + 4}px` }}>
            <span className="tabular shrink-0 font-medium text-fg-3">{olMatch[2]}.</span>
            <span className="min-w-0 flex-1 break-words">{renderInline(olMatch[3]!)}</span>
          </div>,
        )
        i++
        continue
      }

      out.push(<p key={`p-${i}`} className="text-small text-fg-1 break-words">{renderInline(trimmed)}</p>)
      i++
    }
    return out
  }, [text])

  if (!text.trim()) {
    return <div className="py-10 text-center text-small text-fg-3">正文为空，在左侧编辑区输入 Markdown 内容即可实时预览。</div>
  }
  return <div className="flex flex-col gap-1 leading-relaxed">{blocks}</div>
}

export function ReportsPage({ account: a }: { account: Account }) {
  const [reports, setReports] = useState<WorkReport[] | null>(null)
  const [kindFilter, setKindFilter] = useState<KindFilter>('all')
  const [selectedId, setSelectedId] = useState<number | null>(null)

  const [draftTitle, setDraftTitle] = useState('')
  const [draftContent, setDraftContent] = useState('')
  const [viewMode, setViewMode] = useState<ViewMode>('split')
  const [evidenceOpen, setEvidenceOpen] = useState(false)

  const [generating, setGenerating] = useState<'daily' | 'weekly' | null>(null)
  const [awaitingAsync, setAwaitingAsync] = useState(false)
  const asyncBaselineRef = useRef<{ maxId: number; startedAt: number } | null>(null)

  const [saving, setSaving] = useState(false)
  const [copied, setCopied] = useState(false)
  const [deleting, setDeleting] = useState<WorkReport | null>(null)

  // 发送到飞书 Dialog
  const [sendOpen, setSendOpen] = useState(false)
  const [chats, setChats] = useState<Chat[]>([])
  const [chatQuery, setChatQuery] = useState('')
  const [targetChatId, setTargetChatId] = useState('')
  const [sending, setSending] = useState(false)

  const base = `/accounts/${enc(a.id)}/reports`

  const loadReports = useCallback(async (overrideKind?: KindFilter) => {
    try {
      const k = overrideKind ?? kindFilter
      const list = await api<WorkReport[]>('GET', `${base}?kind=${enc(k)}`)
      const rows = Array.isArray(list) ? list : []
      setReports(rows)

      // 若正在等待异步生成完成，检测到新报告时自动选中
      if (asyncBaselineRef.current) {
        const { maxId, startedAt } = asyncBaselineRef.current
        const fresh = rows.find((r) => r.id > maxId)
        if (fresh) {
          asyncBaselineRef.current = null
          setAwaitingAsync(false)
          setSelectedId(fresh.id)
          toast(`新${fresh.kind === 'weekly' ? '周报' : '日报'}已生成`)
        } else if (Date.now() - startedAt > 120_000) {
          asyncBaselineRef.current = null
          setAwaitingAsync(false)
        }
      }
      return rows
    } catch {
      return null
    }
  }, [base, kindFilter])

  useEffect(() => {
    setReports(null)
    setSelectedId(null)
    asyncBaselineRef.current = null
    setAwaitingAsync(false)
  }, [a.id])

  useEffect(() => {
    void loadReports()
  }, [loadReports])

  useEffect(() => {
    api<Chat[]>('GET', `/accounts/${enc(a.id)}/chats`)
      .then((list) => setChats(Array.isArray(list) ? list : []))
      .catch(() => {})
  }, [a.id])

  usePoll(() => {
    void loadReports()
  }, awaitingAsync ? 2500 : 8000)

  const selected = useMemo(
    () => reports?.find((r) => r.id === selectedId) || null,
    [reports, selectedId],
  )

  // 自动选中第一条
  useEffect(() => {
    if (!reports?.length) {
      if (selectedId !== null) setSelectedId(null)
      return
    }
    if (selectedId === null || !reports.some((r) => r.id === selectedId)) {
      setSelectedId(reports[0]!.id)
    }
  }, [reports, selectedId])

  const dirty = !!selected && (draftTitle !== selected.title || draftContent !== selected.content)
  const syncedIdRef = useRef<number | null>(null)

  // 切换选中报告时同步编辑区；轮询刷新同一条时，不覆盖用户未保存修改
  useEffect(() => {
    if (!selected) {
      syncedIdRef.current = null
      setDraftTitle('')
      setDraftContent('')
      return
    }
    if (syncedIdRef.current !== selected.id) {
      syncedIdRef.current = selected.id
      setDraftTitle(selected.title)
      setDraftContent(selected.content)
      setEvidenceOpen(false)
    }
  }, [selected])

  const generate = (kind: 'daily' | 'weekly') => attempt(async () => {
    setGenerating(kind)
    try {
      const prevMaxId = Math.max(0, ...(reports || []).map((r) => r.id))
      const res = await api<GenerateResponse>('POST', `${base}/generate`, { kind })
      if (kindFilter !== 'all' && kindFilter !== kind) {
        setKindFilter('all')
      }
      if (res.mode === 'sync' && res.report) {
        const list = await loadReports(kindFilter !== 'all' && kindFilter !== kind ? 'all' : kindFilter)
        if (!list?.some((r) => r.id === res.report!.id)) {
          setReports((cur) => [res.report!, ...(cur || [])])
        }
        syncedIdRef.current = null
        setSelectedId(res.report.id)
        toast(`已生成${kind === 'weekly' ? '本周周报' : '今日日报'}初稿`)
      } else {
        asyncBaselineRef.current = { maxId: prevMaxId, startedAt: Date.now() }
        setAwaitingAsync(true)
        toast(`已开始生成${kind === 'weekly' ? '本周周报' : '今日日报'}，完成后会自动出现在列表中`)
      }
    } finally {
      setGenerating(null)
    }
  })

  const saveReport = () => attempt(async () => {
    if (!selected || !draftTitle.trim() || saving) return
    setSaving(true)
    try {
      const updated = await api<WorkReport>('PUT', `${base}/${selected.id}`, {
        title: draftTitle.trim(),
        content: draftContent,
      })
      setReports((cur) => cur?.map((r) => (r.id === updated.id ? updated : r)) || [updated])
      setDraftTitle(updated.title)
      setDraftContent(updated.content)
      toast('报告已保存')
    } finally {
      setSaving(false)
    }
  })

  const copyMarkdown = () => attempt(async () => {
    const content = draftContent
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(content)
    } else {
      const ta = document.createElement('textarea')
      ta.value = content
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    setCopied(true)
    toast('已复制 Markdown 内容')
    setTimeout(() => setCopied(false), 1800)
  })

  const confirmDelete = () => attempt(async () => {
    if (!deleting) return
    const id = deleting.id
    await api('DELETE', `${base}/${id}`)
    setDeleting(null)
    if (selectedId === id) {
      syncedIdRef.current = null
      setSelectedId(null)
    }
    await loadReports()
    toast('已删除报告')
  })

  const openSendDialog = () => {
    if (!selected) return
    setTargetChatId(selected.target_chat_id || chats[0]?.chat_id || '')
    setChatQuery('')
    setSendOpen(true)
  }

  const sendReport = () => attempt(async () => {
    if (!selected || !targetChatId || !draftContent.trim() || sending) return
    setSending(true)
    try {
      // 如果标题也被修改，先持久化标题
      if (draftTitle.trim() && draftTitle.trim() !== selected.title) {
        await api('PUT', `${base}/${selected.id}`, { title: draftTitle.trim(), content: draftContent })
      }
      const res = await api<SendResponse>('POST', `${base}/${selected.id}/send`, {
        chat_id: targetChatId,
        content: draftContent,
      })
      if (res?.report) {
        setReports((cur) => cur?.map((r) => (r.id === res.report.id ? res.report : r)) || [res.report])
        setDraftTitle(res.report.title)
        setDraftContent(res.report.content)
      } else {
        await loadReports()
      }
      setSendOpen(false)
      toast('报告已发送到飞书')
    } finally {
      setSending(false)
    }
  })

  const filteredChats = useMemo(() => {
    const kw = chatQuery.trim().toLowerCase()
    if (!kw) return chats
    return chats.filter((c) => (c.name || c.chat_id).toLowerCase().includes(kw) || c.chat_id.toLowerCase().includes(kw))
  }, [chats, chatQuery])

  const ev = selected?.evidence || {}
  const evChats = ev.chats || []
  const evCommits = ev.commits || []
  const evDone = ev.done_todos || []
  const evOpen = ev.open_todos || []
  const evMsgCount = ev.message_count ?? 0

  return (
    <div className="flex h-full flex-col overflow-hidden">
      {/* 顶部工具栏 */}
      <div className="flex shrink-0 flex-wrap items-center gap-x-4 gap-y-2.5 border-b border-line-1 px-5 py-3.5">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 className="text-title font-medium">工作日报与周报</h1>
            {awaitingAsync && (
              <span className="inline-flex h-6 items-center gap-1.5 rounded-full bg-accent-soft px-2.5 text-caption font-medium text-accent">
                <Loader2 className="spin size-3" />正在后台生成…
              </span>
            )}
          </div>
          <p className="text-caption text-fg-3">自动汇总飞书消息、Git 提交与待办进展生成初稿，审核润色后一键发送到飞书。</p>
        </div>

        <Seg<KindFilter>
          value={kindFilter}
          onChange={setKindFilter}
          options={[
            { value: 'all', label: '全部' },
            { value: 'daily', label: '日报' },
            { value: 'weekly', label: '周报' },
          ]}
        />

        <div className="flex flex-wrap items-center gap-2">
          <Button disabled={generating !== null} onClick={() => void generate('daily')}>
            {generating === 'daily' ? <Loader2 className="spin" /> : <Sparkles />}
            生成今日日报
          </Button>
          <Button disabled={generating !== null} onClick={() => void generate('weekly')}>
            {generating === 'weekly' ? <Loader2 className="spin" /> : <CalendarRange />}
            生成本周周报
          </Button>
        </div>
      </div>

      {/* 主体 Master-Detail */}
      <div className="grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)] grid-rows-[minmax(140px,34%)_minmax(0,1fr)] min-[860px]:grid-cols-[300px_minmax(0,1fr)] min-[860px]:grid-rows-1">
        {/* 左侧列表 */}
        <aside className="flex min-h-0 flex-col border-b border-line-1 bg-surface-1/40 min-[860px]:border-r min-[860px]:border-b-0">
          <ul className="page-scroll min-h-0 flex-1 space-y-1 p-2">
            {reports === null ? (
              <li className="px-3 py-8 text-center text-small text-fg-3">加载报告列表…</li>
            ) : !reports.length ? (
              <li>
                <Empty icon={<FileText />} title="还没有工作报告">
                  点击右上角生成今日日报或本周周报。
                </Empty>
              </li>
            ) : (
              reports.map((r) => {
                const active = r.id === selectedId
                return (
                  <li key={r.id}>
                    <button
                      type="button"
                      onClick={() => setSelectedId(r.id)}
                      className={cn(
                        'flex w-full flex-col gap-1.5 rounded-sm px-3 py-2.5 text-left transition-colors hover:bg-fill-2',
                        active && 'bg-fill-3 hover:bg-fill-3',
                      )}
                    >
                      <div className="flex items-center gap-1.5">
                        <span
                          className={cn(
                            'inline-flex h-5 items-center rounded-full px-2 text-micro font-medium',
                            r.kind === 'weekly' ? 'bg-warning-soft text-warning' : 'bg-accent-soft text-accent',
                          )}
                        >
                          {r.kind === 'weekly' ? '周报' : '日报'}
                        </span>
                        <span className="tabular font-mono text-micro text-fg-3">{r.period_key}</span>
                        <span
                          className={cn(
                            'ml-auto inline-flex h-5 items-center rounded-full px-2 text-micro font-medium',
                            r.status === 'sent' ? 'bg-success-soft text-success' : 'bg-fill-2 text-fg-2',
                          )}
                        >
                          {r.status === 'sent' ? '已发送' : '草稿'}
                        </span>
                      </div>
                      <div className="truncate text-small font-medium text-fg-1">{r.title || '未命名报告'}</div>
                      <div className="flex items-center justify-between gap-2 text-micro text-fg-3">
                        <span className="tabular">{fmtTime(r.created_at)}</span>
                        {r.status === 'sent' && (r.target_chat_name || r.target_chat_id) && (
                          <span className="truncate">发至 {r.target_chat_name || r.target_chat_id}</span>
                        )}
                      </div>
                    </button>
                  </li>
                )
              })
            )}
          </ul>
        </aside>

        {/* 右侧编辑与预览 */}
        {selected ? (
          <section className="page-scroll flex min-h-0 min-w-0 flex-col">
            <div className="mx-auto flex w-full max-w-[960px] flex-col gap-4 p-5">
              {/* 标题与主操作栏 */}
              <div className="flex flex-wrap items-center gap-2.5">
                <Input
                  value={draftTitle}
                  maxLength={256}
                  onChange={(e) => setDraftTitle(e.target.value)}
                  placeholder="输入报告标题"
                  className="min-w-52 flex-1 font-medium"
                />
                <Seg<ViewMode>
                  value={viewMode}
                  onChange={setViewMode}
                  options={[
                    { value: 'edit', label: '编辑' },
                    { value: 'split', label: '分栏' },
                    { value: 'preview', label: '预览' },
                  ]}
                />
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <span
                  className={cn(
                    'inline-flex h-6 items-center rounded-full px-2.5 text-caption font-medium',
                    selected.kind === 'weekly' ? 'bg-warning-soft text-warning' : 'bg-accent-soft text-accent',
                  )}
                >
                  {selected.kind === 'weekly' ? '工作周报' : '工作日报'} · {selected.period_key}
                </span>
                <span
                  className={cn(
                    'inline-flex h-6 items-center rounded-full px-2.5 text-caption font-medium',
                    selected.status === 'sent' ? 'bg-success-soft text-success' : 'bg-fill-2 text-fg-2',
                  )}
                >
                  {selected.status === 'sent' ? '已发送' : '草稿'}
                </span>
                {selected.status === 'sent' && selected.target_chat_id && (
                  <Link
                    to={`/a/${enc(a.id)}/chats/${enc(selected.target_chat_id)}`}
                    className="inline-flex items-center gap-1 text-caption text-accent no-underline hover:underline"
                  >
                    已发至 {selected.target_chat_name || selected.target_chat_id}
                    {selected.sent_at > 0 && `（${fmtTime(selected.sent_at)}）`}
                    <ArrowUpRight className="size-3" />
                  </Link>
                )}
                {dirty && <span className="text-caption text-warning">有未保存修改</span>}

                <div className="ml-auto flex flex-wrap items-center gap-1.5">
                  <Button size="sm" disabled={!dirty || !draftTitle.trim() || saving} onClick={saveReport}>
                    {saving ? <Loader2 className="spin" /> : <Save />}
                    保存
                  </Button>
                  <Button size="sm" variant="ghost" onClick={copyMarkdown}>
                    {copied ? <Check className="text-success" /> : <Copy />}
                    复制 Markdown
                  </Button>
                  <Button
                    size="icon-sm"
                    variant="ghost"
                    aria-label="删除报告"
                    className="hover:bg-danger-soft hover:text-danger"
                    onClick={() => setDeleting(selected)}
                  >
                    <Trash2 />
                  </Button>
                  <Button size="sm" variant="primary" disabled={!draftContent.trim()} onClick={openSendDialog}>
                    <Send />确认并发送到飞书
                  </Button>
                </div>
              </div>

              {/* 编辑 / 预览区 */}
              <div className={cn('grid gap-4', viewMode === 'split' ? 'grid-cols-1 xl:grid-cols-2' : 'grid-cols-1')}>
                {(viewMode === 'edit' || viewMode === 'split') && (
                  <Card className="flex flex-col overflow-hidden">
                    <div className="flex items-center justify-between border-b border-line-1 px-4 py-2 text-caption text-fg-3">
                      <span>Markdown 正文</span>
                      <span className="tabular">{draftContent.length} 字</span>
                    </div>
                    <textarea
                      value={draftContent}
                      onChange={(e) => setDraftContent(e.target.value)}
                      placeholder="在这里编辑日报/周报内容（支持 Markdown 标题、列表、加粗与代码）"
                      className="min-h-[360px] w-full flex-1 resize-y bg-transparent p-4 font-mono text-small leading-relaxed text-fg-1 outline-none placeholder:text-fg-4"
                    />
                  </Card>
                )}

                {(viewMode === 'preview' || viewMode === 'split') && (
                  <Card className="flex flex-col overflow-hidden">
                    <div className="flex items-center justify-between border-b border-line-1 px-4 py-2 text-caption text-fg-3">
                      <span>预览效果</span>
                      <span>发送到飞书时将自动按 Markdown 渲染</span>
                    </div>
                    <div className="min-h-[360px] overflow-y-auto p-5">
                      <MarkdownPreview text={draftContent} />
                    </div>
                  </Card>
                )}
              </div>

              {/* 可折叠 数据依据来源 */}
              <Card className="overflow-hidden">
                <button
                  type="button"
                  onClick={() => setEvidenceOpen((v) => !v)}
                  className="flex w-full flex-wrap items-center gap-2.5 px-5 py-3.5 text-left transition-colors hover:bg-fill-1"
                >
                  {evidenceOpen ? <ChevronDown className="size-4 text-fg-3" /> : <ChevronRight className="size-4 text-fg-3" />}
                  <Database className="size-4 text-accent" />
                  <span className="text-body font-medium text-fg-1">数据依据来源</span>
                  <div className="ml-auto flex flex-wrap items-center gap-1.5">
                    <Tag className="tabular">消息 {evMsgCount}</Tag>
                    <Tag className="tabular">会话 {evChats.length}</Tag>
                    <Tag className="tabular">Git 提交 {evCommits.length}</Tag>
                    <Tag className="tabular">已完待办 {evDone.length}</Tag>
                    <Tag className="tabular">未完待办 {evOpen.length}</Tag>
                  </div>
                </button>

                {evidenceOpen && (
                  <div className="flex flex-col gap-4 border-t border-line-1 p-5">
                    {ev.start_at && ev.end_at ? (
                      <div className="tabular text-caption text-fg-3">
                        统计时间范围：{fmtTime(ev.start_at)} ~ {fmtTime(ev.end_at)}（共采集 {evMsgCount} 条飞书消息）
                      </div>
                    ) : null}

                    {!evMsgCount && !evChats.length && !evCommits.length && !evDone.length && !evOpen.length ? (
                      <div className="text-small text-fg-3">本周期暂无自动采集的数据依据记录。</div>
                    ) : (
                      <>
                        {evChats.length > 0 && (
                          <div className="flex flex-col gap-2">
                            <h3 className="flex items-center gap-1.5 text-caption font-medium text-fg-2">
                              <MessageSquare className="size-3.5" />涉及会话（{evChats.length}）
                            </h3>
                            <div className="flex flex-wrap gap-1.5">
                              {evChats.map((c) => (
                                <Link
                                  key={c.chat_id}
                                  to={`/a/${enc(a.id)}/chats/${enc(c.chat_id)}`}
                                  className="inline-flex items-center gap-1.5 rounded-full bg-fill-2 px-2.5 py-1 text-caption text-fg-1 no-underline hover:bg-fill-3"
                                >
                                  <span className="max-w-44 truncate">{c.chat_name || c.chat_id}</span>
                                  <span className="tabular text-micro text-fg-3">{c.count} 条</span>
                                  <ArrowUpRight className="size-3 text-fg-3" />
                                </Link>
                              ))}
                            </div>
                          </div>
                        )}

                        {evCommits.length > 0 && (
                          <div className="flex flex-col gap-2">
                            <h3 className="flex items-center gap-1.5 text-caption font-medium text-fg-2">
                              <GitCommitHorizontal className="size-3.5" />Git 提交记录（{evCommits.length}）
                            </h3>
                            <ul className="divide-y divide-line-1 rounded-md bg-fill-1 ring-1 ring-line-1 ring-inset">
                              {evCommits.map((c, idx) => (
                                <li key={`${c.repo}-${c.hash}-${idx}`} className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1 px-3.5 py-2 text-small">
                                  <Tag className="bg-accent-soft text-accent">{c.repo}</Tag>
                                  <code className="font-mono text-caption text-fg-2">{c.hash}</code>
                                  <span className="min-w-0 flex-1 text-fg-1 break-words">{c.subject}</span>
                                  <span className="tabular text-micro text-fg-3">
                                    {[c.author, c.time].filter(Boolean).join(' · ')}
                                  </span>
                                </li>
                              ))}
                            </ul>
                          </div>
                        )}

                        {evDone.length > 0 && (
                          <div className="flex flex-col gap-2">
                            <h3 className="flex items-center gap-1.5 text-caption font-medium text-fg-2">
                              <ListChecks className="size-3.5 text-success" />本周期已完成待办（{evDone.length}）
                            </h3>
                            <ul className="divide-y divide-line-1 rounded-md bg-fill-1 ring-1 ring-line-1 ring-inset">
                              {evDone.map((t) => (
                                <li key={t.id} className="flex items-center gap-2 px-3.5 py-2 text-small">
                                  <Check className="size-3.5 shrink-0 text-success" />
                                  <span className="min-w-0 flex-1 text-fg-1 break-words">{t.title}</span>
                                  {t.chat && <Tag>{t.chat}</Tag>}
                                </li>
                              ))}
                            </ul>
                          </div>
                        )}

                        {evOpen.length > 0 && (
                          <div className="flex flex-col gap-2">
                            <h3 className="flex items-center gap-1.5 text-caption font-medium text-fg-2">
                              <ListChecks className="size-3.5 text-warning" />未完成 / 待跟进待办（{evOpen.length}）
                            </h3>
                            <ul className="divide-y divide-line-1 rounded-md bg-fill-1 ring-1 ring-line-1 ring-inset">
                              {evOpen.map((t) => (
                                <li key={t.id} className="flex flex-wrap items-center gap-2 px-3.5 py-2 text-small">
                                  <Tag className="bg-warning-soft text-warning">{TODO_STATUS_LABEL[t.status] || t.status}</Tag>
                                  <span className="min-w-0 flex-1 text-fg-1 break-words">{t.title}</span>
                                  {t.due && <span className="text-caption text-fg-3">截止 {t.due}</span>}
                                  {t.chat && <Tag>{t.chat}</Tag>}
                                </li>
                              ))}
                            </ul>
                          </div>
                        )}
                      </>
                    )}
                  </div>
                )}
              </Card>
            </div>
          </section>
        ) : (
          <div className="grid place-items-center p-6">
            <Empty icon={<FileText />} title="选择或生成一份工作报告">
              <p className="mb-4">左侧选择已生成的日报/周报进行编辑与发送，或立刻生成一份新的报告草稿。</p>
              <div className="flex flex-wrap justify-center gap-2">
                <Button variant="primary" disabled={generating !== null} onClick={() => void generate('daily')}>
                  <Sparkles />生成今日日报
                </Button>
                <Button disabled={generating !== null} onClick={() => void generate('weekly')}>
                  <CalendarRange />生成本周周报
                </Button>
              </div>
            </Empty>
          </div>
        )}
      </div>

      {/* 发送到飞书 Dialog */}
      <Dialog open={sendOpen} onClose={() => setSendOpen(false)} title="确认并发送到飞书" width="max-w-lg">
        <div className="flex flex-col gap-4">
          <p className="text-small text-fg-2">
            选择目标飞书会话后，将把当前编辑区中的最新正文以 Markdown 格式发送出去。
          </p>

          {!a.has_credentials && (
            <div className="rounded-md bg-warning-soft px-3.5 py-2.5 text-small text-warning">
              当前账号尚未登录，请先扫码登录后再发送。
            </div>
          )}

          <div className="flex flex-col gap-2">
            <div className="relative">
              <Search className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-fg-4" />
              <input
                value={chatQuery}
                onChange={(e) => setChatQuery(e.target.value)}
                placeholder="搜索群聊或联系人"
                autoComplete="off"
                className="h-8 w-full rounded-full bg-fill-2 pr-3 pl-8 text-small text-fg-1 outline-none ring-1 ring-transparent ring-inset placeholder:text-fg-4 focus:ring-accent-ring"
              />
            </div>

            <div className="max-h-60 overflow-y-auto rounded-md bg-fill-1 p-1.5 ring-1 ring-line-1 ring-inset">
              {filteredChats.map((c) => {
                const picked = c.chat_id === targetChatId
                const name = c.name || c.chat_id
                return (
                  <button
                    key={c.chat_id}
                    type="button"
                    onClick={() => setTargetChatId(c.chat_id)}
                    className={cn(
                      'flex w-full items-center gap-2.5 rounded-sm px-2.5 py-2 text-left transition-colors hover:bg-fill-2',
                      picked && 'bg-accent-soft ring-1 ring-accent/40 ring-inset hover:bg-accent-soft',
                    )}
                  >
                    <Avatar src={c.avatar} name={name} size="sm" />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-small font-medium text-fg-1">{name}</span>
                      <span className="block truncate text-micro text-fg-3">{CHAT_TYPE[c.chat_type] ?? '会话'}</span>
                    </span>
                    {picked && <Check className="size-4 shrink-0 text-accent" />}
                  </button>
                )
              })}
              {!filteredChats.length && (
                <div className="px-3 py-6 text-center text-caption text-fg-3">
                  {chats.length ? '没有匹配的会话' : '暂无可选会话，请先启动账号同步聊天列表'}
                </div>
              )}
            </div>
          </div>

          <div className="rounded-md bg-fill-1 px-3.5 py-2.5 text-caption text-fg-2 ring-1 ring-line-1 ring-inset">
            <div className="font-medium text-fg-1">{draftTitle || selected?.title}</div>
            <div className="mt-1 line-clamp-3 whitespace-pre-wrap text-fg-3">{draftContent}</div>
          </div>

          <div className="flex justify-end gap-2 pt-1">
            <Button variant="ghost" onClick={() => setSendOpen(false)}>取消</Button>
            <Button
              variant="primary"
              disabled={!targetChatId || !draftContent.trim() || sending || !a.has_credentials}
              onClick={sendReport}
            >
              {sending ? <Loader2 className="spin" /> : <Send />}
              确认发送
            </Button>
          </div>
        </div>
      </Dialog>

      <Confirm
        open={!!deleting}
        onClose={() => setDeleting(null)}
        title="删除工作报告"
        body={`确定要删除「${deleting?.title ?? ''}」吗？删除后无法恢复。`}
        ok="删除"
        onOk={confirmDelete}
      />
    </div>
  )
}
