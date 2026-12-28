import {
  ArrowDownToLine,
  Check,
  Eraser,
  FileText,
  Folder,
  Loader2,
  MessagesSquare,
  Pause,
  Play,
  ScrollText,
  Search,
  Send,
  Trash2,
  X,
} from 'lucide-react'
import { type KeyboardEvent, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  type Account,
  type Chat,
  type MemoryProject,
  type Message,
  type ReplyDraft,
  type TakeoverInfo,
  type Topic,
  api,
  enc,
} from '../api'
import { Link, navigate } from '../router'
import { Avatar, Button, Dialog, Empty, Switch, Tag, Textarea, Tip, attempt, cn, fmtDay, fmtTime, toast, typeLabel, usePoll } from '../ui'

const CHAT_TYPE: Record<number, string> = { 1: '私聊', 2: '群聊', 3: '话题群' }
const WIDE = '(min-width: 821px)'

function fmtRemain(sec: number): string {
  const s = Math.max(0, Math.floor(sec))
  if (s < 60) return `${s}s`
  const m = Math.ceil(s / 60)
  if (m < 60) return `${m}m`
  const h = Math.floor(m / 60)
  const rm = m % 60
  return rm ? `${h}h${rm}m` : `${h}h`
}

export function Chats({ account: a, chatId }: { account: Account; chatId: string }) {
  const [chats, setChats] = useState<Chat[] | null>(null)
  const [query, setQuery] = useState('')
  const load = () => api<Chat[]>('GET', `/accounts/${enc(a.id)}/chats`).then(setChats).catch(() => {})
  useEffect(() => void load(), [a.id])
  usePoll(() => void load(), 6000)

  // 宽屏下进来默认打开最新的会话
  useEffect(() => {
    if (!chatId && chats?.length && matchMedia(WIDE).matches) navigate(`/a/${enc(a.id)}/chats/${enc(chats[0]!.chat_id)}`, { replace: true })
  }, [chatId, chats, a.id])

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase()
    return q ? chats?.filter((c) => (c.name || c.chat_id).toLowerCase().includes(q)) : chats
  }, [chats, query])
  const current = chats?.find((c) => c.chat_id === chatId)

  return (
    <div className="grid h-full grid-cols-[minmax(0,1fr)] grid-rows-[minmax(120px,36%)_minmax(0,1fr)] min-[821px]:grid-cols-[300px_minmax(0,1fr)] min-[821px]:grid-rows-1">
      <aside className="flex min-h-0 flex-col border-b border-line-1 bg-surface-1/40 min-[821px]:border-r min-[821px]:border-b-0">
        <div className="relative shrink-0 p-3">
          <Search className="pointer-events-none absolute top-1/2 left-6 size-3.5 -translate-y-1/2 text-fg-4" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索会话"
            autoComplete="off"
            className="h-8 w-full rounded-full bg-fill-2 pr-3 pl-8 text-small outline-none ring-1 ring-transparent ring-inset placeholder:text-fg-4 focus:ring-accent-ring"
          />
        </div>
        <ul className="page-scroll min-h-0 flex-1 px-2 pb-2">
          {shown?.map((c) => {
            const name = c.name || c.chat_id
            const who = c.last_direction === 'out' ? '我： ' : c.chat_type !== 1 && c.last_sender ? `${c.last_sender}: ` : ''
            const paused = Boolean(c.takeover?.paused)
            const draftCount = c.pending_drafts ?? 0
            return (
              <li key={c.chat_id}>
                <Link
                  to={`/a/${enc(a.id)}/chats/${enc(c.chat_id)}`}
                  className={cn('flex gap-2.5 rounded-sm px-2.5 py-2 text-fg-1 no-underline hover:bg-fill-2', c.chat_id === chatId && 'bg-fill-3 hover:bg-fill-3')}
                >
                  <Avatar src={c.avatar} name={name} size="lg" />
                  <span className="min-w-0 flex-1">
                    <span className="flex items-baseline gap-1.5">
                      <span className="min-w-0 flex-1 truncate text-small font-medium">{name}</span>
                      {paused && (
                        <span title={c.takeover?.reason || '人工接管暂停中'} className="self-center text-warning">
                          <Pause className="size-3 shrink-0" aria-label="人工接管暂停中" />
                        </span>
                      )}
                      {c.has_prompt && <ScrollText className="size-3 shrink-0 self-center text-accent" aria-label="已配置会话规则" />}
                      <span className="tabular shrink-0 text-micro text-fg-3">{fmtTime(c.last_time)}</span>
                    </span>
                    <span className="flex items-center gap-1.5">
                      <span className="min-w-0 flex-1 truncate text-caption text-fg-3">
                        {who}
                        {c.last_content || '[消息]'}
                      </span>
                      {draftCount > 0 && (
                        <span
                          title={`有 ${draftCount} 条待确认回复草稿`}
                          className="tabular inline-flex h-4 shrink-0 items-center rounded-full bg-accent-soft px-1.5 text-micro font-medium text-accent"
                        >
                          草稿 {draftCount}
                        </span>
                      )}
                    </span>
                  </span>
                </Link>
              </li>
            )
          })}
          {chats && !shown?.length && (
            <li>
              <Empty title={chats.length ? '没有匹配的会话' : '还没有会话'}>
                {chats.length ? '换个关键词试试。' : '启动账号收到消息后，会话会出现在这里。'}
              </Empty>
            </li>
          )}
        </ul>
      </aside>
      {chatId ? (
        <Thread key={chatId} account={a} chatId={chatId} chat={current} onChanged={load} />
      ) : (
        <div className="grid place-items-center">
          <Empty icon={<MessagesSquare />} title="选择一个会话">
            在左边选一个会话查看聊天记录。
          </Empty>
        </div>
      )}
    </div>
  )
}

const sameBlock = (a: Message | undefined, b: Message) =>
  !!a && a.direction === b.direction && a.sender_id === b.sender_id && a.agent === b.agent && b.time - a.time < 300 && fmtDay(a.time) === fmtDay(b.time)

const isMedia = (m: Message) => !m.content || (m.type !== 'TEXT' && m.type !== 'POST' && /^\[/.test(m.content))

function byTime(x: Message, y: Message) {
  return x.time - y.time || x.id - y.id
}

function Thread({ account: a, chatId, chat, onChanged }: { account: Account; chatId: string; chat?: Chat; onChanged: () => void }) {
  const [msgs, setMsgs] = useState<Message[] | null>(null)
  const [hasMore, setHasMore] = useState(false)
  const [topics, setTopics] = useState<Topic[]>([])
  const [anchor, setAnchor] = useState<string | null>(null) // null = 全部，'' = 主会话，其它 = 某个话题
  const [draft, setDraft] = useState('')
  const [sending, setSending] = useState(false)
  const [pulling, setPulling] = useState(false)
  const [promptOpen, setPromptOpen] = useState(false)
  const [promptDraft, setPromptDraft] = useState('')
  const [promptLoading, setPromptLoading] = useState(false)
  const [promptSaving, setPromptSaving] = useState(false)

  // 人工接管暂停状态
  const [takeover, setTakeover] = useState<TakeoverInfo | null>(null)
  const [takeoverBusy, setTakeoverBusy] = useState(false)
  const [nowSec, setNowSec] = useState(() => Math.floor(Date.now() / 1000))

  // 项目记忆绑定浮层
  const [projOpen, setProjOpen] = useState(false)
  const [projects, setProjects] = useState<MemoryProject[] | null>(null)
  const [projLoading, setProjLoading] = useState(false)
  const [projSaving, setProjSaving] = useState(false)
  const [boundIds, setBoundIds] = useState<string[]>(chat?.project_ids ?? [])
  const projWrap = useRef<HTMLDivElement>(null)

  // 当前会话的待确认回复草稿
  const [pendingDrafts, setPendingDrafts] = useState<ReplyDraft[]>([])
  const [draftEdits, setDraftEdits] = useState<Record<number, string>>({})
  const [draftBusy, setDraftBusy] = useState<Record<number, boolean>>({})

  const box = useRef<HTMLDivElement>(null)
  const stick = useRef(true)
  const keepFrom = useRef<number | null>(null)
  const acctBase = `/accounts/${enc(a.id)}`
  const base = `${acctBase}/chats/${enc(chatId)}`
  const name = chat?.name || chatId

  useEffect(() => {
    if (chat?.project_ids) setBoundIds(chat.project_ids)
  }, [chat?.project_ids?.join(',')])

  const loadTakeover = () => api<TakeoverInfo>('GET', `${base}/takeover`).then(setTakeover).catch(() => {})
  const loadDrafts = () =>
    api<ReplyDraft[]>('GET', `${acctBase}/drafts?status=pending&chat_id=${enc(chatId)}`)
      .then(setPendingDrafts)
      .catch(() => {})

  const url = (extra: Record<string, string>) => {
    const p = new URLSearchParams(extra)
    if (anchor !== null) p.set('anchor', anchor)
    return `${base}/messages?${p}`
  }
  const load = async () => {
    const r = await api<{ messages: Message[]; has_more: boolean }>('GET', url({ limit: '50' }))
    setHasMore(r.has_more)
    setMsgs(r.messages)
  }
  // 只把新消息合并进来,不动已经翻出来的老消息
  const poll = async () => {
    const r = await api<{ messages: Message[] }>('GET', url({ limit: '50' }))
    setMsgs((cur) => {
      if (!cur) return r.messages
      const ids = new Set(cur.map((m) => m.id))
      const fresh = r.messages.filter((m) => !ids.has(m.id))
      return fresh.length ? [...cur, ...fresh].sort(byTime) : cur
    })
  }
  useEffect(() => {
    setMsgs(null)
    stick.current = true
    void attempt(load)
  }, [anchor, chatId])
  useEffect(() => {
    api<Topic[]>('GET', `${base}/topics`).then(setTopics).catch(() => {})
    void loadTakeover()
    void loadDrafts()
  }, [base])
  usePoll(() => {
    void poll().catch(() => {})
    void loadDrafts()
    void loadTakeover()
  }, 3000)

  const effectiveTakeover = takeover ?? (chat?.takeover ? { chat_id: chatId, ...chat.takeover } : null)
  const pausedUntil = effectiveTakeover?.paused_until ?? 0
  const isPaused = Boolean(effectiveTakeover?.paused && (pausedUntil === 0 || pausedUntil > nowSec))
  const remainSec = pausedUntil > 0 ? Math.max(0, pausedUntil - nowSec) : effectiveTakeover?.remaining_sec ?? 0

  useEffect(() => {
    if (!isPaused) return
    setNowSec(Math.floor(Date.now() / 1000))
    const t = setInterval(() => setNowSec(Math.floor(Date.now() / 1000)), 1000)
    return () => clearInterval(t)
  }, [isPaused, pausedUntil])

  useEffect(() => {
    if (!projOpen) return
    const onDown = (e: MouseEvent) => {
      if (projWrap.current && !projWrap.current.contains(e.target as Node)) setProjOpen(false)
    }
    const onKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key === 'Escape') setProjOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [projOpen])

  // 贴底时跟随新消息;往前翻页时保持当前阅读位置
  useLayoutEffect(() => {
    const el = box.current
    if (!el) return
    if (keepFrom.current !== null) {
      el.scrollTop = el.scrollHeight - keepFrom.current
      keepFrom.current = null
    } else if (stick.current) {
      el.scrollTop = el.scrollHeight
    }
  }, [msgs])

  const older = () =>
    attempt(async () => {
      const first = msgs?.[0]
      if (!first) return
      const r = await api<{ messages: Message[]; has_more: boolean }>('GET', url({ limit: '50', before: `${first.time}_${first.id}` }))
      keepFrom.current = box.current ? box.current.scrollHeight : null
      setHasMore(r.has_more)
      setMsgs((cur) => [...r.messages, ...(cur ?? [])])
    })

  const send = () =>
    attempt(async () => {
      const text = draft.trim()
      if (!text || sending) return
      setSending(true)
      try {
        await api('POST', `${base}/messages`, { text, root_id: anchor || undefined })
        setDraft('')
        stick.current = true
        await poll()
        await loadTakeover()
        onChanged()
      } finally {
        setSending(false)
      }
    })
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault()
      void send()
    }
  }

  const pull = () =>
    attempt(async () => {
      setPulling(true)
      try {
        const r = await api<{ pulled: number; at_start: boolean }>('POST', `${base}/history`, { count: 50 })
        toast(r.pulled ? `拉取了 ${r.pulled} 条历史消息` : r.at_start ? '已经是最早的消息了' : '没有新的历史消息')
        await load()
        onChanged()
      } finally {
        setPulling(false)
      }
    })
  const reset = () =>
    attempt(async () => {
      const r = await api<{ cleared: number }>('POST', `${base}/reset`, { anchor: anchor ?? '' })
      toast(r.cleared ? `已开启新会话，清空了 ${r.cleared} 条排队消息` : '已开启新会话')
    })
  const toggleAgent = (enabled: boolean) =>
    attempt(async () => {
      await api('PUT', `${base}/agent`, { enabled })
      onChanged()
    })

  const toggleTakeover = () =>
    attempt(async () => {
      setTakeoverBusy(true)
      try {
        const nextMinutes = isPaused ? 0 : 10
        const res = await api<TakeoverInfo>('PUT', `${base}/takeover`, {
          pause_minutes: nextMinutes,
          reason: nextMinutes > 0 ? '控制台手动暂停' : '',
        })
        setTakeover(res)
        setNowSec(Math.floor(Date.now() / 1000))
        onChanged()
        toast(nextMinutes > 0 ? '已暂停本会话 AI 回复 10 分钟' : '已恢复本会话 AI 自动回复')
      } finally {
        setTakeoverBusy(false)
      }
    })

  const openProjects = () => {
    const next = !projOpen
    setProjOpen(next)
    if (next) {
      setProjLoading(true)
      api<MemoryProject[]>('GET', `${acctBase}/memory/projects`)
        .then((list) => {
          setProjects(list)
          setBoundIds(list.filter((p) => p.chats.includes(chatId)).map((p) => p.id))
        })
        .catch(() => setProjects([]))
        .finally(() => setProjLoading(false))
    }
  }

  const toggleProject = (projectId: string) =>
    attempt(async () => {
      setProjSaving(true)
      try {
        const nextIds = boundIds.includes(projectId) ? boundIds.filter((id) => id !== projectId) : [...boundIds, projectId]
        await api('PUT', `${base}/projects`, { project_ids: nextIds })
        setBoundIds(nextIds)
        setProjects((cur) =>
          cur
            ? cur.map((p) =>
                p.id === projectId
                  ? { ...p, chats: nextIds.includes(projectId) ? [...new Set([...p.chats, chatId])] : p.chats.filter((c) => c !== chatId) }
                  : p,
              )
            : cur,
        )
        onChanged()
        toast('已更新关联项目')
      } finally {
        setProjSaving(false)
      }
    })

  const sendReplyDraft = (d: ReplyDraft) =>
    attempt(async () => {
      const content = (draftEdits[d.id] ?? d.content).trim()
      if (!content) {
        toast('草稿内容不能为空', true)
        return
      }
      setDraftBusy((cur) => ({ ...cur, [d.id]: true }))
      try {
        await api('POST', `${acctBase}/drafts/${d.id}/send`, { content })
        setDraftEdits((cur) => {
          const next = { ...cur }
          delete next[d.id]
          return next
        })
        toast('草稿已发送')
        stick.current = true
        await Promise.all([loadDrafts(), poll()])
        onChanged()
      } finally {
        setDraftBusy((cur) => {
          const next = { ...cur }
          delete next[d.id]
          return next
        })
      }
    })

  const discardReplyDraft = (id: number) =>
    attempt(async () => {
      setDraftBusy((cur) => ({ ...cur, [id]: true }))
      try {
        await api('DELETE', `${acctBase}/drafts/${id}`)
        setDraftEdits((cur) => {
          const next = { ...cur }
          delete next[id]
          return next
        })
        toast('已丢弃草稿')
        await loadDrafts()
        onChanged()
      } finally {
        setDraftBusy((cur) => {
          const next = { ...cur }
          delete next[id]
          return next
        })
      }
    })

  const openPrompt = () =>
    attempt(async () => {
      setPromptOpen(true)
      setPromptLoading(true)
      try {
        const r = await api<{ prompt: string }>('GET', `${base}/prompt`)
        setPromptDraft(r.prompt || '')
      } finally {
        setPromptLoading(false)
      }
    })
  const savePrompt = (text: string) =>
    attempt(async () => {
      setPromptSaving(true)
      try {
        await api('PUT', `${base}/prompt`, { prompt: text })
        setPromptDraft(text.trim())
        setPromptOpen(false)
        onChanged()
        toast(text.trim() ? '会话规则已保存，下一条消息立即生效' : '已清空会话规则')
      } finally {
        setPromptSaving(false)
      }
    })

  const chips: { v: string | null; label: string }[] = topics.length
    ? [{ v: null, label: '全部' }, { v: '', label: '主会话' }, ...topics.map((t) => ({ v: t.anchor, label: `${t.title || t.anchor.slice(0, 6)} · ${t.count}` }))]
    : []
  const topicName = anchor ? topics.find((t) => t.anchor === anchor)?.title : ''

  return (
    <section className="flex min-h-0 min-w-0 flex-col">
      <div className="flex min-h-14 shrink-0 flex-wrap items-center gap-x-2.5 gap-y-1.5 border-b border-line-1 px-4 py-2">
        <Avatar src={chat?.avatar} name={name} size="md" />
        <h2 className="min-w-0 truncate text-body font-medium">{name}</h2>
        <Tag>{CHAT_TYPE[chat?.chat_type ?? 0] ?? '会话'}</Tag>
        <div className="ml-auto flex flex-wrap items-center gap-1">
          <label className="mr-2 flex cursor-pointer items-center gap-2 text-small text-fg-2">
            Agent
            <Switch checked={chat?.agent_enabled ?? true} onChange={toggleAgent} label="这个会话启用 agent" />
          </label>
          <Tip
            label={
              isPaused
                ? `${effectiveTakeover?.reason ? `${effectiveTakeover.reason} · ` : ''}点击立即恢复 AI 自动回复`
                : '临时暂停本会话的 AI 自动回复 10 分钟'
            }
          >
            <Button
              size="sm"
              variant="ghost"
              disabled={takeoverBusy}
              onClick={() => void toggleTakeover()}
              className={cn(isPaused && 'bg-warning-soft text-warning hover:bg-warning-soft/80')}
            >
              {takeoverBusy ? <Loader2 className="spin" /> : isPaused ? <Play /> : <Pause />}
              {isPaused ? `恢复 AI${remainSec > 0 ? ` (${fmtRemain(remainSec)})` : ''}` : '暂停 10m'}
            </Button>
          </Tip>
          <div ref={projWrap} className="relative">
            <Tip label={boundIds.length ? `已绑定 ${boundIds.length} 个项目记忆` : '绑定或解绑项目记忆'}>
              <Button
                size="sm"
                variant="ghost"
                aria-label="项目"
                aria-expanded={projOpen}
                onClick={openProjects}
                className={cn(boundIds.length > 0 && 'bg-accent-soft text-accent hover:bg-accent-soft/80')}
              >
                <Folder className="size-3.5" />
                项目{boundIds.length > 0 ? ` (${boundIds.length})` : ''}
              </Button>
            </Tip>
            {projOpen && (
              <div className="menu-panel pop-in absolute top-full right-0 z-30 mt-1.5 w-72 rounded-md p-2.5">
                <div className="flex items-center justify-between px-1 pb-1.5">
                  <span className="text-small font-medium text-fg-1">关联项目记忆</span>
                  <button
                    type="button"
                    aria-label="关闭项目弹窗"
                    onClick={() => setProjOpen(false)}
                    className="press grid size-6 place-items-center rounded-full text-fg-3 hover:bg-fill-2 hover:text-fg-1"
                  >
                    <X className="size-3.5" />
                  </button>
                </div>
                <p className="px-1 pb-2 text-micro text-fg-3">绑定后，本会话处理消息时会自动注入所选项目的共享记忆。</p>
                {projLoading ? (
                  <div className="grid h-20 place-items-center text-fg-3">
                    <Loader2 className="spin size-4" />
                  </div>
                ) : !projects?.length ? (
                  <div className="rounded-sm bg-fill-1 px-3 py-4 text-center text-caption text-fg-3">
                    还没有项目记忆，
                    <Link to={`/a/${enc(a.id)}/memory`} onClick={() => setProjOpen(false)} className="text-accent no-underline hover:underline">
                      去创建项目
                    </Link>
                  </div>
                ) : (
                  <ul className="max-h-56 overflow-y-auto">
                    {projects.map((p) => {
                      const checked = boundIds.includes(p.id)
                      return (
                        <li key={p.id}>
                          <button
                            type="button"
                            disabled={projSaving}
                            onClick={() => void toggleProject(p.id)}
                            className="press flex w-full items-start gap-2 rounded-sm px-2 py-1.5 text-left hover:bg-fill-2 disabled:opacity-50"
                          >
                            <span
                              className={cn(
                                'mt-0.5 grid size-4 shrink-0 place-items-center rounded-xs ring-1 ring-inset',
                                checked ? 'bg-accent text-accent-fg ring-accent' : 'bg-transparent ring-line-3',
                              )}
                            >
                              {checked && <Check className="size-3" />}
                            </span>
                            <span className="min-w-0 flex-1">
                              <span className="flex items-baseline justify-between gap-2">
                                <span className="truncate text-small font-medium text-fg-1">{p.name}</span>
                                <span className="tabular shrink-0 text-micro text-fg-3">{p.count} 条</span>
                              </span>
                              {p.description && <span className="block truncate text-micro text-fg-3">{p.description}</span>}
                            </span>
                          </button>
                        </li>
                      )
                    })}
                  </ul>
                )}
                <div className="mt-2 border-t border-line-1 pt-2 text-right">
                  <Link
                    to={`/a/${enc(a.id)}/memory`}
                    onClick={() => setProjOpen(false)}
                    className="px-1 text-caption text-fg-3 no-underline hover:text-fg-1"
                  >
                    管理全部项目 →
                  </Link>
                </div>
              </div>
            )}
          </div>
          <Tip label={chat?.has_prompt ? '编辑本会话专属规则/提示词（已配置）' : '给本会话添加专属规则/提示词'}>
            <Button
              size="sm"
              variant="ghost"
              aria-label="会话规则"
              onClick={openPrompt}
              className={cn(chat?.has_prompt && 'bg-accent-soft text-accent hover:bg-accent-soft/80')}
            >
              <ScrollText className="size-3.5" />
              规则
            </Button>
          </Tip>
          <Tip label="开启新的 Agent 上下文（等同于发送 /clear）">
            <Button size="icon" variant="ghost" aria-label="开启新会话" onClick={reset}>
              <Eraser />
            </Button>
          </Tip>
          <Tip label="从飞书拉取更早的 50 条历史">
            <Button size="icon" variant="ghost" aria-label="拉取历史" disabled={pulling} onClick={pull}>
              {pulling ? <Loader2 className="spin" /> : <ArrowDownToLine />}
            </Button>
          </Tip>
        </div>
      </div>
      {chips.length > 0 && (
        <div className="scrollbar-none flex shrink-0 gap-1.5 overflow-x-auto border-b border-line-1 px-4 py-2">
          {chips.map((c) => (
            <button
              key={c.v ?? '__all'}
              type="button"
              onClick={() => setAnchor(c.v)}
              className={cn('press h-6 max-w-56 shrink-0 truncate rounded-full px-2.5 text-caption', c.v === anchor ? 'bg-invert text-invert-fg' : 'bg-fill-2 text-fg-2 hover:text-fg-1')}
            >
              {c.label}
            </button>
          ))}
        </div>
      )}
      <div
        ref={box}
        className="page-scroll min-h-0 flex-1 px-4 py-4"
        onScroll={(e) => {
          const el = e.currentTarget
          stick.current = el.scrollTop + el.clientHeight >= el.scrollHeight - 40
        }}
      >
        <div className="mx-auto w-full max-w-[760px]">
          {hasMore && (
            <div className="mb-3 flex justify-center">
              <Button size="sm" onClick={older}>
                加载更早的消息
              </Button>
            </div>
          )}
          {msgs && !msgs.length && <Empty title="这里还没有消息" />}
          {msgs?.map((m, i) => {
            const prev = msgs[i - 1]
            const out = m.direction === 'out'
            const grouped = sameBlock(prev, m)
            const newDay = !prev || fmtDay(prev.time) !== fmtDay(m.time)
            return (
              <div key={m.id}>
                {newDay && m.time > 0 && (
                  <div className="my-4 text-center">
                    <span className="rounded-full bg-fill-2 px-2.5 py-0.5 text-caption text-fg-3">{fmtDay(m.time)}</span>
                  </div>
                )}
                <div className={cn('flex gap-2.5', grouped ? 'mt-1' : 'mt-4', out && 'flex-row-reverse')}>
                  {out ? null : grouped ? (
                    <span className="w-7 shrink-0" />
                  ) : (
                    <Avatar src={m.sender_id ? `/api/accounts/${enc(a.id)}/avatars/user/${m.sender_id}` : ''} name={m.sender} size="sm" />
                  )}
                  <div className={cn('flex max-w-[78%] min-w-0 flex-col', out && 'items-end')}>
                    {!grouped && !out && <span className="mb-1 text-caption text-fg-3">{m.sender}</span>}
                    {!grouped && out && m.agent && <span className="mb-1 text-caption text-fg-3">Agent</span>}
                    <Tip label={fmtTime(m.time)}>
                      <div className={cn('rounded-md px-3 py-2 text-body break-words whitespace-pre-wrap', out ? 'bg-accent-soft' : 'bg-fill-2', isMedia(m) && 'text-fg-3 italic')}>
                        {m.content || typeLabel(m.type)}
                      </div>
                    </Tip>
                  </div>
                </div>
              </div>
            )
          })}
        </div>
      </div>

      {/* 本会话待确认回复草稿内联审阅条 */}
      {pendingDrafts.length > 0 && (
        <div className="shrink-0 border-t border-line-1 bg-surface-1/80 px-3 py-2.5">
          <div className="mx-auto flex max-h-60 w-full max-w-[760px] flex-col gap-2 overflow-y-auto">
            <div className="flex items-center gap-1.5 text-caption font-medium text-accent">
              <FileText className="size-3.5" />
              <span>待确认回复草稿（{pendingDrafts.length}）</span>
              <span className="font-normal text-fg-3">· 可直接编辑后发送</span>
            </div>
            {pendingDrafts.map((d) => {
              const value = draftEdits[d.id] ?? d.content
              const busy = Boolean(draftBusy[d.id])
              return (
                <div key={d.id} className="flex flex-col gap-2 rounded-md bg-surface-3 p-2.5 shadow-raised ring-1 ring-accent/25">
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-micro text-fg-3">
                    {d.trigger_sender && <span className="font-medium text-fg-2">回复 {d.trigger_sender}</span>}
                    {d.trigger_preview && <span className="min-w-0 flex-1 truncate">「{d.trigger_preview}」</span>}
                    <span className="tabular ml-auto text-fg-4">{fmtTime(d.created_at)}</span>
                  </div>
                  <textarea
                    value={value}
                    onChange={(e) => setDraftEdits((cur) => ({ ...cur, [d.id]: e.target.value }))}
                    rows={2}
                    className="max-h-28 min-h-12 w-full resize-y rounded-sm bg-fill-2 px-2.5 py-1.5 text-small text-fg-1 outline-none ring-1 ring-transparent ring-inset focus:bg-transparent focus:ring-accent-ring"
                  />
                  <div className="flex items-center justify-end gap-1.5">
                    <Button size="sm" variant="ghost" disabled={busy} onClick={() => void discardReplyDraft(d.id)}>
                      <Trash2 />
                      丢弃
                    </Button>
                    <Button size="sm" variant="primary" disabled={busy || !value.trim() || !a.has_credentials} onClick={() => void sendReplyDraft(d)}>
                      {busy ? <Loader2 className="spin" /> : <Send />}
                      确认发送
                    </Button>
                  </div>
                </div>
              )
            })}
          </div>
        </div>
      )}

      <div className="shrink-0 border-t border-line-1 p-3">
        <div className="mx-auto flex w-full max-w-[760px] items-end gap-2 rounded-md bg-fill-2 p-1.5 ring-1 ring-transparent ring-inset focus-within:bg-transparent focus-within:ring-accent-ring">
          <textarea
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={onKey}
            rows={1}
            disabled={!a.has_credentials}
            placeholder={!a.has_credentials ? '登录后才能发消息' : topicName ? `回复话题「${topicName}」，Enter 发送` : `发送给 ${name}，Enter 发送`}
            className="max-h-32 min-h-8 flex-1 resize-none bg-transparent px-2 py-1 text-body outline-none [field-sizing:content] placeholder:text-fg-4"
          />
          <Button size="icon" variant="primary" aria-label="发送" disabled={!draft.trim() || sending || !a.has_credentials} onClick={send}>
            {sending ? <Loader2 className="spin" /> : <Send />}
          </Button>
        </div>
      </div>
      <Dialog open={promptOpen} onClose={() => setPromptOpen(false)} title={`「${name}」专属规则`} width="max-w-xl">
        <p className="text-caption text-fg-3">
          处理这个会话的每条消息（及本会话定时任务）时都会自动附上，保存后下一条消息立即生效，无需清空上下文或重启。
        </p>
        <div className="mt-3">
          {promptLoading ? (
            <div className="grid h-36 place-items-center rounded-sm bg-fill-2 text-fg-3">
              <Loader2 className="spin size-5" />
            </div>
          ) : (
            <Textarea
              value={promptDraft}
              onChange={(e) => setPromptDraft(e.target.value)}
              rows={8}
              maxLength={8000}
              placeholder={'例如：\n- 需求类统一指派给默认负责人，放入「XX 需求池」\n- Bug 类需求人默认填自己\n- 涉及特定项目时归类到对应模块\n- 信息齐全时直接记录，不要重复追问'}
              className="min-h-40 font-sans text-small"
            />
          )}
        </div>
        <div className="mt-1.5 flex items-center justify-between text-caption text-fg-3">
          <span>{promptDraft.length} / 8000</span>
          <span>留空保存即可清除</span>
        </div>
        <div className="mt-4 flex items-center justify-end gap-2">
          {promptDraft.trim() && (
            <Button variant="ghost" disabled={promptSaving || promptLoading} onClick={() => void savePrompt('')} className="mr-auto text-danger hover:bg-danger-soft">
              清空
            </Button>
          )}
          <Button variant="ghost" onClick={() => setPromptOpen(false)}>
            取消
          </Button>
          <Button variant="primary" disabled={promptSaving || promptLoading} onClick={() => void savePrompt(promptDraft)}>
            {promptSaving ? <Loader2 className="spin" /> : null}
            保存规则
          </Button>
        </div>
      </Dialog>
    </section>
  )
}
