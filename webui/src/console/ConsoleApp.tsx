import { CheckCircle2, ChevronDown, Download, ExternalLink, Loader2, Plus, RefreshCw, RotateCw, Users } from 'lucide-react'
import { useEffect, useState } from 'react'
import { type SelfUpdateState, type UpdateInfo, api } from '../api'
import { Mark } from '../Logo'
import { NavPills } from '../NavPills'
import { Link, navigate } from '../router'
import { ConsoleProvider, ThemeToggle, useConsole } from '../store'
import { AccountAvatar, Button, Dialog, Empty, GithubIcon, MenuContent, MenuItem, MenuRoot, MenuSeparator, MenuTrigger, REPO_URL, StateDot, attempt, btn, cn, stateLabel, toast } from '../ui'
import { Accounts } from './Accounts'
import { Chats } from './Chats'
import { LoginPanel } from './Login'
import { Logs } from './Logs'
import { MemoryPage } from './Memory'
import { Overview } from './Overview'
import { ReportsPage } from './Reports'
import { ServersPage } from './Servers'
import { SettingsPage } from './Settings'
import { TodosPage } from './Todos'

const TABS = [
  { id: 'overview', label: '概览' },
  { id: 'chats', label: '聊天记录' },
  { id: 'todos', label: '待办' },
  { id: 'reports', label: '日报' },
  { id: 'servers', label: '服务器' },
  { id: 'memory', label: '记忆' },
  { id: 'settings', label: '设置' },
  { id: 'logs', label: '日志' },
] as const
type TabId = (typeof TABS)[number]['id']

function parse(path: string) {
  const m = path.match(/^\/a\/([^/]+)(?:\/(\w+))?(?:\/([^/]+))?/)
  if (!m) return { view: path === '/accounts' ? 'accounts' : 'entry', id: '', tab: 'overview' as TabId, chat: '' }
  const tab = TABS.some((t) => t.id === m[2]) ? (m[2] as TabId) : 'overview'
  return { view: 'account', id: decodeURIComponent(m[1]!), tab, chat: m[3] ? decodeURIComponent(m[3]) : '' }
}

export function ConsoleApp({ path }: { path: string }) {
  return (
    <ConsoleProvider>
      <Shell path={path} />
    </ConsoleProvider>
  )
}

function AccountMenu({ currentId, tab, onAdd }: { currentId: string; tab: TabId; onAdd: () => void }) {
  const { accounts } = useConsole()
  const current = accounts.find((a) => a.id === currentId)
  return (
    <MenuRoot>
      <MenuTrigger asChild>
        <button type="button" className="press flex h-9 min-w-0 items-center gap-2 rounded-full pr-2 pl-1 outline-none hover:bg-fill-2 data-[state=open]:bg-fill-2">
          {current ? (
            <>
              <AccountAvatar account={current} size="sm" />
              <span className="max-w-40 truncate text-small font-medium">{current.name}</span>
              <StateDot state={current.state} />
            </>
          ) : (
            <span className="flex items-center gap-2 px-2 text-small font-medium"><Users className="size-4" />全部账号</span>
          )}
          <ChevronDown className="size-3.5 text-fg-3" />
        </button>
      </MenuTrigger>
      <MenuContent>
        {accounts.map((a) => (
          <MenuItem key={a.id} onSelect={() => navigate(`/a/${encodeURIComponent(a.id)}/${tab}`)}>
            <AccountAvatar account={a} size="sm" />
            <span className="min-w-0 flex-1">
              <span className="block truncate font-medium">{a.name}</span>
              <span className="block truncate text-caption text-fg-3">{[a.company, a.region_label, stateLabel(a.state)].filter(Boolean).join(' · ')}</span>
            </span>
            <StateDot state={a.state} />
          </MenuItem>
        ))}
        {accounts.length > 0 && <MenuSeparator />}
        <MenuItem onSelect={onAdd}>
          <span className="grid size-7 place-items-center"><Plus className="size-4" /></span>
          添加账号
        </MenuItem>
        <MenuItem onSelect={() => navigate('/accounts')}>
          <span className="grid size-7 place-items-center"><Users className="size-4" /></span>
          全部账号
        </MenuItem>
      </MenuContent>
    </MenuRoot>
  )
}

function renderInline(text: string) {
  const parts = text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g)
  return parts.map((p, i) => {
    if (p.startsWith('**') && p.endsWith('**')) return <strong key={i} className="font-semibold text-fg-1">{p.slice(2, -2)}</strong>
    if (p.startsWith('`') && p.endsWith('`')) return <code key={i} className="rounded-xs bg-fill-3 px-1 py-0.5 font-mono text-[0.9em] text-fg-1">{p.slice(1, -1)}</code>
    return <span key={i}>{p}</span>
  })
}

function ReleaseNotes({ text }: { text: string }) {
  const lines = text.split(/\r?\n/)
  return (
    <div className="flex flex-col gap-1.5 text-small leading-relaxed text-fg-2">
      {lines.map((raw, i) => {
        const line = raw.trim()
        if (!line) return <div key={i} className="h-1" />
        if (line.startsWith('### ')) return <h4 key={i} className="mt-2 text-small font-semibold text-fg-1">{renderInline(line.slice(4))}</h4>
        if (line.startsWith('## ')) return <h3 key={i} className="mt-2.5 text-body font-semibold text-fg-1">{renderInline(line.slice(3))}</h3>
        if (line.startsWith('# ')) return <h2 key={i} className="text-body font-semibold text-fg-1">{renderInline(line.slice(2))}</h2>
        if (line.startsWith('- ') || line.startsWith('* ')) {
          return (
            <div key={i} className="flex gap-2 pl-1">
              <span className="mt-2 size-1 shrink-0 rounded-full bg-fg-3" aria-hidden="true" />
              <span className="min-w-0 flex-1">{renderInline(line.slice(2))}</span>
            </div>
          )
        }
        return <p key={i}>{renderInline(line)}</p>
      })}
    </div>
  )
}

function fmtMB(bytes: number) {
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function Shell({ path }: { path: string }) {
  const { accounts, meta, loaded, error, refresh } = useConsole()
  const route = parse(path)
  const [adding, setAdding] = useState(false)
  const [updateOpen, setUpdateOpen] = useState(false)
  const [updateInfo, setUpdateInfo] = useState<UpdateInfo | null>(null)
  const [selfUpdate, setSelfUpdate] = useState<SelfUpdateState | null>(null)
  const [checkingUpdate, setCheckingUpdate] = useState(false)
  const [startingDownload, setStartingDownload] = useState(false)
  const [applyingUpdate, setApplyingUpdate] = useState(false)
  const account = accounts.find((a) => a.id === route.id)

  const checkUpdate = (force = false) => {
    setCheckingUpdate(true)
    api<UpdateInfo>('GET', `/update${force ? '?refresh=1' : ''}`)
      .then((info) => {
        setUpdateInfo(info)
        if (info.self_update) setSelfUpdate(info.self_update)
      })
      .catch(() => {})
      .finally(() => setCheckingUpdate(false))
  }

  useEffect(() => {
    checkUpdate(false)
  }, [])

  // 下载更新中时每 600ms 轮询下载进度
  useEffect(() => {
    if (selfUpdate?.state !== 'downloading') return
    let active = true
    const t = setInterval(() => {
      api<SelfUpdateState>('GET', '/update/status')
        .then((st) => {
          if (active) setSelfUpdate(st)
        })
        .catch(() => {})
    }, 600)
    return () => {
      active = false
      clearInterval(t)
    }
  }, [selfUpdate?.state])

  const startDownload = () => attempt(async () => {
    setStartingDownload(true)
    try {
      const st = await api<SelfUpdateState>('POST', '/update/download')
      setSelfUpdate(st)
    } finally {
      setStartingDownload(false)
    }
  })

  const applyUpdate = () => attempt(async () => {
    setApplyingUpdate(true)
    try {
      await api('POST', '/update/apply')
      setSelfUpdate((cur) => (cur ? { ...cur, state: 'applying' } : cur))
      toast('正在退出并启动新版…')
    } catch (e) {
      setApplyingUpdate(false)
      throw e
    }
  })

  // /console 是入口: 一个账号直接进它,多个进列表;链接里的账号不存在就回列表
  useEffect(() => {
    if (!loaded) return
    if (route.view === 'entry') {
      if (accounts.length === 1) navigate(`/a/${encodeURIComponent(accounts[0]!.id)}/overview`, { replace: true })
      else if (accounts.length > 1) navigate('/accounts', { replace: true })
    } else if (route.view === 'account' && !account) {
      navigate('/accounts', { replace: true })
    }
  }, [loaded, route.view, accounts, account])

  const base = account ? `/a/${encodeURIComponent(account.id)}` : ''
  // 「记忆」只在开了长期记忆时出现
  const tabs = TABS.filter((t) => t.id !== 'memory' || account?.memory || route.tab === 'memory')
  const nav = account && (
    <NavPills items={tabs.map((t) => ({ label: t.label, to: `${base}/${t.id}`, active: route.tab === t.id }))} />
  )

  const finishAdd = async (id: string) => {
    setAdding(false)
    await refresh()
    navigate(`/a/${encodeURIComponent(id)}/overview`)
  }

  let page = null
  if (error && !loaded) {
    page = <div className="grid h-full place-items-center"><Empty title="连不上控制台">{error}</Empty></div>
  } else if (loaded && !accounts.length) {
    page = (
      <div className="page-scroll grid h-full place-items-center p-6">
        <div className="fade-in flex flex-col items-center text-center">
          <h1 className="font-serif text-headline font-normal">
            扫码登录，<span className="text-fg-3">开始使用。</span>
          </h1>
          <p className="mt-2 mb-6 text-small text-fg-3">姓名、头像和公司信息会在登录后自动获取。</p>
          <LoginPanel onDone={finishAdd} />
        </div>
      </div>
    )
  } else if (route.view === 'accounts') {
    page = <Accounts onAdd={() => setAdding(true)} />
  } else if (account) {
    if (route.tab === 'chats') page = <Chats key={account.id} account={account} chatId={route.chat} />
    else if (route.tab === 'todos') page = <TodosPage key={account.id} account={account} />
    else if (route.tab === 'reports') page = <ReportsPage key={account.id} account={account} />
    else if (route.tab === 'servers') page = <ServersPage key={account.id} account={account} />
    else if (route.tab === 'settings') page = <SettingsPage key={account.id} account={account} />
    else if (route.tab === 'memory') page = <MemoryPage key={account.id} account={account} />
    else if (route.tab === 'logs') page = <Logs key={account.id} account={account} />
    else page = <Overview key={account.id} account={account} />
  }

  const su = selfUpdate ?? updateInfo?.self_update ?? null
  const canSelfUpdate = Boolean(updateInfo?.has_update && su?.supported)

  return (
    <div className="relative flex h-dvh flex-col overflow-hidden bg-surface-1">
      <header className="relative flex h-14 shrink-0 items-center gap-2 px-4">
        <Link to="/" aria-label="回到主页" className="flex shrink-0 items-center gap-2 no-underline">
          <Mark size={26} />
          <span className="hidden text-body font-medium tracking-tight sm:inline">LarkAgentX</span>
        </Link>
        {loaded && accounts.length > 0 && (
          <>
            <span aria-hidden="true" className="mx-1 hidden h-4 w-px bg-line-2 sm:block" />
            <AccountMenu currentId={route.id} tab={route.tab} onAdd={() => setAdding(true)} />
          </>
        )}
        <div className="absolute left-1/2 hidden -translate-x-1/2 min-[1140px]:block">{nav}</div>
        <div className="ml-auto flex shrink-0 items-center gap-1.5">
          {(meta?.app_version || meta?.version) && (
            <button
              type="button"
              onClick={() => { setUpdateOpen(true); if (!updateInfo) checkUpdate(false) }}
              title={
                su?.state === 'ready'
                  ? `新版 v${su.version || updateInfo?.latest} 已就绪，点击重启更新`
                  : updateInfo?.has_update
                    ? `发现新版本 v${updateInfo.latest}，点击查看`
                    : '点击检查更新'
              }
              className={cn(
                'press inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 font-mono text-caption tabular',
                su?.state === 'ready'
                  ? 'bg-success-soft text-success hover:bg-success-soft/80'
                  : updateInfo?.has_update
                    ? 'bg-accent-soft text-accent hover:bg-accent-soft/80'
                    : 'bg-fill-2 text-fg-3 hover:bg-fill-3 hover:text-fg-1',
              )}
            >
              {su?.state === 'ready' ? (
                <span className="size-1.5 rounded-full bg-success" aria-hidden="true" />
              ) : updateInfo?.has_update ? (
                <span className="size-1.5 rounded-full bg-accent" aria-hidden="true" />
              ) : null}
              v{meta?.app_version || meta?.version}
            </button>
          )}
          <a href={REPO_URL} target="_blank" rel="noreferrer" aria-label="GitHub" className={btn('ghost', 'icon')}>
            <GithubIcon />
          </a>
          <ThemeToggle />
        </div>
      </header>
      {account && <div className={cn('scrollbar-none shrink-0 overflow-x-auto px-3 pb-2 min-[1140px]:hidden')}>{nav}</div>}
      <main className="relative mx-2 mb-2 min-h-0 flex-1 overflow-hidden rounded-lg bg-bg shadow-raised">{page}</main>
      <Dialog open={adding} onClose={() => setAdding(false)} title="添加账号">
        {adding && <LoginPanel onDone={finishAdd} />}
      </Dialog>
      <Dialog open={updateOpen} onClose={() => setUpdateOpen(false)} title="版本与更新" width="max-w-2xl">
        <div className="flex flex-col gap-3.5 text-small">
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            <div className="flex items-center justify-between rounded-sm bg-fill-2 px-3.5 py-2.5">
              <span className="text-fg-3">当前版本</span>
              <span className="font-mono font-medium">v{updateInfo?.current || meta?.app_version || meta?.version}</span>
            </div>
            <div className="flex items-center justify-between rounded-sm bg-fill-2 px-3.5 py-2.5">
              <span className="text-fg-3">最新版本</span>
              <span className={cn('font-mono font-medium', updateInfo?.has_update ? 'text-accent' : 'text-fg-1')}>
                {updateInfo?.latest ? `v${updateInfo.latest}${updateInfo.has_update ? '（有新版本）' : '（已是最新）'}` : '—'}
              </span>
            </div>
          </div>
          {updateInfo?.error && (
            <p className="rounded-sm bg-warning-soft px-3.5 py-2.5 text-caption text-warning">{updateInfo.error}</p>
          )}
          {canSelfUpdate && su && su.state !== 'idle' && (
            <div className="rounded-md bg-fill-2 px-4 py-3">
              {su.state === 'downloading' && (
                <div className="flex flex-col gap-2">
                  <div className="flex items-center justify-between gap-2 text-caption">
                    <span className="truncate font-medium text-fg-1">正在下载 {su.asset_name || updateInfo?.asset_name || '更新包'}</span>
                    <span className="tabular shrink-0 font-mono text-fg-2">
                      {su.total_bytes > 0
                        ? `${fmtMB(su.downloaded_bytes)} / ${fmtMB(su.total_bytes)} · ${su.percent}%`
                        : `${fmtMB(su.downloaded_bytes)}`}
                    </span>
                  </div>
                  <div className="h-2 overflow-hidden rounded-full bg-fill-3">
                    <div
                      className="h-full rounded-full bg-accent transition-[width] duration-300"
                      style={{ width: `${su.total_bytes > 0 ? Math.max(3, Math.min(100, su.percent)) : 35}%` }}
                    />
                  </div>
                </div>
              )}
              {su.state === 'ready' && (
                <div className="flex items-center gap-2 text-small text-success">
                  <CheckCircle2 className="size-4 shrink-0" />
                  <span>
                    新版 {su.version ? `v${su.version}` : ''} 已下载完成
                    {su.total_bytes > 0 ? `（${fmtMB(su.total_bytes)}）` : ''}，点击「退出并启动新版」即可完成替换。
                  </span>
                </div>
              )}
              {su.state === 'applying' && (
                <div className="flex items-center gap-2 text-small text-accent">
                  <Loader2 className="spin size-4 shrink-0" />
                  <span>正在退出当前程序并启动新版，请稍候…</span>
                </div>
              )}
              {su.state === 'error' && (
                <div className="text-caption text-danger">{su.error || '更新包下载失败，请重试或通过浏览器手动下载。'}</div>
              )}
            </div>
          )}
          {updateInfo?.notes && (
            <div className="max-h-[55vh] min-h-56 overflow-y-auto rounded-md bg-fill-2 px-5 py-4">
              <ReleaseNotes text={updateInfo.notes} />
            </div>
          )}
          <div className="mt-1 flex flex-wrap items-center justify-end gap-2">
            <Button type="button" variant="ghost" disabled={checkingUpdate || su?.state === 'downloading' || su?.state === 'applying'} onClick={() => checkUpdate(true)} className="mr-auto">
              {checkingUpdate ? <Loader2 className="spin size-3.5" /> : <RefreshCw className="size-3.5" />}
              重新检查
            </Button>
            <a
              href={updateInfo?.releases_url || 'https://github.com/cloud-1104/LarkAgentX/releases'}
              target="_blank"
              rel="noreferrer"
              className={btn('ghost', 'md')}
            >
              <ExternalLink className="size-3.5" />
              Releases
            </a>
            {updateInfo?.has_update && (
              canSelfUpdate && su ? (
                <>
                  <a
                    href={updateInfo.download_url || updateInfo.url}
                    target="_blank"
                    rel="noreferrer"
                    className={btn('secondary', 'md')}
                  >
                    <Download className="size-3.5" />
                    浏览器下载
                  </a>
                  {su.state === 'ready' ? (
                    <Button type="button" variant="primary" disabled={applyingUpdate} onClick={() => void applyUpdate()}>
                      {applyingUpdate ? <Loader2 className="spin size-3.5" /> : <RotateCw className="size-3.5" />}
                      退出并启动新版
                    </Button>
                  ) : su.state === 'applying' ? (
                    <Button type="button" variant="primary" disabled>
                      <Loader2 className="spin size-3.5" />
                      正在退出并启动新版…
                    </Button>
                  ) : su.state === 'downloading' ? (
                    <Button type="button" variant="primary" disabled>
                      <Loader2 className="spin size-3.5" />
                      下载中 {su.percent}%
                    </Button>
                  ) : (
                    <Button type="button" variant="primary" disabled={startingDownload} onClick={() => void startDownload()}>
                      {startingDownload ? <Loader2 className="spin size-3.5" /> : <Download className="size-3.5" />}
                      {su.state === 'error' ? '重新下载' : '下载更新'}
                    </Button>
                  )}
                </>
              ) : (
                <a
                  href={updateInfo.download_url || updateInfo.url}
                  target="_blank"
                  rel="noreferrer"
                  className={btn('primary', 'md')}
                >
                  <Download className="size-3.5" />
                  下载新版
                </a>
              )
            )}
          </div>
        </div>
      </Dialog>
    </div>
  )
}
