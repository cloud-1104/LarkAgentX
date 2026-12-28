"""长期记忆(分层隔离): 个人记忆、群聊记忆、项目记忆。

目录布局(每个账号独立):
  memory.md                        -> 个人记忆(沿用旧版路径,完全兼容)
  memory/chats/<chat_id>.md        -> 群聊/会话记忆(仅在对应会话注入,杜绝串群)
  memory/projects/<project_id>.md  -> 项目记忆(仅在绑定了该项目的会话注入)
  memory/projects.json             -> 项目定义与会话绑定表

每份记忆用 § 分隔,单份有独立字数上限;写入全程加 FileLock 并原子替换。
"""
import json
import os
import re
import secrets
from pathlib import Path

from . import accounts
from .locks import FileLock

MEMORY_LIMIT = 2000
SCOPE_LIMITS = {
    'personal': 2000,
    'chat': 1500,
    'project': 2000,
}
SEPARATOR = '\n§\n'
_SAFE_TARGET = re.compile(r'^[A-Za-z0-9_-]{1,64}$')


class MemoryEditError(Exception):
    pass


def _validate_scope(scope: str, target: str = '') -> tuple:
    scope = (scope or 'personal').strip().lower()
    if scope not in SCOPE_LIMITS:
        raise MemoryEditError(f'未知记忆分类: {scope}（支持 personal / chat / project）')
    target = str(target or '').strip()
    if scope == 'personal':
        return 'personal', ''
    if not target or not _SAFE_TARGET.match(target):
        label = '会话 ID' if scope == 'chat' else '项目 ID'
        raise MemoryEditError(f'需要合法的{label}（仅允许字母/数字/_/-）')
    return scope, target


def _memory_dir(account_id: str = None) -> Path:
    return accounts.home_of(account_id) / 'memory'


def _projects_meta_path(account_id: str = None) -> Path:
    return _memory_dir(account_id) / 'projects.json'


def path_of(account_id: str = None, scope: str = 'personal', target: str = '') -> Path:
    scope, target = _validate_scope(scope, target)
    if scope == 'personal':
        return accounts.home_of(account_id) / 'memory.md'
    if scope == 'chat':
        return _memory_dir(account_id) / 'chats' / f'{target}.md'
    return _memory_dir(account_id) / 'projects' / f'{target}.md'


def limit_of(scope: str = 'personal') -> int:
    return SCOPE_LIMITS.get((scope or 'personal').strip().lower(), MEMORY_LIMIT)


def entries(account_id: str = None, scope: str = 'personal', target: str = '') -> list:
    p = path_of(account_id, scope, target)
    if not p.exists():
        return []
    text = p.read_text(encoding='utf-8')
    return [e.strip() for e in text.split('§') if e.strip()]


def used(items: list) -> int:
    return sum(len(e) for e in items)


def _write(account_id: str, items: list, scope: str = 'personal', target: str = ''):
    p = path_of(account_id, scope, target)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.md.tmp')
    tmp.write_text(SEPARATOR.join(items) + ('\n' if items else ''), encoding='utf-8')
    os.replace(tmp, p)


def _change(account_id: str, fn, scope: str = 'personal', target: str = ''):
    """加锁读-改-写,多个会话同时改也不会互相覆盖。fn 收到当前条目,返回新条目。"""
    scope, target = _validate_scope(scope, target)
    p = path_of(account_id, scope, target)
    p.parent.mkdir(parents=True, exist_ok=True)
    lim = limit_of(scope)
    with FileLock(p.with_suffix('.lock')):
        cur = entries(account_id, scope, target)
        items = fn(cur)
        if used(items) > lim:
            raise MemoryEditError(
                f'该分类记忆已用 {used(cur)}/{lim} 字,改完会超出上限。'
                f'先用 lark memory rm 删掉过时的条目,或用 lark memory edit 合并精简,再重试。'
            )
        _write(account_id, items, scope, target)
        return items


def _clean(text: str) -> str:
    text = ' '.join((text or '').replace('§', ' ').split())
    if not text:
        raise MemoryEditError('内容不能为空')
    return text


def _index(items: list, n: int) -> int:
    if not 1 <= n <= len(items):
        raise MemoryEditError(f'没有第 {n} 条(共 {len(items)} 条)')
    return n - 1


def add(account_id: str, text: str, scope: str = 'personal', target: str = '') -> list:
    text = _clean(text)

    def fn(items):
        if text in items:
            raise MemoryEditError('已经有这一条了')
        return items + [text]
    return _change(account_id, fn, scope, target)


def edit(account_id: str, n: int, text: str, scope: str = 'personal', target: str = '') -> list:
    text = _clean(text)

    def fn(items):
        items = list(items)
        items[_index(items, n)] = text
        return items
    return _change(account_id, fn, scope, target)


def remove(account_id: str, n: int, scope: str = 'personal', target: str = '') -> list:
    def fn(items):
        items = list(items)
        items.pop(_index(items, n))
        return items
    return _change(account_id, fn, scope, target)


def usage_text(items: list, scope: str = 'personal') -> str:
    return f'已用 {used(items)}/{limit_of(scope)} 字'


# ---------- 项目记忆元数据与会话绑定 ----------
def _read_projects_raw(account_id: str) -> dict:
    p = _projects_meta_path(account_id)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
        return data.get('projects') or {} if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_projects_raw(account_id: str, projects: dict):
    p = _projects_meta_path(account_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.json.tmp')
    tmp.write_text(json.dumps({'projects': projects}, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, p)


def list_projects(account_id: str) -> list:
    raw = _read_projects_raw(account_id)
    out = []
    for pid, info in raw.items():
        if not _SAFE_TARGET.match(str(pid)):
            continue
        items = entries(account_id, 'project', pid)
        out.append({
            'id': pid,
            'name': str((info or {}).get('name') or pid),
            'description': str((info or {}).get('description') or ''),
            'chats': [str(c) for c in ((info or {}).get('chats') or []) if str(c).strip()],
            'count': len(items),
            'used': used(items),
            'limit': limit_of('project'),
        })
    out.sort(key=lambda x: x['name'])
    return out


def create_project(account_id: str, name: str, description: str = '', chats: list = None, project_id: str = '') -> dict:
    name = (name or '').strip()[:60]
    if not name:
        raise MemoryEditError('项目名称不能为空')
    p = _projects_meta_path(account_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(p.with_suffix('.lock')):
        projects = _read_projects_raw(account_id)
        if project_id:
            if not _SAFE_TARGET.match(project_id):
                raise MemoryEditError('项目 ID 仅允许字母/数字/_/-')
            pid = project_id
            if pid in projects:
                raise MemoryEditError(f'项目 ID 已存在: {pid}')
        else:
            slug = re.sub(r'[^A-Za-z0-9_-]+', '-', name.lower()).strip('-')[:24]
            pid = slug if (slug and slug not in projects) else f'p_{secrets.token_hex(3)}'
            while pid in projects:
                pid = f'p_{secrets.token_hex(3)}'
        clean_chats = list(dict.fromkeys(str(c).strip() for c in (chats or []) if str(c).strip()))
        projects[pid] = {'name': name, 'description': (description or '').strip()[:300], 'chats': clean_chats}
        _write_projects_raw(account_id, projects)
    return next(x for x in list_projects(account_id) if x['id'] == pid)


def update_project(account_id: str, project_id: str, name: str = None, description: str = None, chats: list = None) -> dict:
    _, pid = _validate_scope('project', project_id)
    p = _projects_meta_path(account_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(p.with_suffix('.lock')):
        projects = _read_projects_raw(account_id)
        if pid not in projects:
            raise MemoryEditError(f'项目不存在: {pid}')
        cur = dict(projects[pid] or {})
        if name is not None:
            nm = name.strip()[:60]
            if not nm:
                raise MemoryEditError('项目名称不能为空')
            cur['name'] = nm
        if description is not None:
            cur['description'] = description.strip()[:300]
        if chats is not None:
            cur['chats'] = list(dict.fromkeys(str(c).strip() for c in chats if str(c).strip()))
        projects[pid] = cur
        _write_projects_raw(account_id, projects)
    return next(x for x in list_projects(account_id) if x['id'] == pid)


def delete_project(account_id: str, project_id: str) -> bool:
    _, pid = _validate_scope('project', project_id)
    p = _projects_meta_path(account_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(p.with_suffix('.lock')):
        projects = _read_projects_raw(account_id)
        if pid not in projects:
            return False
        projects.pop(pid, None)
        _write_projects_raw(account_id, projects)
    path_of(account_id, 'project', pid).unlink(missing_ok=True)
    return True


def projects_for_chat(account_id: str, chat_id: str) -> list:
    cid = str(chat_id or '').strip()
    if not cid:
        return []
    return [pr for pr in list_projects(account_id) if cid in pr['chats']]


def set_chat_projects(account_id: str, chat_id: str, project_ids: list) -> list:
    """设置某个会话关联的项目列表。"""
    cid = str(chat_id or '').strip()
    if not cid:
        raise MemoryEditError('会话 ID 不能为空')
    wanted = set(str(x).strip() for x in (project_ids or []) if str(x).strip())
    p = _projects_meta_path(account_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(p.with_suffix('.lock')):
        projects = _read_projects_raw(account_id)
        for pid, info in projects.items():
            cur_chats = [str(c) for c in ((info or {}).get('chats') or []) if str(c) != cid]
            if pid in wanted:
                cur_chats.append(cid)
            projects[pid] = {**(info or {}), 'chats': cur_chats}
        _write_projects_raw(account_id, projects)
    return projects_for_chat(account_id, cid)


def list_chat_memories(account_id: str) -> list:
    """列出已有群聊记忆的会话清单及字数统计。"""
    d = _memory_dir(account_id) / 'chats'
    if not d.is_dir():
        return []
    out = []
    for f in sorted(d.glob('*.md')):
        cid = f.stem
        if not _SAFE_TARGET.match(cid):
            continue
        items = entries(account_id, 'chat', cid)
        if not items:
            continue
        out.append({'chat_id': cid, 'count': len(items), 'used': used(items), 'limit': limit_of('chat')})
    return out


# ---------- 每日回顾 & 简报 ----------
REVIEW_MAX_MESSAGES = 500
REVIEW_MAX_CHARS = 220
REVIEW_PROMPT = (
    '现在是每日回顾: 下面是最近 24 小时的聊天记录(每段标题标注了会话名和 chat_id)。\n'
    '请完成以下三项整理工作(不要给任何人发飞书消息):\n'
    '1. 整理分层长期记忆(严禁把某个群的内部细节写进个人记忆造成串群):\n'
    '   - 个人记忆(本人偏好/角色/跨会话通用信息): lark memory add "内容"{acct}\n'
    '   - 群聊记忆(仅属于某会话的约定/上下文): lark memory add --scope chat --chat <chat_id> "内容"{acct}\n'
    '   - 项目记忆(属于已绑定项目的背景/规范/里程碑): lark memory add --scope project --project <project_id> "内容"{acct}\n'
    '   - 过时或重复的条目用 lark memory rm / edit 清理精简。\n'
    '2. 提取新增的明确待办(别人交代的任务、自己做出的承诺、需要跟进的阻塞项): '
    '用 lark todo add "待办标题" --role assigned_to_me|my_commitment|follow_up --priority high|medium|low --due "截止说明" --chat <chat_id> --pending{acct} 记下。\n'
    '3. 生成今日工作简报与重要事项提取: '
    '请在最终回复中输出一个合法的 JSON 代码块，用 <daily_briefing>...</daily_briefing> 包裹，结构如下:\n'
    '<daily_briefing>\n'
    '{{\n'
    '  "summary": "2-4 句话概括今天的主要沟通与进展，基于事实不编造",\n'
    '  "important_items": [\n'
    '    {{"level": "high|medium|low", "chat": "会话名", "chat_id": "会话ID", "title": "事项标题", "detail": "简要说明"}}\n'
    '  ],\n'
    '  "followups": [\n'
    '    {{"who": "相关人", "chat": "会话名", "chat_id": "会话ID", "content": "待跟进或待回复事项"}}\n'
    '  ]\n'
    '}}\n'
    '</daily_briefing>\n'
    '完成后直接结束。'
)


def review_transcript(storage, since_ts: int, my_user_id: str = '') -> str:
    """每日回顾要读的聊天记录:最多 REVIEW_MAX_MESSAGES 条,每条最多 REVIEW_MAX_CHARS 字。"""
    lines, cur_chat = [], None
    for m in storage.messages_since(since_ts, REVIEW_MAX_MESSAGES):
        name = m.chat_name or storage.get_chat_name(m.chat_id) or m.chat_id
        header = f'{name} (chat_id={m.chat_id})'
        if header != cur_chat:
            cur_chat = header
            lines.append(f'## {header}')
        who = '我' if my_user_id and str(m.sender_id) == str(my_user_id) else (m.sender_name or m.sender_id)
        text = ' '.join((m.content or '').split())
        lines.append(f'{who}: {text[:REVIEW_MAX_CHARS]}')
    return '\n'.join(lines)


def review_memory_context(account_id: str, storage=None) -> str:
    """每日回顾专用的全量分层记忆视图(仅用于后台离线回顾会话)。"""
    lines = ['<memory scope="personal">']
    personal = entries(account_id, 'personal')
    lines += [f'{i}. {e}' for i, e in enumerate(personal, 1)] or ['(还没有个人记忆)']
    lines.append('</memory>')

    projs = list_projects(account_id)
    if projs:
        lines.append('<projects>')
        for pr in projs:
            lines.append(f'  <project id="{pr["id"]}" name="{pr["name"]}" chats="{",".join(pr["chats"])}">')
            p_items = entries(account_id, 'project', pr['id'])
            lines += [f'    {i}. {e}' for i, e in enumerate(p_items, 1)] or ['    (暂无项目记忆)']
            lines.append('  </project>')
        lines.append('</projects>')

    chat_mems = list_chat_memories(account_id)
    if chat_mems:
        lines.append('<chat_memories>')
        for cm in chat_mems[:30]:
            cid = cm['chat_id']
            cname = storage.get_chat_name(cid) if storage else ''
            lines.append(f'  <chat_memory chat_id="{cid}" name="{cname}">')
            c_items = entries(account_id, 'chat', cid)
            lines += [f'    {i}. {e}' for i, e in enumerate(c_items, 1)]
            lines.append('  </chat_memory>')
        lines.append('</chat_memories>')
    return '\n'.join(lines)


def parse_daily_briefing(text: str) -> dict:
    """从每日回顾 Agent 的输出中解析 <daily_briefing> JSON; 解析不到时安全降级为摘要。"""
    raw = (text or '').strip()
    if not raw:
        return {}
    m = re.search(r'<daily_briefing>\s*(.*?)\s*</daily_briefing>', raw, re.S)
    candidate = m.group(1).strip() if m else ''
    if candidate.startswith('```'):
        candidate = re.sub(r'^```[a-zA-Z0-9_-]*\s*|\s*```$', '', candidate, flags=re.S).strip()
    if candidate:
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                return {
                    'summary': str(data.get('summary') or '').strip(),
                    'important_items': data.get('important_items') if isinstance(data.get('important_items'), list) else [],
                    'followups': data.get('followups') if isinstance(data.get('followups'), list) else [],
                }
        except ValueError:
            pass
    # 尝试直接提取最后一个 JSON 对象
    m2 = re.search(r'\{[\s\S]*"summary"[\s\S]*\}', raw)
    if m2:
        try:
            data = json.loads(m2.group(0))
            if isinstance(data, dict):
                return {
                    'summary': str(data.get('summary') or '').strip(),
                    'important_items': data.get('important_items') if isinstance(data.get('important_items'), list) else [],
                    'followups': data.get('followups') if isinstance(data.get('followups'), list) else [],
                }
        except ValueError:
            pass
    return {'summary': raw[:2000], 'important_items': [], 'followups': []}


def prompt_block(account_id: str, chat_id: str = '') -> str:
    """附在给 agent 的消息前面的分层记忆与用法说明。
    严格隔离: 只注入个人记忆 + 当前 chat_id 的群聊记忆 + 当前 chat_id 绑定的项目记忆,杜绝串群。"""
    acct = '' if accounts.normalize(account_id) == accounts.DEFAULT_ID else f' --account {account_id}'
    p_items = entries(account_id, 'personal')
    lines = ['<memory scope="personal">']
    lines += [f'{i}. {e}' for i, e in enumerate(p_items, 1)] or ['(还没有个人记忆)']
    lines.append('</memory>')

    cid = str(chat_id or '').strip()
    bound_projects = []
    if cid:
        c_items = entries(account_id, 'chat', cid)
        lines.append(f'<memory scope="chat" chat_id="{cid}">')
        lines += [f'{i}. {e}' for i, e in enumerate(c_items, 1)] or ['(当前会话还没有专属记忆)']
        lines.append('</memory>')

        bound_projects = projects_for_chat(account_id, cid)
        for pr in bound_projects:
            pr_items = entries(account_id, 'project', pr['id'])
            lines.append(f'<memory scope="project" id="{pr["id"]}" name="{pr["name"]}">')
            lines += [f'{i}. {e}' for i, e in enumerate(pr_items, 1)] or ['(该项目还没有记忆)']
            lines.append('</memory>')

    help_parts = [
        f'以上是分层长期记忆: 个人记忆({usage_text(p_items, "personal")})跨会话共用;',
        '群聊记忆仅在当前会话生效,不会泄露给其他会话;',
    ]
    if bound_projects:
        names = '、'.join(f'{p["name"]}(id={p["id"]})' for p in bound_projects)
        help_parts.append(f'当前会话已关联项目记忆: {names}。')
    help_parts.append(
        f'记录方法: 个人用 lark memory add "内容"{acct}; '
        f'当前群聊用 lark memory add --scope chat "内容"{acct}; '
        f'项目用 lark memory add --scope project --project <项目ID> "内容"{acct}。'
        f'修改/删除支持 --scope personal|chat|project。严禁把某个群聊的隐私或内部信息写入个人记忆或透露给其他会话。'
    )
    lines.append(' '.join(help_parts))
    return '\n'.join(lines)
