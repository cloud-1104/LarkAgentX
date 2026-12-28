import {
  ArrowUpRight, BookOpen, Check, FolderKanban, Lock, MessageSquare,
  Pencil, Plus, RefreshCw, Search, Sparkles, Trash2, User,
} from 'lucide-react'
import { type KeyboardEvent, useCallback, useEffect, useMemo, useState } from 'react'
import {
  type Account, type Chat, type ChatMemorySummary, type DailyBriefing,
  type MemoryData, type MemoryProject, api, enc,
} from '../api'
import { Link } from '../router'
import {
  Avatar, Button, Card, Confirm, Dialog, Empty, Field, Input, Seg,
  Tag, Textarea, attempt, cn, fmtTime, isActive, toast, usePoll,
} from '../ui'

type MemoryView = 'personal' | 'chat' | 'project' | 'briefings'

const CHAT_TYPE: Record<number, string> = { 1: '私聊', 2: '群聊', 3: '话题群' }

const STAT_LABELS: Record<string, string> = {
  messages: '消息',
  message_count: '消息',
  chats: '会话',
  chat_count: '会话',
  todos: '新增待办',
  todo_count: '待办',
  important: '重要事项',
  followups: '待跟进',
  in: '收到',
  out: '发出',
}

function initialView(): MemoryView {
  const fromQuery = new URLSearchParams(location.search).get('tab')
  const fromHash = location.hash.replace(/^#/, '')
  const candidate = fromQuery || fromHash
  if (candidate === 'chat' || candidate === 'project' || candidate === 'briefings' || candidate === 'personal') {
    return candidate
  }
  return 'personal'
}

function levelBadge(level: string): { label: string; cls: string } {
  const k = (level || '').toLowerCase()
  if (k === 'high' || k === 'urgent' || k === '高') {
    return { label: '高优先', cls: 'bg-danger-soft text-danger' }
  }
  if (k === 'medium' || k === '中') {
    return { label: '中优先', cls: 'bg-warning-soft text-warning' }
  }
  return { label: '一般', cls: 'bg-fill-2 text-fg-2' }
}

function UsageBar({ used, limit, lastReview }: { used: number; limit: number; lastReview?: string }) {
  const pct = limit > 0 ? Math.min(100, Math.round((used / limit) * 100)) : 0
  return (
    <div>
      <div className="mb-1.5 flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 text-caption text-fg-3">
        <span>
          已用 <b className="tabular font-medium text-fg-1">{used}</b> / {limit} 字，写满后需删除或合并旧条目
        </span>
        {lastReview && <span>上次回顾 {lastReview}</span>}
      </div>
      <div className="h-1.5 overflow-hidden rounded-full bg-fill-2">
        <div
          className={cn('h-full rounded-full transition-all', pct >= 100 ? 'bg-danger' : pct >= 90 ? 'bg-warning' : 'bg-accent')}
          style={{ width: `${pct}%` }}
        />
      </div>
    </div>
  )
}

interface EntryEditorProps {
  entries: string[]
  loading: boolean
  placeholder: string
  emptyTitle: string
  emptyDesc: string
  draft: string
  setDraft: (v: string) => void
  editing: number
  editText: string
  setEditing: (n: number) => void
  setEditText: (v: string) => void
  onAdd: () => void
  onSave: (n: number) => void
  onRemove: (n: number) => void
}

function MemoryEntryCard({
  entries, loading, placeholder, emptyTitle, emptyDesc,
  draft, setDraft, editing, editText, setEditing, setEditText,
  onAdd, onSave, onRemove,
}: EntryEditorProps) {
  const onAddKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
      e.preventDefault()
      onAdd()
    }
  }
  const onEditKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Escape') {
      setEditing(0)
    }
  }

  return (
    <Card>
      {loading ? (
        <div className="px-5 py-10 text-center text-small text-fg-3">加载记忆中…</div>
      ) : !entries.length ? (
        <Empty title={emptyTitle}>{emptyDesc}</Empty>
      ) : (
        <ol className="divide-y divide-line-1">
          {entries.map((text, i) => {
            const n = i + 1
            return (
              <li key={`${n}-${text}`} className="flex items-start gap-3 px-5 py-3">
                <span className="tabular w-6 shrink-0 pt-0.5 text-right text-caption text-fg-3">{n}</span>
                {editing === n ? (
                  <div className="flex min-w-0 flex-1 flex-col gap-2">
                    <Textarea
                      value={editText}
                      onChange={(e) => setEditText(e.target.value)}
                      onKeyDown={onEditKey}
                      maxLength={2000}
                      autoFocus
                    />
                    <div className="flex justify-end gap-2">
                      <Button size="sm" variant="ghost" onClick={() => setEditing(0)}>取消</Button>
                      <Button size="sm" variant="primary" disabled={!editText.trim()} onClick={() => onSave(n)}>
                        <Check />保存
                      </Button>
                    </div>
                  </div>
                ) : (
                  <>
                    <p className="min-w-0 flex-1 text-body break-words whitespace-pre-wrap">{text}</p>
                    <Button
                      size="icon-sm"
                      variant="ghost"
                      aria-label={`修改第 ${n} 条`}
                      onClick={() => { setEditing(n); setEditText(text) }}
                    >
                      <Pencil />
                    </Button>
                    <Button
                      size="icon-sm"
                      variant="ghost"
                      aria-label={`删除第 ${n} 条`}
                      onClick={() => onRemove(n)}
                    >
                      <Trash2 />
                    </Button>
                  </>
                )}
              </li>
            )
          })}
        </ol>
      )}
      <div className="flex items-center gap-2 border-t border-line-1 p-3">
        <Input
          value={draft}
          maxLength={2000}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={onAddKey}
          placeholder={placeholder}
        />
        <Button onClick={onAdd} disabled={!draft.trim()}>
          <Plus />添加
        </Button>
      </div>
    </Card>
  )
}

function ChatCheckList({
  chats, selectedIds, onToggle, maxHeight = 'max-h-56',
}: {
  chats: Chat[]
  selectedIds: string[]
  onToggle: (chatId: string) => void
  maxHeight?: string
}) {
  const [q, setQ] = useState('')
  const selectedSet = useMemo(() => new Set(selectedIds), [selectedIds])
  const knownIds = useMemo(() => new Set(chats.map((c) => c.chat_id)), [chats])
  const orphanIds = useMemo(() => selectedIds.filter((id) => !knownIds.has(id)), [selectedIds, knownIds])

  const filtered = useMemo(() => {
    const kw = q.trim().toLowerCase()
    const base = kw ? chats.filter((c) => (c.name || c.chat_id).toLowerCase().includes(kw) || c.chat_id.toLowerCase().includes(kw)) : chats
    return [...base].sort((x, y) => Number(selectedSet.has(y.chat_id)) - Number(selectedSet.has(x.chat_id)))
  }, [chats, q, selectedSet])

  return (
    <div className="flex flex-col gap-2">
      <div className="relative">
        <Search className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-fg-4" />
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="搜索会话以绑定或解绑"
          autoComplete="off"
          className="h-8 w-full rounded-full bg-fill-2 pr-3 pl-8 text-small text-fg-1 outline-none ring-1 ring-transparent ring-inset placeholder:text-fg-4 focus:ring-accent-ring"
        />
      </div>
      <div className={cn('overflow-y-auto rounded-md bg-fill-1 p-1.5 ring-1 ring-line-1 ring-inset', maxHeight)}>
        {orphanIds.map((cid) => (
          <button
            key={cid}
            type="button"
            onClick={() => onToggle(cid)}
            className="flex w-full items-center gap-2.5 rounded-sm px-2.5 py-2 text-left hover:bg-fill-2"
          >
            <span className="grid size-4 shrink-0 place-items-center rounded-xs bg-accent text-accent-fg">
              <Check className="size-3" />
            </span>
            <span className="min-w-0 flex-1 truncate font-mono text-small text-fg-1">{cid}</span>
            <Tag>已绑定</Tag>
          </button>
        ))}
        {filtered.map((c) => {
          const checked = selectedSet.has(c.chat_id)
          const name = c.name || c.chat_id
          return (
            <button
              key={c.chat_id}
              type="button"
              onClick={() => onToggle(c.chat_id)}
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
          <div className="px-3 py-6 text-center text-caption text-fg-3">
            {chats.length ? '没有匹配的会话' : '暂无同步的会话记录'}
          </div>
        )}
      </div>
    </div>
  )
}

/** 分层长期记忆 + 每日工作简报 */
export function MemoryPage({ account: a }: { account: Account }) {
  const [view, setView] = useState<MemoryView>(initialView)
  const [personalData, setPersonalData] = useState<MemoryData | null>(null)
  const [scopeData, setScopeData] = useState<MemoryData | null>(null)
  const [scopeLoading, setScopeLoading] = useState(false)
  const [chats, setChats] = useState<Chat[]>([])
  const [projects, setProjects] = useState<MemoryProject[]>([])
  const [chatMemories, setChatMemories] = useState<ChatMemorySummary[]>([])
  const [briefings, setBriefings] = useState<DailyBriefing[] | null>(null)

  const [selectedChatId, setSelectedChatId] = useState('')
  const [chatQuery, setChatQuery] = useState('')
  const [selectedProjectId, setSelectedProjectId] = useState('')

  const [draft, setDraft] = useState('')
  const [editing, setEditing] = useState(0)
  const [editText, setEditText] = useState('')
  const [reviewing, setReviewing] = useState(false)

  // 新建项目 Dialog
  const [createOpen, setCreateOpen] = useState(false)
  const [newName, setNewName] = useState('')
  const [newDesc, setNewDesc] = useState('')
  const [newChats, setNewChats] = useState<string[]>([])
  const [creating, setCreating] = useState(false)

  // 编辑当前项目 & 绑定会话
  const [projEditOpen, setProjEditOpen] = useState(false)
  const [projName, setProjName] = useState('')
  const [projDesc, setProjDesc] = useState('')
  const [projChats, setProjChats] = useState<string[]>([])
  const [projSaving, setProjSaving] = useState(false)
  const [deletingProject, setDeletingProject] = useState<MemoryProject | null>(null)

  const base = `/accounts/${enc(a.id)}/memory`

  const syncMetaFromMemory = useCallback((d: MemoryData) => {
    if (Array.isArray(d.projects)) setProjects(d.projects)
    if (Array.isArray(d.chat_memories)) setChatMemories(d.chat_memories)
  }, [])

  const loadPersonal = useCallback(async () => {
    try {
      const d = await api<MemoryData>('GET', `${base}?scope=personal`)
      setPersonalData(d)
      syncMetaFromMemory(d)
    } catch {
      /* 忽略后台静默轮询错误 */
    }
  }, [base, syncMetaFromMemory])

  const loadChats = useCallback(async () => {
    try {
      const list = await api<Chat[]>('GET', `/accounts/${enc(a.id)}/chats`)
      setChats(Array.isArray(list) ? list : [])
    } catch {
      /* 忽略 */
    }
  }, [a.id])

  const loadProjects = useCallback(async () => {
    try {
      const list = await api<MemoryProject[]>('GET', `${base}/projects`)
      if (Array.isArray(list)) setProjects(list)
    } catch {
      /* 忽略 */
    }
  }, [base])

  const loadBriefings = useCallback(async () => {
    try {
      const list = await api<DailyBriefing[]>('GET', `/accounts/${enc(a.id)}/briefings?limit=14`)
      setBriefings(Array.isArray(list) ? list : [])
    } catch {
      /* 忽略 */
    }
  }, [a.id])

  const loadScoped = useCallback(async (scope: 'chat' | 'project', target: string, silent = false) => {
    if (!target) {
      setScopeData(null)
      return
    }
    if (!silent) setScopeLoading(true)
    try {
      const d = await api<MemoryData>('GET', `${base}?scope=${scope}&target=${enc(target)}`)
      setScopeData({ ...d, scope, target })
      syncMetaFromMemory(d)
    } catch {
      /* 忽略 */
    } finally {
      if (!silent) setScopeLoading(false)
    }
  }, [base, syncMetaFromMemory])

  // 初始加载
  useEffect(() => {
    setPersonalData(null)
    setScopeData(null)
    setSelectedChatId('')
    setSelectedProjectId('')
    setEditing(0)
    setDraft('')
    void loadPersonal()
    void loadChats()
    void loadProjects()
    void loadBriefings()
  }, [a.id, loadPersonal, loadChats, loadProjects, loadBriefings])

  // 切 tab / 切目标时清空编辑态
  useEffect(() => {
    setEditing(0)
    setEditText('')
    setDraft('')
    setProjEditOpen(false)
  }, [view, selectedChatId, selectedProjectId])

  // 群聊合并列表（聊天列表 + 已有记忆的会话）
  const chatMap = useMemo(() => new Map(chats.map((c) => [c.chat_id, c])), [chats])
  const chatMemMap = useMemo(() => new Map(chatMemories.map((m) => [m.chat_id, m])), [chatMemories])

  const combinedChats = useMemo(() => {
    const seen = new Set<string>()
    const items: { chat_id: string; name: string; avatar: string; chat_type: number; count: number; used: number; limit: number }[] = []
    for (const cm of chatMemories) {
      seen.add(cm.chat_id)
      const c = chatMap.get(cm.chat_id)
      items.push({
        chat_id: cm.chat_id,
        name: c?.name || cm.chat_name || cm.chat_id,
        avatar: c?.avatar || '',
        chat_type: c?.chat_type ?? 0,
        count: cm.count,
        used: cm.used,
        limit: cm.limit,
      })
    }
    for (const c of chats) {
      if (seen.has(c.chat_id)) continue
      seen.add(c.chat_id)
      items.push({
        chat_id: c.chat_id,
        name: c.name || c.chat_id,
        avatar: c.avatar || '',
        chat_type: c.chat_type,
        count: 0,
        used: 0,
        limit: 1500,
      })
    }
    return items
  }, [chats, chatMemories, chatMap])

  const filteredChats = useMemo(() => {
    const kw = chatQuery.trim().toLowerCase()
    if (!kw) return combinedChats
    return combinedChats.filter((c) => c.name.toLowerCase().includes(kw) || c.chat_id.toLowerCase().includes(kw))
  }, [combinedChats, chatQuery])

  // 默认选中第一个会话 / 第一个项目
  useEffect(() => {
    if (view === 'chat' && !selectedChatId && combinedChats.length) {
      setSelectedChatId(combinedChats[0]!.chat_id)
    }
  }, [view, selectedChatId, combinedChats])

  useEffect(() => {
    if (view === 'project') {
      if (selectedProjectId && !projects.some((p) => p.id === selectedProjectId)) {
        setSelectedProjectId(projects[0]?.id || '')
      } else if (!selectedProjectId && projects.length) {
        setSelectedProjectId(projects[0]!.id)
      }
    }
  }, [view, selectedProjectId, projects])

  // 当选择会话/项目时加载该作用域记忆
  useEffect(() => {
    if (view === 'chat' && selectedChatId) {
      void loadScoped('chat', selectedChatId)
    } else if (view === 'project' && selectedProjectId) {
      void loadScoped('project', selectedProjectId)
    } else if (view === 'briefings') {
      void loadBriefings()
    } else if (view === 'personal') {
      void loadPersonal()
    }
  }, [view, selectedChatId, selectedProjectId, loadScoped, loadBriefings, loadPersonal])

  // 后台定时同步
  usePoll(() => {
    if (editing || projEditOpen || createOpen) return
    if (view === 'personal') void loadPersonal()
    else if (view === 'chat' && selectedChatId) void loadScoped('chat', selectedChatId, true)
    else if (view === 'project') {
      void loadProjects()
      if (selectedProjectId) void loadScoped('project', selectedProjectId, true)
    } else if (view === 'briefings') void loadBriefings()
  }, 6000)

  const currentScope: 'personal' | 'chat' | 'project' = view === 'chat' ? 'chat' : view === 'project' ? 'project' : 'personal'
  const currentTarget = currentScope === 'chat' ? selectedChatId : currentScope === 'project' ? selectedProjectId : ''

  const activeData = useMemo(() => {
    if (view === 'personal') return personalData
    if (scopeData && scopeData.scope === currentScope && (scopeData.target || '') === currentTarget) {
      return scopeData
    }
    return null
  }, [view, personalData, scopeData, currentScope, currentTarget])

  const applyMemoryResult = (d: MemoryData, scope: 'personal' | 'chat' | 'project', target: string) => {
    syncMetaFromMemory(d)
    if (scope === 'personal') setPersonalData(d)
    else setScopeData({ ...d, scope, target })
  }

  const addEntry = () => attempt(async () => {
    const text = draft.trim()
    if (!text) return
    if (currentScope !== 'personal' && !currentTarget) return
    const d = await api<MemoryData>('POST', base, { text, scope: currentScope, target: currentTarget })
    applyMemoryResult(d, currentScope, currentTarget)
    setDraft('')
  })

  const saveEntry = (n: number) => attempt(async () => {
    const text = editText.trim()
    if (!text) return
    const d = await api<MemoryData>('PUT', `${base}/${n}`, { text, scope: currentScope, target: currentTarget })
    applyMemoryResult(d, currentScope, currentTarget)
    setEditing(0)
  })

  const removeEntry = (n: number) => attempt(async () => {
    const qs = new URLSearchParams({ scope: currentScope })
    if (currentTarget) qs.set('target', currentTarget)
    const d = await api<MemoryData>('DELETE', `${base}/${n}?${qs}`)
    applyMemoryResult(d, currentScope, currentTarget)
    if (editing === n) setEditing(0)
  })

  const review = () => attempt(async () => {
    setReviewing(true)
    try {
      await api('POST', `${base}/review`)
      toast('已开始每日回顾，整理完后记忆与简报会自动更新')
    } finally {
      setReviewing(false)
    }
  })

  const createProject = () => attempt(async () => {
    const name = newName.trim()
    if (!name || creating) return
    setCreating(true)
    try {
      const created = await api<MemoryProject>('POST', `${base}/projects`, {
        name,
        description: newDesc.trim(),
        chats: newChats,
      })
      setCreateOpen(false)
      setNewName('')
      setNewDesc('')
      setNewChats([])
      await loadProjects()
      if (created?.id) setSelectedProjectId(created.id)
      toast(`已创建项目「${name}」`)
    } finally {
      setCreating(false)
    }
  })

  const currentProject = projects.find((p) => p.id === selectedProjectId) || null

  const openProjectEditor = (p: MemoryProject) => {
    setProjName(p.name)
    setProjDesc(p.description || '')
    setProjChats([...(p.chats || [])])
    setProjEditOpen(true)
  }

  const saveProjectEdit = () => attempt(async () => {
    if (!currentProject || !projName.trim() || projSaving) return
    setProjSaving(true)
    try {
      await api<MemoryProject>('PUT', `${base}/projects/${enc(currentProject.id)}`, {
        name: projName.trim(),
        description: projDesc.trim(),
        chats: projChats,
      })
      setProjEditOpen(false)
      await loadProjects()
      await loadScoped('project', currentProject.id, true)
      toast('项目配置与关联会话已保存')
    } finally {
      setProjSaving(false)
    }
  })

  const confirmDeleteProject = () => attempt(async () => {
    if (!deletingProject) return
    const target = deletingProject
    await api('DELETE', `${base}/projects/${enc(target.id)}`)
    setDeletingProject(null)
    if (selectedProjectId === target.id) setSelectedProjectId('')
    await loadProjects()
    toast(`已删除项目「${target.name}」`)
  })

  const selectedChatMeta = combinedChats.find((c) => c.chat_id === selectedChatId)
  const chatWithMemCount = chatMemories.length

  return (
    <div className="page-scroll h-full">
      <div className="fade-in mx-auto flex w-full max-w-[1040px] flex-col gap-4 px-6 py-8">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-3">
          <div className="min-w-0 flex-1">
            <h1 className="text-title font-medium">长期记忆</h1>
            <p className="text-small text-fg-3">分层隔离管理：个人通用、群聊隔离、项目共享，以及每日回顾简报。</p>
          </div>
          <Button onClick={review} disabled={reviewing || !isActive(a.state) || !a.memory}>
            <RefreshCw className={cn(reviewing && 'spin')} />立即回顾
          </Button>
        </div>

        {!a.memory && (
          <div className="rounded-md bg-warning-soft px-4 py-3 text-small text-warning">
            长期记忆没有开启，Agent 不会读取这些内容。<Link to={`/a/${enc(a.id)}/settings`} className="font-medium text-warning">到设置里开启</Link>
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-3">
          <Seg<MemoryView>
            value={view}
            onChange={setView}
            options={[
              { value: 'personal', label: `个人记忆${personalData ? ` (${personalData.entries.length})` : ''}` },
              { value: 'chat', label: `群聊记忆${chatWithMemCount ? ` (${chatWithMemCount})` : ''}` },
              { value: 'project', label: `项目记忆${projects.length ? ` (${projects.length})` : ''}` },
              { value: 'briefings', label: `每日简报${briefings?.length ? ` (${briefings.length})` : ''}` },
            ]}
          />
          {view === 'project' && (
            <Button variant="primary" size="sm" onClick={() => setCreateOpen(true)}>
              <Plus />新建项目
            </Button>
          )}
        </div>

        {/* 1. 个人记忆 */}
        {view === 'personal' && (
          <div className="flex flex-col gap-4">
            <div className="flex items-start gap-2.5 rounded-md bg-fill-1 px-4 py-3 text-small text-fg-2 ring-1 ring-line-1 ring-inset">
              <User className="mt-0.5 size-4 shrink-0 text-accent" />
              <span>个人记忆跨所有会话共用，适合存放本人偏好、职责角色与通用习惯；特定群聊的内部信息请放入「群聊记忆」或「项目记忆」，避免串群。</span>
            </div>
            {personalData && (
              <UsageBar used={personalData.used} limit={personalData.limit} lastReview={personalData.last_review} />
            )}
            <MemoryEntryCard
              entries={personalData?.entries ?? []}
              loading={!personalData}
              placeholder="添加一条个人记忆，例如：汇报时优先给出结论和下一步行动"
              emptyTitle="还没有个人记忆"
              emptyDesc="Agent 遇到值得长期记住的通用偏好会自己记下，你也可以在下面手动添加。"
              draft={draft}
              setDraft={setDraft}
              editing={editing}
              editText={editText}
              setEditing={setEditing}
              setEditText={setEditText}
              onAdd={addEntry}
              onSave={saveEntry}
              onRemove={removeEntry}
            />
          </div>
        )}

        {/* 2. 群聊记忆 */}
        {view === 'chat' && (
          <div className="flex flex-col gap-4">
            <div className="flex items-start gap-2.5 rounded-md bg-accent-soft/70 px-4 py-3 text-small text-fg-1">
              <Lock className="mt-0.5 size-4 shrink-0 text-accent" />
              <span>
                <b className="font-medium">严格会话隔离：</b>每个会话的群聊记忆仅在该会话处理消息时注入，绝不会泄露或串群到其他群聊与私聊中。
              </span>
            </div>

            <div className="grid grid-cols-1 gap-4 min-[821px]:grid-cols-[280px_minmax(0,1fr)]">
              <Card className="flex flex-col overflow-hidden">
                <div className="border-b border-line-1 p-3">
                  <div className="relative">
                    <Search className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-fg-4" />
                    <input
                      value={chatQuery}
                      onChange={(e) => setChatQuery(e.target.value)}
                      placeholder="搜索会话"
                      autoComplete="off"
                      className="h-8 w-full rounded-full bg-fill-2 pr-3 pl-8 text-small text-fg-1 outline-none ring-1 ring-transparent ring-inset placeholder:text-fg-4 focus:ring-accent-ring"
                    />
                  </div>
                </div>
                <ul className="max-h-[480px] overflow-y-auto p-1.5">
                  {filteredChats.map((c) => {
                    const active = c.chat_id === selectedChatId
                    const count = chatMemMap.get(c.chat_id)?.count ?? c.count
                    return (
                      <li key={c.chat_id}>
                        <button
                          type="button"
                          onClick={() => setSelectedChatId(c.chat_id)}
                          className={cn(
                            'flex w-full items-center gap-2.5 rounded-sm px-2.5 py-2 text-left transition-colors hover:bg-fill-2',
                            active && 'bg-fill-3 hover:bg-fill-3',
                          )}
                        >
                          <Avatar src={c.avatar} name={c.name} size="sm" />
                          <span className="min-w-0 flex-1">
                            <span className="block truncate text-small font-medium text-fg-1">{c.name}</span>
                            <span className="block truncate text-micro text-fg-3">
                              {CHAT_TYPE[c.chat_type] ?? '会话'}
                            </span>
                          </span>
                          {count > 0 && (
                            <span className="tabular inline-flex h-5 shrink-0 items-center rounded-full bg-accent-soft px-2 text-micro font-medium text-accent">
                              {count} 条
                            </span>
                          )}
                        </button>
                      </li>
                    )
                  })}
                  {!filteredChats.length && (
                    <li className="px-3 py-8 text-center text-caption text-fg-3">
                      {combinedChats.length ? '没有匹配的会话' : '暂无会话记录'}
                    </li>
                  )}
                </ul>
              </Card>

              <div className="flex min-w-0 flex-col gap-4">
                {selectedChatId ? (
                  <>
                    <Card className="flex flex-wrap items-center gap-3 px-5 py-3.5">
                      <Avatar src={selectedChatMeta?.avatar} name={selectedChatMeta?.name || selectedChatId} size="md" />
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-2">
                          <h2 className="truncate text-body font-medium">{selectedChatMeta?.name || selectedChatId}</h2>
                          <Tag className="bg-accent-soft text-accent">仅本会话可见</Tag>
                        </div>
                        <p className="truncate font-mono text-micro text-fg-3">{selectedChatId}</p>
                      </div>
                      <Link
                        to={`/a/${enc(a.id)}/chats/${enc(selectedChatId)}`}
                        className="inline-flex items-center gap-1 text-caption font-medium text-accent no-underline hover:underline"
                      >
                        打开会话 <ArrowUpRight className="size-3.5" />
                      </Link>
                    </Card>

                    {activeData && <UsageBar used={activeData.used} limit={activeData.limit} />}

                    <MemoryEntryCard
                      entries={activeData?.entries ?? []}
                      loading={scopeLoading && !activeData}
                      placeholder="添加一条仅属于此会话的记忆，例如：本群发布前必须同步 QA 负责人确认"
                      emptyTitle="该会话还没有专属记忆"
                      emptyDesc="记在这里的约定和背景信息仅在本会话生效，绝不会串入其他群聊。"
                      draft={draft}
                      setDraft={setDraft}
                      editing={editing}
                      editText={editText}
                      setEditing={setEditing}
                      setEditText={setEditText}
                      onAdd={addEntry}
                      onSave={saveEntry}
                      onRemove={removeEntry}
                    />
                  </>
                ) : (
                  <Card>
                    <Empty icon={<MessageSquare />} title="选择一个会话">
                      从左侧选择一个群聊或私聊，查看或编辑其严格隔离的专属记忆。
                    </Empty>
                  </Card>
                )}
              </div>
            </div>
          </div>
        )}

        {/* 3. 项目记忆 */}
        {view === 'project' && (
          <div className="flex flex-col gap-4">
            <div className="flex items-start gap-2.5 rounded-md bg-fill-1 px-4 py-3 text-small text-fg-2 ring-1 ring-line-1 ring-inset">
              <FolderKanban className="mt-0.5 size-4 shrink-0 text-accent" />
              <span>项目记忆仅在绑定了该项目的会话中共享注入，适合沉淀跨多群协同的项目规范、里程碑与关键联系人，未绑定会话完全不可见。</span>
            </div>

            {!projects.length ? (
              <Card>
                <Empty icon={<FolderKanban />} title="还没有项目记忆">
                  <p className="mb-4">创建一个项目并绑定相关群聊，让同一项目的多个群共享背景与规范，同时与其他无关群严格隔离。</p>
                  <Button variant="primary" onClick={() => setCreateOpen(true)}>
                    <Plus />创建第一个项目
                  </Button>
                </Empty>
              </Card>
            ) : (
              <div className="grid grid-cols-1 gap-4 min-[821px]:grid-cols-[280px_minmax(0,1fr)]">
                <Card className="flex flex-col overflow-hidden">
                  <div className="flex items-center justify-between border-b border-line-1 px-4 py-3">
                    <span className="text-caption font-medium text-fg-2">项目列表（{projects.length}）</span>
                    <Button size="icon-sm" variant="ghost" aria-label="新建项目" onClick={() => setCreateOpen(true)}>
                      <Plus />
                    </Button>
                  </div>
                  <ul className="max-h-[480px] overflow-y-auto p-1.5">
                    {projects.map((p) => {
                      const active = p.id === selectedProjectId
                      return (
                        <li key={p.id}>
                          <button
                            type="button"
                            onClick={() => setSelectedProjectId(p.id)}
                            className={cn(
                              'flex w-full flex-col gap-1 rounded-sm px-3 py-2.5 text-left transition-colors hover:bg-fill-2',
                              active && 'bg-fill-3 hover:bg-fill-3',
                            )}
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="min-w-0 flex-1 truncate text-small font-medium text-fg-1">{p.name}</span>
                              <span className="tabular shrink-0 rounded-full bg-fill-2 px-2 py-0.5 text-micro text-fg-2">
                                {p.count} 条
                              </span>
                            </div>
                            {p.description && (
                              <span className="line-clamp-1 text-caption text-fg-3">{p.description}</span>
                            )}
                            <span className="text-micro text-fg-3">已绑定 {p.chats.length} 个会话</span>
                          </button>
                        </li>
                      )
                    })}
                  </ul>
                </Card>

                <div className="flex min-w-0 flex-col gap-4">
                  {currentProject ? (
                    <>
                      <Card className="p-5">
                        <div className="flex flex-wrap items-start justify-between gap-3">
                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <h2 className="text-lead font-medium">{currentProject.name}</h2>
                              <Tag className="font-mono">{currentProject.id}</Tag>
                            </div>
                            {currentProject.description && (
                              <p className="mt-1 text-small text-fg-2">{currentProject.description}</p>
                            )}
                          </div>
                          <div className="flex items-center gap-1.5">
                            <Button
                              size="sm"
                              variant={projEditOpen ? 'primary' : 'secondary'}
                              onClick={() => (projEditOpen ? setProjEditOpen(false) : openProjectEditor(currentProject))}
                            >
                              <Pencil />{projEditOpen ? '收起编辑' : '编辑与绑定会话'}
                            </Button>
                            <Button
                              size="icon-sm"
                              variant="ghost"
                              aria-label={`删除项目 ${currentProject.name}`}
                              className="text-danger hover:bg-danger-soft hover:text-danger"
                              onClick={() => setDeletingProject(currentProject)}
                            >
                              <Trash2 />
                            </Button>
                          </div>
                        </div>

                        {!projEditOpen ? (
                          <div className="mt-3.5 border-t border-line-1 pt-3.5">
                            <div className="mb-2 flex items-center justify-between text-caption text-fg-3">
                              <span>已绑定会话（{currentProject.chats.length}）</span>
                            </div>
                            {currentProject.chats.length ? (
                              <div className="flex flex-wrap gap-1.5">
                                {currentProject.chats.map((cid) => {
                                  const ch = chatMap.get(cid)
                                  const label = ch?.name || cid
                                  return (
                                    <Link
                                      key={cid}
                                      to={`/a/${enc(a.id)}/chats/${enc(cid)}`}
                                      className="inline-flex h-6 items-center gap-1.5 rounded-full bg-fill-2 px-2.5 text-caption text-fg-1 no-underline hover:bg-fill-3"
                                    >
                                      <Avatar src={ch?.avatar} name={label} size="xs" />
                                      <span className="max-w-44 truncate">{label}</span>
                                    </Link>
                                  )
                                })}
                              </div>
                            ) : (
                              <p className="text-caption text-fg-3">
                                暂未绑定任何会话。点击「编辑与绑定会话」勾选群聊后，本项目记忆才会在对应会话中生效。
                              </p>
                            )}
                          </div>
                        ) : (
                          <div className="mt-4 flex flex-col gap-3.5 border-t border-line-1 pt-4">
                            <Field label="项目名称">
                              <Input value={projName} maxLength={60} onChange={(e) => setProjName(e.target.value)} placeholder="例如：LarkAgentX V2" />
                            </Field>
                            <Field label="项目简介">
                              <Input value={projDesc} maxLength={300} onChange={(e) => setProjDesc(e.target.value)} placeholder="简述项目范围或目标（可选）" />
                            </Field>
                            <div className="flex flex-col gap-1.5">
                              <span className="text-small font-medium text-fg-1">绑定会话（已选 {projChats.length} 个）</span>
                              <ChatCheckList
                                chats={chats}
                                selectedIds={projChats}
                                onToggle={(cid) => setProjChats((cur) => (cur.includes(cid) ? cur.filter((x) => x !== cid) : [...cur, cid]))}
                              />
                            </div>
                            <div className="flex justify-end gap-2">
                              <Button size="sm" variant="ghost" onClick={() => setProjEditOpen(false)}>取消</Button>
                              <Button size="sm" variant="primary" disabled={!projName.trim() || projSaving} onClick={saveProjectEdit}>
                                <Check />保存项目配置
                              </Button>
                            </div>
                          </div>
                        )}
                      </Card>

                      {activeData && <UsageBar used={activeData.used} limit={activeData.limit} />}

                      <MemoryEntryCard
                        entries={activeData?.entries ?? []}
                        loading={scopeLoading && !activeData}
                        placeholder="添加一条项目记忆，例如：接口鉴权统一走网关 Token，发布窗口为每周四晚"
                        emptyTitle="该项目还没有记忆条目"
                        emptyDesc="添加项目背景、核心规范或里程碑，所有绑定到该项目的群聊都会自动共享。"
                        draft={draft}
                        setDraft={setDraft}
                        editing={editing}
                        editText={editText}
                        setEditing={setEditing}
                        setEditText={setEditText}
                        onAdd={addEntry}
                        onSave={saveEntry}
                        onRemove={removeEntry}
                      />
                    </>
                  ) : null}
                </div>
              </div>
            )}
          </div>
        )}

        {/* 4. 每日简报 */}
        {view === 'briefings' && (
          <div className="flex flex-col gap-4">
            {briefings === null ? (
              <Card className="px-5 py-12 text-center text-small text-fg-3">加载每日简报中…</Card>
            ) : !briefings.length ? (
              <Card>
                <Empty icon={<BookOpen />} title="还没有每日工作简报">
                  <p className="mb-4">开启长期记忆并配置每日回顾后，系统会自动汇总当天重点沟通与待跟进事项；你也可以立刻手动触发一次。</p>
                  <Button variant="primary" onClick={review} disabled={reviewing || !isActive(a.state) || !a.memory}>
                    <Sparkles />立即生成回顾简报
                  </Button>
                </Empty>
              </Card>
            ) : (
              <div className="flex flex-col gap-4">
                {briefings.map((b) => {
                  const statEntries = Object.entries(b.stats || {}).filter(([, v]) => typeof v === 'number' && v > 0)
                  return (
                    <Card key={b.id} className="overflow-hidden">
                      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line-1 px-5 py-3.5">
                        <div className="flex items-center gap-2.5">
                          <span className="tabular rounded-full bg-accent-soft px-3 py-0.5 text-small font-medium text-accent">
                            {b.date_key || '每日简报'}
                          </span>
                          {b.created_at > 0 && (
                            <span className="tabular text-caption text-fg-3">生成于 {fmtTime(b.created_at)}</span>
                          )}
                        </div>
                        {statEntries.length > 0 && (
                          <div className="flex flex-wrap items-center gap-1.5">
                            {statEntries.map(([k, v]) => (
                              <Tag key={k} className="tabular">
                                {STAT_LABELS[k] || k} {v}
                              </Tag>
                            ))}
                          </div>
                        )}
                      </div>

                      <div className="flex flex-col gap-4 p-5">
                        {b.summary && (
                          <p className="text-body text-fg-1 whitespace-pre-wrap break-words">{b.summary}</p>
                        )}

                        {b.important_items?.length > 0 && (
                          <div className="flex flex-col gap-2">
                            <h3 className="text-caption font-medium text-fg-3">重要事项（{b.important_items.length}）</h3>
                            <ul className="flex flex-col gap-2">
                              {b.important_items.map((item, idx) => {
                                const badge = levelBadge(item.level)
                                return (
                                  <li
                                    key={`${b.id}-imp-${idx}`}
                                    className="flex flex-col gap-1 rounded-md bg-fill-1 px-3.5 py-2.5 ring-1 ring-line-1 ring-inset"
                                  >
                                    <div className="flex flex-wrap items-center gap-2">
                                      <span className={cn('inline-flex h-5 items-center rounded-full px-2 text-micro font-medium', badge.cls)}>
                                        {badge.label}
                                      </span>
                                      <span className="min-w-0 flex-1 text-small font-medium text-fg-1">{item.title}</span>
                                      {item.chat_id ? (
                                        <Link
                                          to={`/a/${enc(a.id)}/chats/${enc(item.chat_id)}`}
                                          className="inline-flex items-center gap-1 rounded-full bg-fill-2 px-2 py-0.5 text-micro text-fg-2 no-underline hover:bg-fill-3 hover:text-fg-1"
                                        >
                                          <span className="max-w-36 truncate">{item.chat || item.chat_id}</span>
                                          <ArrowUpRight className="size-3 shrink-0" />
                                        </Link>
                                      ) : item.chat ? (
                                        <Tag>{item.chat}</Tag>
                                      ) : null}
                                    </div>
                                    {item.detail && (
                                      <p className="text-caption text-fg-2 whitespace-pre-wrap break-words">{item.detail}</p>
                                    )}
                                  </li>
                                )
                              })}
                            </ul>
                          </div>
                        )}

                        {b.followups?.length > 0 && (
                          <div className="flex flex-col gap-2">
                            <h3 className="text-caption font-medium text-fg-3">待跟进（{b.followups.length}）</h3>
                            <ul className="divide-y divide-line-1 rounded-md bg-fill-1 ring-1 ring-line-1 ring-inset">
                              {b.followups.map((f, idx) => (
                                <li key={`${b.id}-fu-${idx}`} className="flex flex-wrap items-center gap-2 px-3.5 py-2.5 text-small">
                                  {f.who && <Tag className="bg-warning-soft text-warning">{f.who}</Tag>}
                                  <span className="min-w-0 flex-1 text-fg-1 break-words">{f.content}</span>
                                  {f.chat_id ? (
                                    <Link
                                      to={`/a/${enc(a.id)}/chats/${enc(f.chat_id)}`}
                                      className="inline-flex items-center gap-1 text-caption text-accent no-underline hover:underline"
                                    >
                                      <span className="max-w-36 truncate">{f.chat || f.chat_id}</span>
                                      <ArrowUpRight className="size-3 shrink-0" />
                                    </Link>
                                  ) : f.chat ? (
                                    <Tag>{f.chat}</Tag>
                                  ) : null}
                                </li>
                              ))}
                            </ul>
                          </div>
                        )}
                      </div>
                    </Card>
                  )
                })}
              </div>
            )}
          </div>
        )}
      </div>

      {/* 新建项目 Dialog */}
      <Dialog open={createOpen} onClose={() => setCreateOpen(false)} title="新建项目记忆" width="max-w-lg">
        <div className="flex flex-col gap-4">
          <Field label="项目名称">
            <Input
              value={newName}
              maxLength={60}
              onChange={(e) => setNewName(e.target.value)}
              placeholder="例如：支付中心重构 / 客户交付 A"
              autoFocus
            />
          </Field>
          <Field label="项目简介" hint="简述项目目标或范围，方便后续回顾识别（可选）。">
            <Input
              value={newDesc}
              maxLength={300}
              onChange={(e) => setNewDesc(e.target.value)}
              placeholder="例如：Q4 支付网关升级相关的研发与联调群"
            />
          </Field>
          <div className="flex flex-col gap-1.5">
            <span className="text-small font-medium text-fg-1">关联会话（已选 {newChats.length} 个）</span>
            <ChatCheckList
              chats={chats}
              selectedIds={newChats}
              onToggle={(cid) => setNewChats((cur) => (cur.includes(cid) ? cur.filter((x) => x !== cid) : [...cur, cid]))}
            />
          </div>
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="ghost" onClick={() => setCreateOpen(false)}>取消</Button>
            <Button variant="primary" disabled={!newName.trim() || creating} onClick={createProject}>
              <Plus />创建项目
            </Button>
          </div>
        </div>
      </Dialog>

      <Confirm
        open={!!deletingProject}
        onClose={() => setDeletingProject(null)}
        title={`删除项目「${deletingProject?.name ?? ''}」`}
        body="删除后该项目的配置与所有项目记忆条目将被永久清除，但不会影响原会话的聊天记录。"
        ok="确认删除"
        onOk={confirmDeleteProject}
      />
    </div>
  )
}
