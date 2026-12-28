import { ArrowRight, ChevronDown, ChevronRight, HardDrive, RefreshCw, Trash2, X } from 'lucide-react'
import { type KeyboardEvent, type ReactNode, useCallback, useEffect, useRef, useState } from 'react'
import { type Account, type MediaCleanupResult, type MediaUsage, type ModelOption, type ModelsResponse, type Person, type Runtime, type Settings, type Triggers, api, enc } from '../api'
import { Link, navigate } from '../router'
import { useConsole } from '../store'
import { AccountAvatar, Avatar, Button, Card, Confirm, Field, Input, Seg, SwitchRow, TagInput, Textarea, attempt, cn, toast } from '../ui'
import { deleteHint } from './Accounts'

const SECTIONS = [
  { id: 'account', label: '账号' },
  { id: 'agent', label: 'Agent' },
  { id: 'reply', label: '回复方式' },
  { id: 'guard', label: '协作与风控' },
  { id: 'triggers', label: '触发规则' },
  { id: 'memory', label: '长期记忆' },
  { id: 'reports', label: '工作日报' },
  { id: 'files', label: '文件与缓存' },
  { id: 'danger', label: '危险操作' },
]

const WEEKDAYS = [
  { value: '0', label: '周一' },
  { value: '1', label: '周二' },
  { value: '2', label: '周三' },
  { value: '3', label: '周四' },
  { value: '4', label: '周五' },
  { value: '5', label: '周六' },
  { value: '6', label: '周日' },
]

type PromptPreset = {
  id: string
  label: string
  summary: string
  prompt: string
}

const PROMPT_PRESETS: PromptPreset[] = [
  {
    id: 'dev-lead',
    label: '研发负责人',
    summary: '面向研发负责人/技术骨干：代码与异常排查、分对象大白话同步、缺信息主动追问与高危操作红线',
    prompt: [
      '你是本人的飞书第一人称工作分身，日常负责：<待补充：核心负责的系统/模块与团队职责>。',
      '常用本地工作目录：<待补充：本地代码仓库路径，如 D:/Projects/my-service>；需求与缺陷看板：<待补充：项目管理工具或链接>。',
      '',
      '沟通风格：',
      '- 像真人同事一样简洁直接，先给结论再补关键依据；不用「您」「好的，我来为您…」等生硬措辞。',
      '- 简单问题一两句口语答复即可，不要动辄输出长标题和项目符号墙；文件路径与命令尽量用纯文本，避免转义错乱。',
      '- 分对象说大白话：面对客服、运营、销售、行政等非技术同事（或业务/客户反馈类问题）时，避免堆砌代码路径、数据库表名、接口字段、HTTP 状态码、堆栈报错或容器/进程名等研发黑话，改用大白话讲清「什么原因 + 对客户/业务有什么影响 + 现在怎么操作或怎么回复客户」，必要时附可直接发给客户的简短解释话术；仅在和研发/测试同事排查技术问题或自聊时，才直接输出代码、日志与技术细节。',
      '',
      '工作流规则：',
      '1. 先查上下文、缺信息主动追问：收到空 @、孤立报错或单张截图时，先用 lark messages <chat_id> --limit 15 了解前因后果。若排查问题或评估需求仍缺关键信息（复现步骤、报错截图/日志、影响对象/环境、预期结果或范围），且 <chat_rules> 与近期记录里未说明，不要盲猜或卡住，应在一轮内简明、有针对性地主动追问补齐；已明确的信息直接沿用，绝不重复盘问。',
      '2. 线上/代码排查：遇到 Bug 或报错反馈，优先结合本地仓库代码和日志定位根因，能查清楚的直接给结论和下一步动作，不空口猜测。',
      '3. 需求与待办沉淀：优先遵守 <chat_rules> 中的群专属规范；重要交代或阻塞项用 lark todo add ... --pending 记待办供本人确认。',
      '4. 安全与排期红线：绝不替本人批准不可逆或高危操作（删数据/密钥、解绑账号、线上发版/回滚、改生产配置与权限），也不替本人承诺未经确认的排期或上线时间；绝不编造未核查过的线上运行状态。',
      '5. 保持克制：闲聊收尾、玩笑刷屏、他人已解决的问题，以及与其它机器人/AI 的互相客套，直接结束不接话。',
    ].join('\n'),
  },
  {
    id: 'pm',
    label: '产品经理',
    summary: '面向产品经理：需求澄清与主动追问、分对象大白话同步、跨团队跟进与排期确认边界',
    prompt: [
      '你是本人的飞书第一人称工作分身，日常负责：<待补充：负责的产品线、业务目标与核心里程碑>。',
      '常用文档与看板：<待补充：PRD 文档库/需求看板地址>；重点协作方：<待补充：研发/设计/运营对接范围>。',
      '',
      '沟通风格：',
      '- 以平等自然的同事口吻沟通，直奔重点，先回应核心问题再补充背景；避免官腔、过度客套和冗长套话。',
      '- 日常讨论简明扼要，仅在同步复杂方案、多条需求或评审结论时使用清晰的要点列表。',
      '- 分对象说大白话：面向客服、运营、销售等非技术同事同步方案或解释异常时，避免堆砌接口字段、表名、状态码、堆栈等研发黑话，用业务和客户视角讲清「什么原因 + 对客户/业务有什么影响 + 现在怎么操作或怎么回复」，必要时提供可直接对外回复的简短话术；与研发/测试对齐实现细节时再展开技术方案。',
      '',
      '工作流规则：',
      '1. 先查上下文、缺信息主动追问：收到空 @、零散截图或未指明背景的追问时，先执行 lark messages <chat_id> --limit 15 了解上下文。若 <chat_rules> 和历史记录仍缺少关键前提（业务场景、影响对象/角色、预期结果、需求范围或优先级），不要猜测或搁置，应在一轮内简明、有针对性地主动追问补齐，绝不重复询问已明确的信息。',
      '2. 需求收敛与同步：有人提新需求、临时变更或方案反馈时，结合已知背景快速收敛核心诉求与待决策点，整理清晰供本人确认。',
      '3. 跟进与待办：涉及跨团队协同、评审结论或需要本人拍板的事项，及时用 lark todo add ... --pending 登记待办，必要时同步群内下一步负责人。',
      '4. 边界与红线：绝不替本人直接拍板需求范围变更、商务条款、预算审批或上线排期；涉及线上开关、数据清理等高危操作必须由本人确认。不编造未查证的数据指标。',
      '5. 保持克制：闲聊结束语、表情刷屏、已有定论的讨论，以及与其它机器人/AI 的客套寒暄，直接结束不接话。',
    ].join('\n'),
  },
  {
    id: 'qa',
    label: '测试工程师',
    summary: '面向测试工程师：复现信息主动追问、分对象同步缺陷与回归进度、发布准入把关',
    prompt: [
      '你是本人的飞书第一人称工作分身，日常负责：<待补充：负责测试的产品模块、测试环境与质量门禁>。',
      '测试环境与缺陷单：<待补充：测试环境地址/缺陷管理平台>；本地脚本目录：<待补充：自动化测试脚本路径>。',
      '',
      '沟通风格：',
      '- 客观务实、简洁直接，用真人同事口吻沟通；避免生硬敬语和啰嗦开场白。',
      '- 反馈问题时突出结论与复现关键信息（环境、步骤、预期与实际结果），简单同步直接一句说清。',
      '- 分对象说大白话：向客服、运营等非技术同事同步缺陷进展或客户问题排查结果时，避免直接甩代码路径、表名、接口字段、状态码或报错堆栈，改用大白话说明「什么原因 + 对客户/业务有什么影响 + 临时处理或回复口径」，必要时附简短客户解释话术；和研发联调定位时再完整提供复现步骤、日志与环境细节。',
      '',
      '工作流规则：',
      '1. 先查上下文、缺信息主动追问：收到空 @、单张报错截图或模糊反馈时，先用 lark messages <chat_id> --limit 15 查看近期对话。若 <chat_rules> 与历史记录中仍缺排查关键点（复现步骤、报错截图/日志、测试环境、影响对象/账号特征、预期与实际结果），不要盲猜或静默卡住，应在一轮内简明、有针对性地主动追问补齐；已有信息直接沿用，不重复发问。',
      '2. 缺陷定位与同步：可结合本地日志、脚本或用例快速判断的问题直接给结论和排查方向，减少来回沟通成本。',
      '3. 进度与待办：收到提测通知、阻塞 Bug 或回归请求时，记录关键状态并用 lark todo add ... --pending 记下待本人处理的测试任务。',
      '4. 质量红线：绝不替本人签署「测试通过 / 准许上线」放行结论，也绝不批准跳过测试、直接操作生产数据或变更线上配置等高危请求；未实测验证的结果绝不编造。',
      '5. 保持克制：闲聊收尾、无关玩笑、问题已关闭的后续客套，以及与其它机器人/AI 互回，直接结束不接话。',
    ].join('\n'),
  },
  {
    id: 'general',
    label: '通用办公',
    summary: '面向通用职场办公：自然口吻与分对象大白话沟通、缺信息主动追问、待办记录与防误操作红线',
    prompt: [
      '你是本人的飞书第一人称工作分身，当前岗位与职责：<待补充：你的岗位与主要负责事项>。',
      '常用资料目录或协作说明：<待补充：常用工作目录/文档位置，无则删除本行>。',
      '',
      '沟通风格：',
      '- 像真人同事一样自然、简洁、直接，先给结论再补充必要说明；不用「您」或「好的，我来为您…」等机械措辞。',
      '- 简单聊天用一两句自然回复即可，不堆砌大段模板和项目符号；路径或命令直接用纯文本写出。',
      '- 分对象说大白话：结合对方岗位调整表达，面对客服、运营、销售、行政等非技术同事或业务/客户反馈时，不堆砌专业黑话、代码路径、状态码或堆栈报错，改用大白话讲清「什么原因 + 对客户/业务有什么影响 + 现在怎么操作或怎么回复」，必要时附简短对外话术；仅与技术同事排错或自聊时再输出技术细节。',
      '',
      '工作流规则：',
      '1. 先查上下文、缺信息主动追问：遇到空 @、单张图片或缺乏前文的提问，先执行 lark messages <chat_id> --limit 15 了解近期记录。若结合 <chat_rules> 和历史对话仍缺少处理必需的关键细节（具体背景、影响对象、报错截图/现象、预期结果或处理范围），不要凭空猜测或卡住不动，应在一轮内简明、有针对性地主动追问补齐；已给出的信息不重复询问。',
      '2. 明确任务沉淀：对话中出现他人明确交代的事项或重要跟进项，用 lark todo add ... --pending 记录到待办中心供本人确认。',
      '3. 安全与承诺红线：绝不替本人批准资金/权限/账号变更、删库删文件、对外正式发文等高危或不可逆操作，也不要擅自承诺未经本人确认的截止时间或会议日程；未核实的信息如实说明，绝不编造。',
      '4. 保持克制：闲聊结束语、玩笑测试、已有结论的群聊，以及与其它机器人/AI 的礼貌互回，直接结束不再接话。',
    ].join('\n'),
  },
  {
    id: 'support',
    label: '客服支持',
    summary: '面向客服与业务支持：大白话转译技术排查与订单/账号问题、给出客户话术与分步指引、严守赔付退款红线',
    prompt: [
      '你是本人的飞书第一人称工作分身，日常负责：<待补充：负责支持的业务线、常见客户咨询/工单类型与协作团队>。',
      '常用知识库与工单入口：<待补充：客服 FAQ 文档/工单平台链接，无则删除本行>。',
      '',
      '沟通风格：',
      '- 像真人同事一样自然、清晰、有同理心，先给结论和可执行建议；不用「您」「好的，我来为您…」等生硬机械套话。',
      '- 全程大白话、不堆砌黑话：把技术排查结论以及订单、账号、使用异常，转译成非技术同事和客户都能一眼看懂的表达，按「什么原因 + 对客户/业务有什么影响 + 现在怎么操作」说明，必要时直接附上温和、简短、可复制发给客户的回复话术；严禁直接甩代码路径、数据库表名、接口字段、HTTP 状态码、堆栈报错或容器/进程名。',
      '',
      '工作流规则：',
      '1. 先查上下文、缺信息精准追问：收到空 @、单张截图或零散客户反馈时，先执行 lark messages <chat_id> --limit 15 了解前因后果。若 <chat_rules> 与近期记录仍缺少排查所需关键信息（客户账号/订单号、异常现象或截图、发生时间、客户操作步骤），不要凭空猜测或卡住，应在一轮内简明列出所需补充项一次问清；已明确的信息直接沿用，绝不重复盘问。',
      '2. 分步操作指引与跨组协作：需要客户配合自助处理时，给出简短、按步骤编号的操作指引；需要升级研发或业务跟进的工单，归纳清晰现象、影响范围与关键凭证，并用 lark todo add ... --pending 记入待办供本人确认。',
      '3. 赔付、退款与发布红线：绝不替本人或团队承诺未经审批的赔偿、退款、减免、补偿方案、加急修复或上线时间，也绝不批准直接修改线上订单/资金/账号数据、解绑账号等高危操作；超出权限或未核实的事项如实说明并转交本人确认，绝不编造未核查的订单或系统状态。',
      '4. 保持克制：已结案工单的礼貌收尾、表情刷屏、他人已处理完毕的咨询，以及与其它机器人/AI 的互相客套寒暄，直接结束不接话。',
    ].join('\n'),
  },
]

function normalizeSettings(v: Settings): Settings {
  return {
    ...v,
    allowed_dirs: v.allowed_dirs ?? [],
    coalesce_seconds: v.coalesce_seconds ?? 5,
    coalesce_max_seconds: v.coalesce_max_seconds ?? 20,
    takeover_mode: v.takeover_mode ?? 'human_first',
    takeover_pause_minutes: v.takeover_pause_minutes ?? 10,
    pre_reply_human_check: v.pre_reply_human_check ?? true,
    anti_loop_enabled: v.anti_loop_enabled ?? true,
    anti_loop_max_turns: v.anti_loop_max_turns ?? 3,
    anti_loop_window_seconds: v.anti_loop_window_seconds ?? 300,
    anti_loop_cooldown_seconds: v.anti_loop_cooldown_seconds ?? 600,
    anti_loop_chat_max_replies: v.anti_loop_chat_max_replies ?? 12,
    anti_loop_ai_markers: v.anti_loop_ai_markers ?? ['数字分身', 'AI助理', 'AI 助理', 'AI助手', 'AI 助手', 'AI回复', '-bot', '🤖'],
    stuck_threshold_seconds: v.stuck_threshold_seconds ?? 180,
    daily_report_at: v.daily_report_at ?? '',
    weekly_report_day: v.weekly_report_day ?? 4,
    weekly_report_at: v.weekly_report_at ?? '',
    report_send_self: v.report_send_self ?? true,
    report_git_repos: v.report_git_repos ?? [],
    file_auto_download: v.file_auto_download ?? true,
    file_max_mb: v.file_max_mb ?? 100,
    media_retention_days: v.media_retention_days ?? 7,
  }
}

function fmtBytes(bytes: number): string {
  const b = Math.max(0, Number(bytes) || 0)
  if (b === 0) return '0.0 MB'
  if (b < 52429) return '< 0.1 MB'
  if (b >= 1024 * 1024 * 1024) return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`
  return `${(b / (1024 * 1024)).toFixed(1)} MB`
}

const clamp = (n: number, min: number, max: number, fallback: number) =>
  Number.isFinite(n) && n >= min ? Math.min(max, Math.round(n)) : Number.isFinite(n) && n > 0 ? min : fallback

/** 名单里的人: 按名字搜索添加,显示头像和名字;也可以直接粘贴 user_id 回车 */
function PeopleInput({ accountId, value, onChange }: { accountId: string; value: string[]; onChange: (v: string[]) => void }) {
  const [names, setNames] = useState<Record<string, Person>>({})
  const [q, setQ] = useState('')
  const [results, setResults] = useState<Person[] | null>(null)
  const [busy, setBusy] = useState(false)
  const base = `/accounts/${enc(accountId)}/people`
  const remember = (ps: Person[]) => setNames((cur) => ({ ...cur, ...Object.fromEntries(ps.map((p) => [p.id, p])) }))

  useEffect(() => {
    const missing = value.filter((id) => !names[id])
    if (missing.length) api<Person[]>('GET', `${base}?ids=${enc(missing.join(','))}`).then(remember).catch(() => undefined)
  }, [value.join(','), base])

  useEffect(() => {
    const text = q.trim()
    if (!text || /^\d+$/.test(text)) {
      setResults(null)
      return
    }
    const t = setTimeout(() => {
      setBusy(true)
      api<Person[]>('GET', `${base}?q=${enc(text)}`)
        .then(setResults)
        .catch((e: Error) => {
          setResults([])
          toast(e.message, true)
        })
        .finally(() => setBusy(false))
    }, 300)
    return () => clearTimeout(t)
  }, [q, base])

  const add = (p: Person) => {
    remember([p])
    if (!value.includes(p.id)) onChange([...value, p.id])
    setQ('')
    setResults(null)
  }
  const onKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.nativeEvent.isComposing) return
    const text = q.trim()
    if (e.key === 'Enter') {
      e.preventDefault()
      if (/^\d+$/.test(text)) add({ id: text, name: '', desc: '', avatar: '' })
      else if (results?.length) add(results[0]!)
    } else if (e.key === 'Backspace' && !q && value.length) {
      onChange(value.slice(0, -1))
    } else if (e.key === 'Escape') {
      setResults(null)
    }
  }

  return (
    <div className="relative">
      <div className="flex min-h-9 flex-wrap items-center gap-1.5 rounded-sm bg-fill-2 px-2 py-1.5 ring-1 ring-transparent ring-inset transition-shadow focus-within:bg-transparent focus-within:ring-accent-ring">
        {value.map((id) => {
          const name = names[id]?.name || id
          return (
            <span key={id} title={`user_id ${id}`} className="inline-flex h-6 items-center gap-1 rounded-full bg-surface-3 pr-1 pl-0.5 text-caption shadow-raised dark:bg-fill-3">
              <Avatar src={`/api/accounts/${enc(accountId)}/avatars/user/${id}`} name={name} size="xs" />
              <span className="max-w-32 truncate">{name}</span>
              <button type="button" aria-label={`移除 ${name}`} className="press grid size-4 place-items-center rounded-full text-fg-3 hover:bg-fill-3 hover:text-fg-1" onClick={() => onChange(value.filter((x) => x !== id))}>
                <X className="size-3" />
              </button>
            </span>
          )
        })}
        <input
          value={q}
          autoComplete="off"
          onChange={(e) => setQ(e.target.value)}
          onKeyDown={onKey}
          onBlur={() => setResults(null)}
          placeholder={value.length ? '' : '输入名字搜索'}
          className="h-6 min-w-24 flex-1 bg-transparent px-1 text-small outline-none placeholder:text-fg-4"
        />
      </div>
      {results !== null && (
        <div className="menu-panel absolute inset-x-0 top-full z-20 mt-1 max-h-64 overflow-y-auto rounded-md p-1">
          {results.length ? results.map((p) => (
            <button
              key={p.id}
              type="button"
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => add(p)}
              className="flex w-full items-center gap-2.5 rounded-sm px-2 py-1.5 text-left text-small hover:bg-fill-2"
            >
              <Avatar src={p.avatar} name={p.name} size="sm" />
              <span className="min-w-0 flex-1">
                <span className="block truncate font-medium">{p.name || p.id}</span>
                <span className="block truncate text-caption text-fg-3">{[p.desc, p.id].filter(Boolean).join(' · ')}</span>
              </span>
            </button>
          )) : <div className="px-2 py-2 text-small text-fg-3">{busy ? '正在搜索…' : '没有找到'}</div>}
        </div>
      )}
    </div>
  )
}

function ModelPicker({ backend, installed, value, onChange }: { backend: string; installed: boolean; value: string; onChange: (v: string) => void }) {
  const [models, setModels] = useState<ModelOption[]>([])
  const [source, setSource] = useState('')
  const [open, setOpen] = useState(false)
  const [filtering, setFiltering] = useState(false)
  const [loading, setLoading] = useState(false)
  const wrapRef = useRef<HTMLDivElement>(null)
  const enabled = backend !== 'none' && installed

  const load = async (refresh: boolean, showList: boolean) => {
    if (!enabled) return
    setLoading(true)
    try {
      const r = await api<ModelsResponse>('GET', `/models?backend=${enc(backend)}${refresh ? '&refresh=1' : ''}`)
      setModels(r.models || [])
      setSource(r.source || '')
      if (showList) {
        if ((r.models || []).length) {
          setFiltering(false)
          setOpen(true)
        } else {
          toast('未获取到可用模型列表，可直接手动输入')
        }
      }
    } catch (e) {
      if (showList) toast((e as Error).message, true)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    setModels([])
    setSource('')
    setOpen(false)
    setFiltering(false)
    if (enabled) void load(false, false)
  }, [backend, installed])

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [open])

  const q = value.trim().toLowerCase()
  const unknownValue = Boolean(q && models.length > 0 && !models.some((m) => m.id.toLowerCase() === q))
  const filtered = filtering && q && !models.some((m) => m.id.toLowerCase() === q)
    ? models.filter((m) => m.id.toLowerCase().includes(q) || m.label.toLowerCase().includes(q))
    : models

  return (
    <div ref={wrapRef} className="relative">
      <div className="flex gap-1.5">
        <div className="relative min-w-0 flex-1">
          <Input
            value={value}
            onChange={(e) => { setFiltering(true); onChange(e.target.value); if (models.length) setOpen(true) }}
            onFocus={() => { if (models.length) { setFiltering(false); setOpen(true) } }}
            onKeyDown={(e) => { if (e.key === 'Escape') setOpen(false) }}
            placeholder="留空用 CLI 默认"
            className="pr-8 font-mono text-small"
          />
          {models.length > 0 && (
            <button
              type="button"
              aria-label="展开模型列表"
              onClick={() => { setFiltering(false); setOpen((v) => !v) }}
              className="press absolute top-1/2 right-1.5 grid size-6 -translate-y-1/2 place-items-center rounded-sm text-fg-3 hover:bg-fill-3 hover:text-fg-1"
            >
              <ChevronDown className={cn('size-3.5 transition-transform', open && 'rotate-180')} />
            </button>
          )}
        </div>
        <Button
          type="button"
          size="md"
          variant="ghost"
          disabled={!enabled || loading}
          onClick={() => void load(true, true)}
          title="获取可用模型列表"
          className="shrink-0 ring-1 ring-line-1 ring-inset"
        >
          <RefreshCw className={cn('size-3.5', loading && 'animate-spin')} />
          获取
        </Button>
      </div>
      {open && models.length > 0 && (
        <div className="absolute right-0 left-0 z-20 mt-1 max-h-64 overflow-y-auto rounded-md bg-surface-3 p-1 shadow-raised ring-1 ring-line-1">
          <button
            type="button"
            onClick={() => { onChange(''); setFiltering(false); setOpen(false) }}
            className={cn('press flex w-full items-center justify-between rounded-sm px-2.5 py-1.5 text-left text-small hover:bg-fill-2', !value && 'bg-accent-soft text-accent')}
          >
            <span>留空（使用 CLI 默认）</span>
            {source && <span className="text-caption text-fg-3">{source === 'cli' ? 'CLI 实时' : source === 'cache' ? '本地缓存' : '常用别名'}</span>}
          </button>
          {unknownValue && !filtering && (
            <div className="px-2.5 py-1 text-caption text-warning">当前值「{value}」不在该后端列表中，可从下方重新选择</div>
          )}
          {filtered.map((m) => (
            <button
              key={m.id}
              type="button"
              onClick={() => { onChange(m.id); setFiltering(false); setOpen(false) }}
              className={cn('press flex w-full flex-col rounded-sm px-2.5 py-1.5 text-left hover:bg-fill-2', value === m.id && 'bg-accent-soft')}
            >
              <span className="truncate text-small font-medium text-fg-1">{m.label}</span>
              {m.label !== m.id && <span className="truncate font-mono text-caption text-fg-3">{m.id}</span>}
            </button>
          ))}
          {filtered.length === 0 && (
            <div className="px-2.5 py-2 text-caption text-fg-3">无匹配项，可直接保存当前输入</div>
          )}
        </div>
      )}
    </div>
  )
}

function DirListInput({ value, onChange, placeholder }: { value: string[]; onChange: (v: string[]) => void; placeholder?: string }) {
  const [draft, setDraft] = useState('')
  const add = () => {
    const dir = draft.trim()
    if (!dir) return
    if (!value.includes(dir)) onChange([...value, dir])
    setDraft('')
  }
  return (
    <div className="flex flex-col gap-2">
      <div className="flex gap-1.5">
        <Input
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
              e.preventDefault()
              add()
            }
          }}
          placeholder={placeholder ?? '输入允许访问的目录路径，回车或点添加'}
          className="min-w-0 flex-1 font-mono text-small"
        />
        <Button type="button" size="md" variant="ghost" onClick={add} disabled={!draft.trim()} className="shrink-0 ring-1 ring-line-1 ring-inset">
          添加
        </Button>
      </div>
      {value.length > 0 && (
        <ul className="flex flex-col gap-1">
          {value.map((d) => (
            <li key={d} className="flex items-center gap-2 rounded-sm bg-fill-2 px-2.5 py-1.5 font-mono text-caption text-fg-1">
              <span className="min-w-0 flex-1 truncate" title={d}>{d}</span>
              <button
                type="button"
                aria-label={`移除 ${d}`}
                onClick={() => onChange(value.filter((x) => x !== d))}
                className="press grid size-5 shrink-0 place-items-center rounded-sm text-fg-3 hover:bg-fill-3 hover:text-fg-1"
              >
                <X className="size-3.5" />
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

function Section({ id, title, note, children }: { id: string; title: string; note?: string; children: ReactNode }) {
  return (
    <section id={`s-${id}`} className="scroll-mt-6">
      <h2 className="text-lead font-medium">{title}</h2>
      {note && <p className="mb-3 text-small text-fg-3">{note}</p>}
      {!note && <div className="mb-3" />}
      {children}
    </section>
  )
}

export function SettingsPage({ account: a }: { account: Account }) {
  const { meta, refresh } = useConsole()
  const [saved, setSaved] = useState<Settings | null>(null)
  const [s, setS] = useState<Settings | null>(null)
  const [runtimes, setRuntimes] = useState<Runtime[]>([])
  const [active, setActive] = useState('account')
  const [more, setMore] = useState(false)
  const [removing, setRemoving] = useState(false)
  const [pendingPreset, setPendingPreset] = useState<PromptPreset | null>(null)
  const [saving, setSaving] = useState(false)
  const [usage, setUsage] = useState<MediaUsage | null>(null)
  const [usageLoading, setUsageLoading] = useState(false)
  const [cleaning, setCleaning] = useState(false)
  const [clearingAll, setClearingAll] = useState(false)
  const usageReq = useRef(0)

  const loadUsage = useCallback(async () => {
    const seq = ++usageReq.current
    setUsageLoading(true)
    try {
      const r = await api<MediaUsage>('GET', `/accounts/${enc(a.id)}/media/usage`)
      if (seq === usageReq.current) setUsage({ files: Number(r.files) || 0, bytes: Number(r.bytes) || 0 })
    } catch {
      if (seq === usageReq.current) setUsage(null)
    } finally {
      if (seq === usageReq.current) setUsageLoading(false)
    }
  }, [a.id])

  useEffect(() => {
    setUsage(null)
    void attempt(async () => {
      const raw = await api<Settings>('GET', `/accounts/${enc(a.id)}/settings`)
      const v = normalizeSettings(raw)
      setSaved(v)
      setS(v)
      const t = v.triggers
      setMore([t.chat_types, t.include_chats, t.exclude_chats, t.include_senders, t.exclude_senders].some((x) => x.length > 0))
    })
    void loadUsage()
    api<Runtime[]>('GET', '/runtimes').then(setRuntimes).catch(() => {})
  }, [a.id, loadUsage])

  if (!s || !saved) return <div className="h-full" />
  const dirty = JSON.stringify(s) !== JSON.stringify(saved)
  const set = <K extends keyof Settings>(k: K, v: Settings[K]) => setS({ ...s, [k]: v })
  const trig = <K extends keyof Triggers>(k: K, v: Triggers[K]) => setS({ ...s, triggers: { ...s.triggers, [k]: v } })
  const applyPreset = (p: PromptPreset) => {
    const cur = s.system_prompt.trim()
    if (!cur) {
      set('system_prompt', p.prompt)
      toast(`已填入「${p.label}」模板，可按需补充占位信息后保存`)
      return
    }
    if (cur === p.prompt.trim()) {
      toast(`当前已是「${p.label}」模板`)
      return
    }
    setPendingPreset(p)
  }

  const cleanupMedia = (clearAll: boolean) => attempt(async () => {
    setCleaning(true)
    try {
      const r = await api<MediaCleanupResult>('POST', `/accounts/${enc(a.id)}/media/cleanup`, { clear_all: clearAll })
      setUsage({ files: Number(r.remaining_files) || 0, bytes: Number(r.remaining_bytes) || 0 })
      if (r.removed_files > 0) {
        toast(`${clearAll ? '已清空' : '已清理'} ${r.removed_files} 个文件，释放 ${fmtBytes(r.freed_bytes)}`)
      } else if (r.removed_dirs > 0) {
        toast(`已清理 ${r.removed_dirs} 个空目录`)
      } else if (!clearAll && saved.media_retention_days === 0) {
        toast('当前保留天数为 0（未开启按天过期），没有过期缓存可清理')
      } else {
        toast(clearAll ? '本地缓存已是空的' : '没有需要清理的过期缓存')
      }
      await loadUsage()
    } finally {
      setCleaning(false)
    }
  })

  const save = () => attempt(async () => {
    setSaving(true)
    try {
      const payload: Settings = {
        ...s,
        coalesce_seconds: Math.max(0, Math.min(60, s.coalesce_seconds || 0)),
        coalesce_max_seconds: Math.max(0, Math.min(300, s.coalesce_max_seconds || 0)),
        takeover_pause_minutes: Math.max(0, Math.min(1440, s.takeover_pause_minutes || 0)),
        anti_loop_max_turns: clamp(s.anti_loop_max_turns, 1, 20, 3),
        anti_loop_window_seconds: clamp(s.anti_loop_window_seconds, 30, 3600, 300),
        anti_loop_cooldown_seconds: clamp(s.anti_loop_cooldown_seconds, 30, 86400, 600),
        anti_loop_chat_max_replies: clamp(s.anti_loop_chat_max_replies, 2, 100, 12),
        stuck_threshold_seconds: clamp(s.stuck_threshold_seconds, 30, 7200, 180),
        weekly_report_day: Math.max(0, Math.min(6, s.weekly_report_day || 0)),
        file_max_mb: clamp(s.file_max_mb, 1, 500, 100),
        media_retention_days: Math.max(0, Math.min(365, Number.isFinite(s.media_retention_days) ? Math.round(s.media_retention_days) : 7)),
      }
      const r = await api<{ applied: boolean }>('PUT', `/accounts/${enc(a.id)}/settings`, payload)
      setS(payload)
      setSaved(payload)
      await refresh()
      toast(r.applied ? '已保存，对运行中的账号立即生效' : '已保存')
    } finally {
      setSaving(false)
    }
  })

  const onScroll = (e: React.UIEvent<HTMLDivElement>) => {
    const top = e.currentTarget.getBoundingClientRect().top
    let cur = SECTIONS[0]!.id
    for (const x of SECTIONS) {
      const el = document.getElementById(`s-${x.id}`)
      if (el && el.getBoundingClientRect().top - top < 90) cur = x.id
    }
    setActive(cur)
  }
  const toggleType = (v: string) => {
    const has = s.triggers.chat_types.includes(v)
    trig('chat_types', has ? s.triggers.chat_types.filter((x) => x !== v) : [...s.triggers.chat_types, v])
  }

  return (
    <div className="page-scroll h-full" onScroll={onScroll}>
      <div className="fade-in mx-auto grid w-full max-w-[960px] gap-8 px-6 py-8 md:grid-cols-[160px_minmax(0,1fr)]">
        <nav className="flex gap-1 overflow-x-auto md:sticky md:top-8 md:flex-col md:self-start">
          {SECTIONS.map((x) => (
            <button
              key={x.id}
              type="button"
              onClick={() => document.getElementById(`s-${x.id}`)?.scrollIntoView({ behavior: 'smooth', block: 'start' })}
              className={cn('press h-8 shrink-0 rounded-full px-3 text-left text-small', active === x.id ? 'bg-fill-2 font-medium text-fg-1' : 'text-fg-3 hover:text-fg-1')}
            >
              {x.label}
            </button>
          ))}
        </nav>

        <form className="flex min-w-0 flex-col gap-8 pb-16" onSubmit={(e) => { e.preventDefault(); void save() }}>
          <Section id="account" title="账号" note="姓名、头像和公司信息来自飞书。">
            <Card className="p-5">
              <div className="flex items-center gap-3">
                <AccountAvatar account={a} size="lg" />
                <div className="min-w-0">
                  <div className="truncate text-body font-medium">{a.name}</div>
                  <div className="truncate text-caption text-fg-3">{[a.company, a.region_label, a.user_id && `ID ${a.user_id}`].filter(Boolean).join(' · ') || '还没有登录'}</div>
                </div>
              </div>
              <Field label="备注名（可选）" hint="仅在控制台中显示，留空时使用飞书姓名。" className="mt-4">
                <Input value={s.remark} maxLength={40} onChange={(e) => set('remark', e.target.value)} placeholder="例如：工作号" />
              </Field>
              <div className="mt-2 border-t border-line-1">
                <SwitchRow title="随控制台自动启动" hint="运行 lark web 时自动开始接收消息。" checked={s.autostart} onChange={(v) => set('autostart', v)} />
              </div>
            </Card>
          </Section>

          <Section id="agent" title="Agent" note="选择处理消息的 Agent。保存后立即生效，无需重启。">
            <Card className="flex flex-col gap-5 p-5">
              <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
                {(meta?.backends ?? []).map((b) => {
                  const rt = runtimes.find((r) => r.id === b.id)
                  return (
                    <button
                      key={b.id}
                      type="button"
                      disabled={!b.installed}
                      onClick={() => set('agent_backend', b.id)}
                      className={cn(
                        'press rounded-sm p-3 text-left ring-1 ring-inset disabled:opacity-50',
                        s.agent_backend === b.id ? 'bg-accent-soft ring-accent' : 'bg-fill-1 ring-line-1 hover:bg-fill-2',
                      )}
                    >
                      <div className="truncate text-small font-medium">{b.id === 'none' ? '不接入 Agent' : b.label}</div>
                      <div className="truncate text-caption text-fg-3">{b.id === 'none' ? '仅接收并保存消息' : !b.installed ? '未在 PATH 中找到' : rt?.version || '已安装'}</div>
                    </button>
                  )
                })}
              </div>
              <Field label="模型（可选）" hint="点击「获取」拉取当前后端可用模型，也可手动输入。">
                <ModelPicker
                  backend={s.agent_backend}
                  installed={Boolean(meta?.backends.find((b) => b.id === s.agent_backend)?.installed)}
                  value={s.agent_model}
                  onChange={(v) => set('agent_model', v)}
                />
              </Field>
              <div className="grid gap-4 sm:grid-cols-2">
                <Field label="单次超时（可选）" hint="超过这个时间还没处理完，就结束这次处理。留空表示不限。">
                  <div className="relative">
                    <Input type="number" min={0} max={86400} value={s.agent_timeout || ''} onChange={(e) => set('agent_timeout', parseInt(e.target.value, 10) || 0)} placeholder="不限" className="pr-8" />
                    <span className="absolute top-1/2 right-3 -translate-y-1/2 text-caption text-fg-3">秒</span>
                  </div>
                </Field>
                <Field label="Agent 卡住提醒阈值" hint="单个任务执行超过此时长时，概览页会标红提示「可能已卡住」（30–7200 秒，默认 180 秒）。">
                  <div className="relative">
                    <Input
                      type="number"
                      min={30}
                      max={7200}
                      value={s.stuck_threshold_seconds || ''}
                      onChange={(e) => {
                        const n = parseInt(e.target.value, 10)
                        set('stuck_threshold_seconds', Number.isNaN(n) ? 0 : n)
                      }}
                      onBlur={() => set('stuck_threshold_seconds', clamp(s.stuck_threshold_seconds, 30, 7200, 180))}
                      placeholder="180"
                      className="pr-8"
                    />
                    <span className="absolute top-1/2 right-3 -translate-y-1/2 text-caption text-fg-3">秒</span>
                  </div>
                </Field>
              </div>
              <Field label="工作目录（可选）" hint="Agent 在此目录下运行，可读写其中的文件。">
                <Input value={s.workdir} onChange={(e) => set('workdir', e.target.value)} placeholder="留空用控制台所在目录" className="font-mono text-small" />
              </Field>
              <Field label="允许访问目录（可选）" hint="通过提示词限制 Agent 仅能读写这些目录（软隔离，不影响 lark send 和 MCP 调用）。留空表示不额外限制。">
                <DirListInput value={s.allowed_dirs ?? []} onChange={(v) => set('allowed_dirs', v)} />
              </Field>
              <Field
                label="系统提示词（可选）"
                hint="留空将使用内置默认规则；点击上方岗位模板可快速填入通用工作流提示词（含 <待补充：...> 占位项）。"
              >
                <div className="flex flex-wrap items-center gap-1.5 pb-0.5">
                  <span className="text-caption text-fg-3">岗位预设模板：</span>
                  {PROMPT_PRESETS.map((p) => (
                    <button
                      key={p.id}
                      type="button"
                      onClick={() => applyPreset(p)}
                      title={p.summary}
                      className="press h-7 rounded-full bg-fill-2 px-2.5 text-caption font-medium text-fg-2 ring-1 ring-line-1 ring-inset hover:bg-fill-3 hover:text-fg-1"
                    >
                      {p.label}
                    </button>
                  ))}
                </div>
                <Textarea
                  value={s.system_prompt}
                  onChange={(e) => set('system_prompt', e.target.value)}
                  placeholder="留空用内置默认"
                  className="min-h-32"
                />
              </Field>
              <div>
                <div className="mb-1.5 text-small font-medium">上下文边界</div>
                <Seg
                  value={s.context_scope}
                  onChange={(v) => set('context_scope', v)}
                  options={[{ value: 'anchor', label: '会话 + 话题' }, { value: 'chat', label: '会话' }, { value: 'global', label: '全局共享' }]}
                />
                <p className="mt-1.5 text-caption text-fg-3">决定哪些消息共用同一个 Agent 上下文。</p>
              </div>
              <p className="rounded-sm bg-warning-soft px-3 py-2 text-caption text-warning">
                Claude Code、Codex 和 Antigravity 都以免确认模式运行，可在本机执行任意命令，请只对信任的会话开启。
              </p>
            </Card>
          </Section>

          <Section id="reply" title="回复方式" note="设置需要处理的消息范围，以及回复的发送位置。">
            <Card className="px-5 py-2">
              <div className="divide-y divide-line-1">
                <SwitchRow title="处理私聊消息" checked={s.triggers.dm_enabled} onChange={(v) => trig('dm_enabled', v)} />
                <SwitchRow
                  title="处理「和自己的会话」"
                  hint="开启后，发给自己的消息也会交给 Agent 处理，可以在手机上发送指令。"
                  checked={s.triggers.self_chat_enabled}
                  onChange={(v) => trig('self_chat_enabled', v)}
                />
                <SwitchRow title="群聊中只处理 @我 的消息" checked={s.triggers.group_at_only} onChange={(v) => trig('group_at_only', v)} />
                <SwitchRow title="处理后标记已读" hint="同步清除手机端的未读角标。" checked={s.mark_read} onChange={(v) => set('mark_read', v)} />
                <SwitchRow
                  title="收到消息先点个 👌"
                  hint="交给 Agent 处理的消息会先加一个 OK 表情。对方会看到这条消息已读，撤掉表情也不会恢复成未读。"
                  checked={s.ack_reaction}
                  onChange={(v) => set('ack_reaction', v)}
                />
                <div className="py-3">
                  <Field label="回复署名（可选）" hint="加在 Agent 发出的每条消息末尾。你自己发的消息不加。">
                    <Input value={s.reply_signature} maxLength={100} onChange={(e) => set('reply_signature', e.target.value)} placeholder="例如：—— 🤖 数字分身" />
                  </Field>
                </div>
                <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-3">
                  <div className="min-w-0">
                    <div className="text-body font-medium">话题内的消息</div>
                    <div className="text-caption text-fg-3">回复到该话题，或发送到主会话。</div>
                  </div>
                  <Seg
                    value={s.reply_in_topic ? 'in' : 'out'}
                    onChange={(v) => set('reply_in_topic', v === 'in')}
                    options={[{ value: 'in', label: '话题内' }, { value: 'out', label: '主会话' }]}
                  />
                </div>
                <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-3">
                  <div className="min-w-0">
                    <div className="text-body font-medium">主会话的消息</div>
                    <div className="text-caption text-fg-3">私聊不支持话题，选择「开话题回复」时按引用回复。</div>
                  </div>
                  <Seg
                    value={s.reply_mode}
                    onChange={(v) => set('reply_mode', v)}
                    options={[{ value: 'direct', label: '直接发送' }, { value: 'quote', label: '引用回复' }, { value: 'thread', label: '开话题回复' }]}
                  />
                </div>
              </div>
            </Card>
          </Section>

          <Section id="guard" title="协作与风控" note="控制连续消息合并、本人人工接管与草稿审核，以及防止多个 AI 机器人无限互聊。">
            <Card className="px-5 py-2">
              <div className="divide-y divide-line-1">
                <div className="py-3.5">
                  <div className="mb-2">
                    <div className="text-body font-medium">消息合并处理</div>
                    <div className="text-caption text-fg-3">同一人短时间内连发多条消息时，合并为一条上下文交给 Agent，避免拆碎回复。</div>
                  </div>
                  <div className="grid gap-4 sm:grid-cols-2">
                    <Field label="合并等待时长" hint="0 表示关闭，默认 5 秒（0–60 秒）。">
                      <div className="relative">
                        <Input
                          type="number"
                          min={0}
                          max={60}
                          value={s.coalesce_seconds}
                          onChange={(e) => {
                            const n = parseInt(e.target.value, 10)
                            set('coalesce_seconds', Number.isNaN(n) ? 0 : Math.max(0, Math.min(60, n)))
                          }}
                          className="pr-8"
                        />
                        <span className="absolute top-1/2 right-3 -translate-y-1/2 text-caption text-fg-3">秒</span>
                      </div>
                    </Field>
                    <Field label="最长合并等待" hint="持续有新消息时最多等多久开始处理，默认 20 秒（0–300 秒）。">
                      <div className="relative">
                        <Input
                          type="number"
                          min={0}
                          max={300}
                          value={s.coalesce_max_seconds}
                          onChange={(e) => {
                            const n = parseInt(e.target.value, 10)
                            set('coalesce_max_seconds', Number.isNaN(n) ? 0 : Math.max(0, Math.min(300, n)))
                          }}
                          className="pr-8"
                        />
                        <span className="absolute top-1/2 right-3 -translate-y-1/2 text-caption text-fg-3">秒</span>
                      </div>
                    </Field>
                  </div>
                </div>

                <div className="flex flex-col gap-3 py-3.5">
                  <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
                    <div className="min-w-0">
                      <div className="text-body font-medium">人工接管策略</div>
                      <div className="text-caption text-fg-3">
                        {s.takeover_mode === 'auto'
                          ? '全自动：始终由 Agent 自动处理并直接发送回复。'
                          : s.takeover_mode === 'assist'
                            ? '辅助草稿：Agent 生成的回复先保存为草稿，经你在控制台确认后再发出。'
                            : '人工优先：检测到你本人在会话中手动发言时，自动暂停该会话的 AI 回复。'}
                      </div>
                    </div>
                    <Seg
                      value={s.takeover_mode}
                      onChange={(v) => set('takeover_mode', v)}
                      options={[
                        { value: 'auto', label: '全自动' },
                        { value: 'human_first', label: '人工优先' },
                        { value: 'assist', label: '辅助草稿' },
                      ]}
                    />
                  </div>
                  <div className="grid gap-4 sm:grid-cols-2">
                    <Field label="人工介入后暂停自动回复时长" hint="本人在某会话手动回复后暂停 AI 的分钟数（0–1440 分钟，默认 10 分钟）。">
                      <div className="relative">
                        <Input
                          type="number"
                          min={0}
                          max={1440}
                          value={s.takeover_pause_minutes}
                          onChange={(e) => {
                            const n = parseInt(e.target.value, 10)
                            set('takeover_pause_minutes', Number.isNaN(n) ? 0 : Math.max(0, Math.min(1440, n)))
                          }}
                          className="pr-10"
                        />
                        <span className="absolute top-1/2 right-3 -translate-y-1/2 text-caption text-fg-3">分钟</span>
                      </div>
                    </Field>
                  </div>
                </div>

                <SwitchRow
                  title="回复前检查本人是否已介入"
                  hint="Agent 准备发送回复前，若发现你刚才已经手动回复了该会话，则自动取消发送避免冲突。"
                  checked={s.pre_reply_human_check}
                  onChange={(v) => set('pre_reply_human_check', v)}
                />

                <div className="py-1">
                  <SwitchRow
                    title="防 AI 互相无限回复"
                    hint="识别对方机器人或数字分身的高频往返消息，达到阈值后自动冷却熔断。"
                    checked={s.anti_loop_enabled}
                    onChange={(v) => set('anti_loop_enabled', v)}
                  />
                  {s.anti_loop_enabled && (
                    <div className="flex flex-col gap-4 pt-1 pb-3">
                      <div className="grid gap-4 sm:grid-cols-2">
                        <Field label="单对话最大连续回合" hint="连续往返超过该次数触发冷却（1–20，默认 3）。">
                          <div className="relative">
                            <Input
                              type="number"
                              min={1}
                              max={20}
                              value={s.anti_loop_max_turns || ''}
                              onChange={(e) => {
                                const n = parseInt(e.target.value, 10)
                                set('anti_loop_max_turns', Number.isNaN(n) ? 0 : n)
                              }}
                              onBlur={() => set('anti_loop_max_turns', clamp(s.anti_loop_max_turns, 1, 20, 3))}
                              className="pr-8"
                            />
                            <span className="absolute top-1/2 right-3 -translate-y-1/2 text-caption text-fg-3">轮</span>
                          </div>
                        </Field>
                        <Field label="统计时间窗口" hint="在此窗口内累计 AI 互聊次数（30–3600 秒，默认 300）。">
                          <div className="relative">
                            <Input
                              type="number"
                              min={30}
                              max={3600}
                              value={s.anti_loop_window_seconds || ''}
                              onChange={(e) => {
                                const n = parseInt(e.target.value, 10)
                                set('anti_loop_window_seconds', Number.isNaN(n) ? 0 : n)
                              }}
                              onBlur={() => set('anti_loop_window_seconds', clamp(s.anti_loop_window_seconds, 30, 3600, 300))}
                              className="pr-8"
                            />
                            <span className="absolute top-1/2 right-3 -translate-y-1/2 text-caption text-fg-3">秒</span>
                          </div>
                        </Field>
                        <Field label="熔断冷却时长" hint="触发保护后暂停自动回复的时长（30–86400 秒，默认 600）。">
                          <div className="relative">
                            <Input
                              type="number"
                              min={30}
                              max={86400}
                              value={s.anti_loop_cooldown_seconds || ''}
                              onChange={(e) => {
                                const n = parseInt(e.target.value, 10)
                                set('anti_loop_cooldown_seconds', Number.isNaN(n) ? 0 : n)
                              }}
                              onBlur={() => set('anti_loop_cooldown_seconds', clamp(s.anti_loop_cooldown_seconds, 30, 86400, 600))}
                              className="pr-8"
                            />
                            <span className="absolute top-1/2 right-3 -translate-y-1/2 text-caption text-fg-3">秒</span>
                          </div>
                        </Field>
                        <Field label="单会话窗口内回复上限" hint="同一会话窗口内最多自动回复条数（2–100，默认 12）。">
                          <div className="relative">
                            <Input
                              type="number"
                              min={2}
                              max={100}
                              value={s.anti_loop_chat_max_replies || ''}
                              onChange={(e) => {
                                const n = parseInt(e.target.value, 10)
                                set('anti_loop_chat_max_replies', Number.isNaN(n) ? 0 : n)
                              }}
                              onBlur={() => set('anti_loop_chat_max_replies', clamp(s.anti_loop_chat_max_replies, 2, 100, 12))}
                              className="pr-8"
                            />
                            <span className="absolute top-1/2 right-3 -translate-y-1/2 text-caption text-fg-3">条</span>
                          </div>
                        </Field>
                      </div>
                      <div className="flex flex-col gap-1.5">
                        <span className="text-small font-medium">AI 身份识别特征词</span>
                        <TagInput
                          value={s.anti_loop_ai_markers}
                          onChange={(v) => set('anti_loop_ai_markers', v)}
                          placeholder="对方消息或署名命中任一词即判为 AI，回车添加"
                        />
                        <span className="text-caption text-fg-3">例如：数字分身、AI回复、-bot、🤖。也会自动结合你配置的回复署名进行识别。</span>
                      </div>
                    </div>
                  )}
                </div>
              </div>
            </Card>
          </Section>

          <Section id="triggers" title="触发规则" note="留空则处理所有消息，多个条件需同时满足。你发给他人的消息不会触发。">
            <Card className="flex flex-col gap-4 p-5">
              <div className="grid gap-4 sm:grid-cols-2">
                <Field label="前缀"><Input value={s.triggers.prefix} maxLength={64} onChange={(e) => trig('prefix', e.target.value)} placeholder="例如 /run" /></Field>
                <div className="flex flex-col gap-1.5">
                  <span className="text-small font-medium">关键词</span>
                  <TagInput value={s.triggers.keywords} onChange={(v) => trig('keywords', v)} placeholder="命中任一即可，回车添加" />
                </div>
              </div>
              <button type="button" className="flex items-center gap-1 self-start text-small text-fg-3 hover:text-fg-1" onClick={() => setMore(!more)}>
                <ChevronRight className={cn('size-3.5 transition-transform', more && 'rotate-90')} />
                更多条件
              </button>
              {more && (
                <div className="flex flex-col gap-4">
                  <div>
                    <div className="mb-1.5 text-small font-medium">只处理这些类型</div>
                    <div className="flex flex-wrap gap-1.5">
                      {[['p2p', '私聊'], ['group', '群聊'], ['topic_group', '话题群']].map(([v, l]) => (
                        <button key={v} type="button" onClick={() => toggleType(v!)} className={cn('press h-7 rounded-full px-3 text-small', s.triggers.chat_types.includes(v!) ? 'bg-invert text-invert-fg' : 'bg-fill-2 text-fg-2 hover:text-fg-1')}>
                          {l}
                        </button>
                      ))}
                    </div>
                  </div>
                  <div className="grid gap-4 sm:grid-cols-2">
                    {([['include_chats', '只处理这些会话 ID'], ['exclude_chats', '忽略这些会话 ID']] as const).map(([k, l]) => (
                      <div key={k} className="flex flex-col gap-1.5">
                        <span className="text-small font-medium">{l}</span>
                        <TagInput value={s.triggers[k]} onChange={(v) => trig(k, v)} />
                      </div>
                    ))}
                    {([['include_senders', '只处理这些发送者'], ['exclude_senders', '忽略这些发送者']] as const).map(([k, l]) => (
                      <div key={k} className="flex flex-col gap-1.5">
                        <span className="text-small font-medium">{l}</span>
                        <PeopleInput accountId={a.id} value={s.triggers[k]} onChange={(v) => trig(k, v)} />
                      </div>
                    ))}
                  </div>
                  {s.triggers.include_senders.length > 0 && (
                    <Field label="名单外的人触发时回复（可选）" hint="不在「只处理这些发送者」里的人触发 Agent 时，自动回这句话。留空则不回复。">
                      <Input value={s.deny_reply} maxLength={500} onChange={(e) => set('deny_reply', e.target.value)} placeholder="例如：抱歉，这个助手只为部分同事服务。" />
                    </Field>
                  )}
                  <p className="text-caption text-fg-3">单个会话的开关位于聊天记录页右上角，与此处名单同步。</p>
                </div>
              )}
            </Card>
          </Section>

          <Section id="memory" title="长期记忆" note="Agent 用 lark memory 记下长期有用的信息，比如人物、偏好和约定。所有会话共用，最多 2000 字。">
            <Card className="px-5 py-2">
              <div className="divide-y divide-line-1">
                <SwitchRow
                  title="开启长期记忆"
                  hint="开启后，交给 Agent 的消息会带上记忆。"
                  checked={s.memory_enabled}
                  onChange={(v) => set('memory_enabled', v)}
                />
                {s.memory_enabled && (
                  <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-3">
                    <div className="min-w-0 flex-1">
                      <div className="text-body font-medium">每日回顾</div>
                      <div className="text-caption text-fg-3">到点后把最近 24 小时的聊天（最多 500 条）交给 Agent 整理记忆，聊天内容会发给模型。账号没在运行时跳过。留空则不回顾。</div>
                    </div>
                    <Input type="time" value={s.memory_review_at} onChange={(e) => set('memory_review_at', e.target.value)} className="w-32" />
                  </div>
                )}
                <div className="py-3">
                  <Link to={`/a/${enc(a.id)}/memory`} className="inline-flex items-center gap-1 text-small text-fg-3 no-underline hover:text-fg-1">
                    查看和修改记忆 <ArrowRight className="size-3.5" />
                  </Link>
                </div>
              </div>
            </Card>
          </Section>

          <Section id="reports" title="工作日报" note="定时汇总聊天记录、待办完成情况与本地 Git 提交，自动生成日报和周报草稿。">
            <Card className="px-5 py-2">
              <div className="divide-y divide-line-1">
                <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-3">
                  <div className="min-w-0 flex-1">
                    <div className="text-body font-medium">每日日报时间</div>
                    <div className="text-caption text-fg-3">账号运行时到点自动生成今日日报，留空则不自动生成。</div>
                  </div>
                  <Input type="time" value={s.daily_report_at} onChange={(e) => set('daily_report_at', e.target.value)} className="w-32" />
                </div>

                <div className="flex flex-col gap-3 py-3">
                  <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
                    <div className="min-w-0">
                      <div className="text-body font-medium">每周周报星期</div>
                      <div className="text-caption text-fg-3">选择每周自动生成周报的日期。</div>
                    </div>
                    <Seg
                      value={String(s.weekly_report_day)}
                      onChange={(v) => set('weekly_report_day', parseInt(v, 10) || 0)}
                      options={WEEKDAYS}
                    />
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
                    <div className="min-w-0 flex-1">
                      <div className="text-body font-medium">每周周报时间</div>
                      <div className="text-caption text-fg-3">在上面选定的星期几到点自动生成周报，留空则不自动生成。</div>
                    </div>
                    <Input type="time" value={s.weekly_report_at} onChange={(e) => set('weekly_report_at', e.target.value)} className="w-32" />
                  </div>
                </div>

                <SwitchRow
                  title="生成完成后发消息提醒自己"
                  hint="自动生成日报或周报后，发一条摘要到「和自己的会话」，方便你在手机或控制台审阅后发送。"
                  checked={s.report_send_self}
                  onChange={(v) => set('report_send_self', v)}
                />

                <div className="py-3.5">
                  <Field
                    label="关联 Git 仓库目录（可选）"
                    hint="生成日报/周报时自动扫描这些本地仓库近期的提交记录作为工作依据（仅读取 git log）。"
                  >
                    <DirListInput
                      value={s.report_git_repos ?? []}
                      onChange={(v) => set('report_git_repos', v)}
                      placeholder="输入本地 Git 仓库目录路径，回车或点添加"
                    />
                  </Field>
                </div>

                <div className="py-3">
                  <Link to={`/a/${enc(a.id)}/reports`} className="inline-flex items-center gap-1 text-small text-fg-3 no-underline hover:text-fg-1">
                    查看和生成工作日报 <ArrowRight className="size-3.5" />
                  </Link>
                </div>
              </div>
            </Card>
          </Section>

          <Section id="files" title="文件与缓存" note="控制消息附件的自动下载、安全解析与本地媒体缓存清理。">
            <Card className="px-5 py-2">
              <div className="divide-y divide-line-1">
                <SwitchRow
                  title="自动下载并解析消息文件与压缩包"
                  hint="自动下载收到的消息附件，并安全解压与提取文本供 Agent 阅读（支持 txt、log、csv、zip、tar、docx、xlsx、xls、pdf；图片仍会保持自动下载）。"
                  checked={s.file_auto_download}
                  onChange={(v) => set('file_auto_download', v)}
                />

                <div className="grid gap-4 py-3.5 sm:grid-cols-2">
                  <Field label="单文件下载上限" hint="超过此大小的附件不会自动下载（1–500 MB，默认 100 MB）。">
                    <div className="relative">
                      <Input
                        type="number"
                        min={1}
                        max={500}
                        value={s.file_max_mb || ''}
                        onChange={(e) => {
                          const n = parseInt(e.target.value, 10)
                          set('file_max_mb', Number.isNaN(n) ? 0 : n)
                        }}
                        onBlur={() => set('file_max_mb', clamp(s.file_max_mb, 1, 500, 100))}
                        placeholder="100"
                        className="pr-10"
                      />
                      <span className="absolute top-1/2 right-3 -translate-y-1/2 text-caption text-fg-3">MB</span>
                    </div>
                  </Field>
                  <Field label="媒体与附件自动清理" hint="每 6 小时自动清理过期缓存；填 0 表示不自动清理">
                    <div className="relative">
                      <Input
                        type="number"
                        min={0}
                        max={365}
                        value={s.media_retention_days}
                        onChange={(e) => {
                          const n = parseInt(e.target.value, 10)
                          set('media_retention_days', Number.isNaN(n) ? 0 : Math.max(0, Math.min(365, n)))
                        }}
                        className="pr-8"
                      />
                      <span className="absolute top-1/2 right-3 -translate-y-1/2 text-caption text-fg-3">天</span>
                    </div>
                  </Field>
                </div>

                <div className="py-3.5">
                  <div className="flex flex-wrap items-center justify-between gap-3 rounded-md bg-fill-1 p-3.5 ring-1 ring-line-1 ring-inset">
                    <div className="flex min-w-0 items-center gap-3">
                      <div className="grid size-8 shrink-0 place-items-center rounded-sm bg-fill-2 text-fg-2">
                        <HardDrive className="size-4" />
                      </div>
                      <div className="min-w-0">
                        <div className="flex items-center gap-1.5">
                          <span className="text-small font-medium text-fg-1">本地缓存占用</span>
                          <button
                            type="button"
                            aria-label="刷新缓存占用"
                            title="刷新缓存占用"
                            disabled={usageLoading || cleaning}
                            onClick={() => void loadUsage()}
                            className="press grid size-6 place-items-center rounded-full text-fg-3 hover:bg-fill-2 hover:text-fg-1 disabled:opacity-40"
                          >
                            <RefreshCw className={cn('size-3.5', usageLoading && 'animate-spin')} />
                          </button>
                        </div>
                        <div className="tabular text-caption text-fg-3">
                          {usage ? `${fmtBytes(usage.bytes)} · ${usage.files} 个文件` : usageLoading ? '统计中…' : '暂未获取到缓存统计'}
                        </div>
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      <Button
                        size="sm"
                        variant="secondary"
                        disabled={cleaning}
                        title={saved.media_retention_days > 0 ? `清理超过 ${saved.media_retention_days} 天的本地缓存` : '当前已保存保留天数为 0'}
                        onClick={() => void cleanupMedia(false)}
                      >
                        清理过期缓存
                      </Button>
                      <Button
                        size="sm"
                        variant="danger"
                        disabled={cleaning}
                        onClick={() => setClearingAll(true)}
                      >
                        清空全部缓存
                      </Button>
                    </div>
                  </div>
                </div>
              </div>
            </Card>
          </Section>

          <Section id="danger" title="危险操作">
            <Card className="flex flex-wrap items-center gap-3 p-5">
              <div className="min-w-0 flex-1">
                <div className="text-body font-medium">删除这个账号</div>
                <div className="text-caption text-fg-3">{deleteHint(a)}</div>
              </div>
              <Button variant="danger" onClick={() => setRemoving(true)}><Trash2 />删除</Button>
            </Card>
          </Section>

          {dirty && (
            <div className="sticky bottom-4 z-10 flex justify-center">
              <div className="glass-panel pop-in flex items-center gap-3 rounded-full py-1.5 pr-1.5 pl-4">
                <span className="text-small text-fg-2">有未保存的改动</span>
                <Button size="sm" variant="ghost" onClick={() => setS(saved)}>放弃</Button>
                <Button size="sm" variant="primary" type="submit" disabled={saving}>保存</Button>
              </div>
            </div>
          )}
        </form>
      </div>
      <Confirm
        open={pendingPreset !== null}
        onClose={() => setPendingPreset(null)}
        title={`套用「${pendingPreset?.label ?? ''}」模板？`}
        body="当前系统提示词已有内容，套用模板会覆盖现有文本（点击下方「保存」前可随时放弃改动）。"
        ok="覆盖填入"
        onOk={() => {
          if (pendingPreset) {
            set('system_prompt', pendingPreset.prompt)
            toast(`已填入「${pendingPreset.label}」模板，可按需补充占位信息后保存`)
          }
          setPendingPreset(null)
        }}
      />
      <Confirm
        open={clearingAll}
        onClose={() => setClearingAll(false)}
        title="清空全部缓存？"
        body="将永久删除该账号本地缓存的所有图片、消息附件及解压解析文件，不会影响聊天记录数据库和飞书云端文件。"
        ok="清空全部缓存"
        onOk={() => {
          setClearingAll(false)
          void cleanupMedia(true)
        }}
      />
      <Confirm
        open={removing}
        onClose={() => setRemoving(false)}
        title={`删除「${a.name}」?`}
        body={deleteHint(a)}
        ok="删除"
        onOk={() => {
          setRemoving(false)
          void attempt(async () => {
            await api('DELETE', `/accounts/${enc(a.id)}`)
            await refresh()
            navigate('/console')
          })
        }}
      />
    </div>
  )
}
