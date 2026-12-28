"""自动工作日报/周报数据采集、提示词构造, 以及聊天待办自动提取。

数据源全部来自本地事实:
- 本地飞书消息库 (messages)
- 本地工作目录 / 允许目录 / 配置目录中的 Git 提交记录 (git log)
- 智能待办中心 (todos)
- 每日工作简报 (daily_briefings)
不编造未出现的数据; 工时和未明确的完成度留空供本人确认补充。
"""
import json
import os
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0


def _discover_git_repos(dirs: list, max_repos: int = 8) -> list:
    """从配置目录及一级子目录中快速发现本地 Git 仓库。"""
    repos, seen = [], set()
    for raw in (dirs or []):
        p = Path(str(raw or '').strip()).expanduser()
        if not p.is_dir():
            continue
        candidates = [p]
        if not (p / '.git').exists():
            try:
                candidates = [c for c in sorted(p.iterdir()) if c.is_dir() and not c.name.startswith('.')][:30]
            except OSError:
                candidates = []
        for c in candidates:
            if (c / '.git').exists():
                key = os.path.normcase(str(c.resolve()))
                if key not in seen:
                    seen.add(key)
                    repos.append(c.resolve())
                    if len(repos) >= max_repos:
                        return repos
    return repos


def _git_user_identity(repo: Path) -> str:
    try:
        r = subprocess.run(
            ['git', '-C', str(repo), 'config', 'user.email'],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=3, creationflags=NO_WINDOW,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
        r2 = subprocess.run(
            ['git', '-C', str(repo), 'config', 'user.name'],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=3, creationflags=NO_WINDOW,
        )
        return r2.stdout.strip() if r2.returncode == 0 else ''
    except Exception:
        return ''


def collect_git_commits(dirs: list, since_dt: datetime, until_dt: datetime = None) -> list:
    """采集时间段内的 Git 提交记录。优先按本地 git user 过滤, 若无则保留仓库内近期提交。"""
    repos = _discover_git_repos(dirs)
    since_str = since_dt.strftime('%Y-%m-%d %H:%M:%S')
    until_str = (until_dt or datetime.now()).strftime('%Y-%m-%d %H:%M:%S')
    commits = []

    def _run_log(repo: Path, author: str = '') -> list:
        cmd = [
            'git', '-C', str(repo), 'log',
            f'--since={since_str}', f'--until={until_str}',
            '--no-merges', '-n', '40',
            '--pretty=format:%h%x1f%an%x1f%ad%x1f%s',
            '--date=format:%m-%d %H:%M',
        ]
        if author:
            cmd.append(f'--author={author}')
        try:
            r = subprocess.run(
                cmd, capture_output=True, text=True, encoding='utf-8', errors='replace',
                timeout=6, creationflags=NO_WINDOW,
            )
            if r.returncode != 0:
                return []
            rows = []
            for line in (r.stdout or '').splitlines():
                parts = line.split('\x1f')
                if len(parts) == 4:
                    rows.append({
                        'repo': repo.name,
                        'hash': parts[0],
                        'author': parts[1],
                        'time': parts[2],
                        'subject': parts[3],
                    })
            return rows
        except Exception:
            return []

    for repo in repos:
        author = _git_user_identity(repo)
        found = _run_log(repo, author=author) if author else []
        if not found:
            found = _run_log(repo, author='')
        commits.extend(found)
    return commits[:120]


def period_window(kind: str, now: datetime = None) -> tuple:
    """返回 (start_dt, end_dt, period_key, title)。"""
    now = now or datetime.now()
    if kind == 'weekly':
        monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        iso_year, iso_week, _ = now.isocalendar()
        key = f'{iso_year}-W{iso_week:02d}'
        title = f'工作周报（{monday.strftime("%m-%d")} ~ {now.strftime("%m-%d")}）'
        return monday, now, key, title
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if (now - start).total_seconds() < 3600 * 2:
        # 凌晨 2 点前生成日报时往前看 24 小时
        start = now - timedelta(hours=24)
    key = now.strftime('%Y-%m-%d')
    title = f'工作日报（{key}）'
    return start, now, key, title


def collect_report_context(storage, cfg: dict, my_user_id: str = '', kind: str = 'daily', now: datetime = None) -> dict:
    """汇总聊天记录、Git 提交、待办与每日简报, 返回用于生成日报/周报的结构化数据包。"""
    start_dt, end_dt, period_key, title = period_window(kind, now)
    start_ts, end_ts = int(start_dt.timestamp()), int(end_dt.timestamp())

    # 1. 飞书消息
    limit = 600 if kind == 'daily' else 900
    msgs = storage.messages_in_range(start_ts, end_ts, limit=limit)
    chat_groups = {}
    chat_names = {}
    for m in msgs:
        cname = m.chat_name or storage.get_chat_name(m.chat_id) or m.chat_id
        chat_names[m.chat_id] = cname
        who = '我' if (m.direction == 'out' or (my_user_id and str(m.sender_id) == str(my_user_id))) else (m.sender_name or m.sender_id)
        text = ' '.join((m.content or '').split())[:180]
        if text:
            chat_groups.setdefault(m.chat_id, []).append(f'{who}: {text}')

    chat_lines = []
    chat_summary = []
    for cid, items in sorted(chat_groups.items(), key=lambda kv: len(kv[1]), reverse=True)[:25]:
        cname = chat_names.get(cid, cid)
        chat_summary.append({'chat_id': cid, 'chat_name': cname, 'count': len(items)})
        chat_lines.append(f'### {cname} (chat_id={cid}, {len(items)} 条)')
        chat_lines.extend(items[-35:])

    # 2. Git 提交
    git_dirs = []
    for raw in [cfg.get('workdir')] + list(cfg.get('allowed_dirs') or []) + list(cfg.get('report_git_repos') or []):
        if raw and str(raw).strip():
            git_dirs.append(str(raw).strip())
    commits = collect_git_commits(git_dirs, start_dt, end_dt)

    # 3. 待办状态
    all_todos = storage.todo_list(status='all', limit=200)
    done_todos = [t for t in all_todos if t.status == 'done' and (t.completed_at or 0) >= start_ts]
    open_todos = [t for t in all_todos if t.status in ('open', 'snoozed', 'pending_confirm')]

    # 4. 每日简报(周报尤为有用)
    briefings = []
    for b in storage.briefing_list(limit=7 if kind == 'weekly' else 2):
        if (b.created_at or 0) >= start_ts - 43200:
            briefings.append({'date': b.date_key, 'summary': b.summary})

    # 拼装上下文
    sections = []
    if commits:
        sections.append('## Git 提交记录')
        for c in commits:
            sections.append(f'- [{c["repo"]}] {c["hash"]} ({c["time"]} {c["author"]}): {c["subject"]}')
    if done_todos:
        sections.append('## 本周期已完成的待办')
        for t in done_todos:
            src = f'（来自 {t.source_chat_name}）' if t.source_chat_name else ''
            sections.append(f'- [已完成] {t.title}{src}')
    if open_todos:
        sections.append('## 当前未完成 / 待确认的待办')
        for t in open_todos[:40]:
            due = f' | 截止: {t.due_text}' if t.due_text else ''
            src = f' | 来源: {t.source_chat_name}' if t.source_chat_name else ''
            sections.append(f'- [{t.status}/{t.priority}] {t.title}{due}{src}')
    if briefings:
        sections.append('## 每日工作简报摘录')
        for b in briefings:
            sections.append(f'- {b["date"]}: {b["summary"]}')
    if chat_lines:
        sections.append('## 飞书聊天记录摘录')
        sections.extend(chat_lines)

    context_text = '\n'.join(sections).strip()
    evidence = {
        'period_key': period_key,
        'start_at': start_ts,
        'end_at': end_ts,
        'message_count': len(msgs),
        'chats': chat_summary,
        'commits': commits[:50],
        'done_todos': [{'id': t.id, 'title': t.title, 'chat': t.source_chat_name} for t in done_todos[:30]],
        'open_todos': [{'id': t.id, 'title': t.title, 'status': t.status, 'due': t.due_text, 'chat': t.source_chat_name} for t in open_todos[:30]],
    }
    return {
        'kind': kind,
        'period_key': period_key,
        'title': title,
        'context_text': context_text,
        'evidence': evidence,
    }


def build_report_prompt(kind: str, title: str, context_text: str) -> str:
    is_weekly = kind == 'weekly'
    structure = (
        '### 本周核心产出\n1. 【项目/模块】工作内容（依据：...）\n\n'
        '### 进行中与待跟进\n- ...\n\n'
        '### 风险与需协助事项\n- ...\n\n'
        '### 下周计划\n- ...\n'
        if is_weekly else
        '### 今日工作总结\n1. 【项目/模块】工作内容（依据：...）\n\n'
        '### 待跟进\n- ...\n\n'
        '### 明日计划\n- ...\n'
    )
    return (
        f'请根据以下真实素材生成《{title}》。\n'
        '严格要求:\n'
        '1. 仅基于提供的聊天记录、Git 提交、待办与简报进行整理，严禁编造未发生的工作、数据或结论。\n'
        '2. 每项核心产出尽量简明标注依据来源（如具体群名或 Git 仓库/提交）。\n'
        '3. 如果工时、进度百分比或明日/下周计划缺乏明确依据，留出「（待补充）」占位供本人填写。\n'
        '4. 不要通过 lark send 给任何人发送飞书消息，只输出整理好的 Markdown 内容。\n'
        '5. 请用 <work_report>...</work_report> 包裹最终 Markdown 正文，建议结构:\n\n'
        f'{structure}\n'
        '<source_material>\n'
        f'{context_text or "（本周期暂无聊天记录、Git 提交或待办数据）"}\n'
        '</source_material>'
    )


def parse_work_report(text: str) -> str:
    raw = (text or '').strip()
    if not raw:
        return ''
    m = re.search(r'<work_report>\s*(.*?)\s*</work_report>', raw, re.S)
    if m:
        return m.group(1).strip()
    return raw


def build_fallback_report(title: str, evidence: dict) -> str:
    """当未接入 Agent 或模型输出为空时, 用本地采集的事实生成一份干净的初稿。"""
    lines = [f'### {title}', '']
    commits = evidence.get('commits') or []
    done_todos = evidence.get('done_todos') or []
    open_todos = evidence.get('open_todos') or []
    chats = evidence.get('chats') or []
    lines.append('#### 产出与进展')
    if commits:
        for c in commits[:15]:
            lines.append(f'- 【{c["repo"]}】{c["subject"]}（Git `{c["hash"]}`）')
    if done_todos:
        for t in done_todos[:15]:
            src = f'（来自 {t["chat"]}）' if t.get('chat') else ''
            lines.append(f'- 完成待办：{t["title"]}{src}')
    if not commits and not done_todos:
        lines.append('- （待补充：今日无本地 Git 提交或已完结待办记录）')
    lines.append('')
    lines.append('#### 待跟进')
    if open_todos:
        for t in open_todos[:15]:
            due = f' · 截止 {t["due"]}' if t.get('due') else ''
            lines.append(f'- {t["title"]}{due}')
    else:
        lines.append('- （待补充）')
    if chats:
        lines.append('')
        lines.append('#### 重点沟通会话')
        for ch in chats[:8]:
            lines.append(f'- {ch["chat_name"]}（{ch["count"]} 条消息）')
    return '\n'.join(lines)


# ---------- 从近期聊天提取待办 ----------
def build_todo_extract_prompt(transcript: str) -> str:
    return (
        '请仔细阅读以下最近的飞书聊天记录，提取其中尚未完成的明确待办事项，包括：\n'
        '- assigned_to_me: 别人明确交代/指派给「我」的任务、需求、Bug 排查\n'
        '- my_commitment: 「我」明确承诺要做的事情（例如「我明天看下」「晚点发你」）\n'
        '- follow_up: 需要「我」跟进的阻塞项或等待确认事项\n\n'
        '规则：\n'
        '1. 只提取真实存在的具体事项，宁缺毋滥，不要把普通闲聊或已完成的事项列为待办。\n'
        '2. 不要给任何人发飞书消息。\n'
        '3. 请严格用 <todos>JSON数组</todos> 输出，每项字段如下:\n'
        '<todos>\n'
        '[\n'
        '  {\n'
        '    "title": "简明待办标题(30字以内)",\n'
        '    "detail": "上下文补充说明",\n'
        '    "role": "assigned_to_me|my_commitment|follow_up",\n'
        '    "priority": "high|medium|low",\n'
        '    "due_text": "原始截止时间描述(如 明天下午/周五前，没有则空字符串)",\n'
        '    "chat_id": "对应会话的 chat_id",\n'
        '    "sender": "提出人/相关人"\n'
        '  }\n'
        ']\n'
        '</todos>\n\n'
        '<chats>\n'
        f'{transcript}\n'
        '</chats>'
    )


def parse_extracted_todos(text: str) -> list:
    raw = (text or '').strip()
    if not raw:
        return []
    m = re.search(r'<todos>\s*(.*?)\s*</todos>', raw, re.S)
    candidate = m.group(1).strip() if m else ''
    if candidate.startswith('```'):
        candidate = re.sub(r'^```[a-zA-Z0-9_-]*\s*|\s*```$', '', candidate, flags=re.S).strip()
    if not candidate:
        m2 = re.search(r'\[\s*\{[\s\S]*\}\s*\]', raw)
        candidate = m2.group(0) if m2 else ''
    if not candidate:
        return []
    try:
        arr = json.loads(candidate)
        if not isinstance(arr, list):
            return []
        return [item for item in arr if isinstance(item, dict) and str(item.get('title') or '').strip()]
    except ValueError:
        return []
