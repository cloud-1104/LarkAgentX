import asyncio
import re
from typing import Literal, Optional

from fastapi import APIRouter, Query
from fastapi.responses import Response

from ..auth import AuthExpired
from .manager import Manager, NotFound
from .schemas import (
    AccountCreate, AddAccount, ChatAgentIn, ChatProjectsIn, ChatPromptIn, CookieLogin,
    DraftSendIn, DraftUpdateIn, HistoryIn, LoginStart, MediaCleanupIn, MemoryIn, MissedDismissIn,
    ProjectCreateIn, ProjectUpdateIn, ReportGenerateIn, ReportSendIn, ReportUpdateIn,
    ResetIn, SendIn, SessionInterruptIn, SettingsIn, SshExecIn, SshGuardCheckIn,
    SshServerIn, TakeoverPauseIn, TodoCreateIn, TodoUpdateIn,
)

_CURSOR = re.compile(r'^(\d+)_(\d+)$')
_IDENT = r'^[A-Za-z0-9_-]{1,64}$'


def _parse_cursor(before: Optional[str]) -> Optional[tuple]:
    m = _CURSOR.match(before or '')
    return (int(m.group(1)), int(m.group(2))) if m else None


def build_router(mgr: Manager, auth_required: bool) -> APIRouter:
    r = APIRouter()

    @r.get('/meta')
    async def meta():
        return {**mgr.meta(), 'auth_required': auth_required}

    @r.get('/update')
    async def update(refresh: bool = False):
        return await asyncio.to_thread(mgr.check_update, refresh)

    @r.post('/update/download')
    async def update_download():
        return await asyncio.to_thread(mgr.start_update_download)

    @r.get('/update/status')
    async def update_status():
        return mgr.update_status()

    @r.post('/update/apply')
    async def update_apply():
        return await asyncio.to_thread(mgr.apply_update)

    @r.get('/runtimes')
    async def runtimes():
        # 起子进程查版本会阻塞,放线程里跑,别卡住事件循环
        return await asyncio.to_thread(mgr.runtimes)

    @r.get('/models')
    async def models(backend: str = Query(..., pattern=r'^[a-z0-9_-]{1,32}$'), refresh: bool = False):
        return await asyncio.to_thread(mgr.models, backend, refresh)

    @r.get('/accounts')
    async def list_accounts():
        return mgr.list()

    @r.post('/accounts')
    async def create_account(body: AccountCreate):
        return mgr.create(body.name, body.region)

    @r.post('/accounts/add')
    async def add_account(body: AddAccount):
        return await asyncio.to_thread(mgr.add_by_qr, body.region)

    @r.get('/accounts/{account_id}')
    async def get_account(account_id: str):
        return mgr.describe(mgr.require(account_id))

    @r.delete('/accounts/{account_id}')
    async def delete_account(account_id: str):
        await mgr.delete(account_id)
        return {'ok': True}

    @r.get('/accounts/{account_id}/avatars/{kind}/{ident}')
    async def avatar(account_id: str, kind: Literal['user', 'chat'], ident: str):
        if not re.match(_IDENT, ident):
            return Response(status_code=404)
        data, ctype = await asyncio.to_thread(mgr.avatar, account_id, kind, ident)
        if not data:
            # 失败不让浏览器缓存: 后端自己有失败缓存(重新登录时清掉),浏览器再缓存会拖住重新登录后的恢复
            return Response(status_code=404, headers={'Cache-Control': 'no-store'})
        return Response(data, media_type=ctype, headers={'Cache-Control': 'private, max-age=3600'})

    @r.post('/accounts/{account_id}/start')
    async def start(account_id: str):
        return await mgr.start(account_id)

    @r.post('/accounts/{account_id}/stop')
    async def stop(account_id: str):
        return await mgr.stop(account_id)

    @r.post('/accounts/{account_id}/restart')
    async def restart(account_id: str):
        return await mgr.restart(account_id)

    @r.get('/accounts/{account_id}/settings')
    async def get_settings(account_id: str):
        return mgr.get_settings(account_id)

    @r.put('/accounts/{account_id}/settings')
    async def put_settings(account_id: str, body: SettingsIn):
        return mgr.save_settings(account_id, body.model_dump())

    @r.get('/accounts/{account_id}/media/usage')
    async def media_usage(account_id: str):
        return await asyncio.to_thread(mgr.media_usage, account_id)

    @r.post('/accounts/{account_id}/media/cleanup')
    async def media_cleanup(account_id: str, body: Optional[MediaCleanupIn] = None):
        return await asyncio.to_thread(mgr.media_cleanup, account_id, bool(body.clear_all) if body else False)

    @r.post('/accounts/{account_id}/login/qr')
    async def login_qr(account_id: str, body: LoginStart = None):
        return mgr.start_login(account_id, body.region if body else None)

    @r.get('/accounts/{account_id}/login/status')
    async def login_status(account_id: str):
        return mgr.login_status(account_id)

    @r.delete('/accounts/{account_id}/login')
    async def login_cancel(account_id: str):
        mgr.cancel_add(account_id)
        return {'ok': True}

    @r.post('/accounts/{account_id}/login/cookie')
    async def login_cookie(account_id: str, body: CookieLogin):
        msg = await asyncio.to_thread(mgr.cookie_login, account_id, body.cookie, body.region)
        return {'ok': True, 'message': msg}

    @r.get('/accounts/{account_id}/overview')
    async def overview(account_id: str):
        return mgr.overview(account_id)

    @r.get('/accounts/{account_id}/stats')
    async def stats(account_id: str):
        return mgr.stats(account_id)

    @r.get('/accounts/{account_id}/chats')
    async def chats(account_id: str):
        return await asyncio.to_thread(mgr.chats, account_id)

    @r.get('/accounts/{account_id}/chats/{chat_id}/topics')
    async def topics(account_id: str, chat_id: str):
        return mgr.topics(account_id, chat_id)

    @r.get('/accounts/{account_id}/chats/{chat_id}/messages')
    async def chat_messages(account_id: str, chat_id: str, anchor: Optional[str] = None,
                            before: Optional[str] = Query(None, pattern=r'^\d+_\d+$'), limit: int = Query(50, ge=1, le=200)):
        return mgr.chat_messages(account_id, chat_id, anchor=anchor, before=_parse_cursor(before), limit=limit)

    @r.post('/accounts/{account_id}/chats/{chat_id}/messages')
    async def send_message(account_id: str, chat_id: str, body: SendIn):
        return await asyncio.to_thread(mgr.send_message, account_id, chat_id, body.text, body.root_id)

    @r.post('/accounts/{account_id}/chats/{chat_id}/history')
    async def pull_history(account_id: str, chat_id: str, body: HistoryIn = None):
        return await asyncio.to_thread(mgr.pull_history, account_id, chat_id, body.count if body else 50)

    @r.put('/accounts/{account_id}/chats/{chat_id}/agent')
    async def chat_agent(account_id: str, chat_id: str, body: ChatAgentIn):
        return mgr.set_chat_agent(account_id, chat_id, body.enabled)

    @r.get('/accounts/{account_id}/chats/{chat_id}/prompt')
    async def get_chat_prompt(account_id: str, chat_id: str):
        return mgr.chat_prompt(account_id, chat_id)

    @r.put('/accounts/{account_id}/chats/{chat_id}/prompt')
    async def put_chat_prompt(account_id: str, chat_id: str, body: ChatPromptIn):
        return mgr.set_chat_prompt(account_id, chat_id, body.prompt)

    @r.post('/accounts/{account_id}/chats/{chat_id}/reset')
    async def chat_reset(account_id: str, chat_id: str, body: ResetIn = None):
        return mgr.reset_session(account_id, chat_id, body.anchor if body else '')

    @r.get('/accounts/{account_id}/chats/{chat_id}/takeover')
    async def get_chat_takeover(account_id: str, chat_id: str):
        return mgr.get_takeover(account_id, chat_id)

    @r.put('/accounts/{account_id}/chats/{chat_id}/takeover')
    async def put_chat_takeover(account_id: str, chat_id: str, body: TakeoverPauseIn):
        return mgr.set_takeover(account_id, chat_id, body.pause_minutes, body.reason)

    @r.put('/accounts/{account_id}/chats/{chat_id}/projects')
    async def put_chat_projects(account_id: str, chat_id: str, body: ChatProjectsIn):
        return await asyncio.to_thread(mgr.set_chat_projects, account_id, chat_id, body.project_ids)

    @r.post('/accounts/{account_id}/sessions/interrupt')
    async def interrupt_session(account_id: str, body: SessionInterruptIn):
        return await asyncio.to_thread(mgr.interrupt_session, account_id, body.session_key)

    @r.delete('/accounts/{account_id}/send-failures/{failure_id}')
    async def remove_send_failure(account_id: str, failure_id: int):
        return mgr.remove_send_failure(account_id, failure_id)

    @r.post('/accounts/{account_id}/missed/dismiss')
    async def dismiss_missed(account_id: str, body: MissedDismissIn):
        return mgr.dismiss_missed(account_id, body.msg_id, body.chat_id)

    @r.post('/accounts/{account_id}/antiloop/{chat_id}/reset')
    async def reset_antiloop(account_id: str, chat_id: str):
        return mgr.reset_antiloop(account_id, chat_id)

    @r.get('/accounts/{account_id}/drafts')
    async def list_drafts(account_id: str, status: str = 'pending', chat_id: Optional[str] = None):
        return mgr.drafts(account_id, status=status, chat_id=chat_id)

    @r.put('/accounts/{account_id}/drafts/{draft_id}')
    async def update_draft(account_id: str, draft_id: int, body: DraftUpdateIn):
        return mgr.update_draft(account_id, draft_id, body.content)

    @r.post('/accounts/{account_id}/drafts/{draft_id}/send')
    async def send_draft(account_id: str, draft_id: int, body: Optional[DraftSendIn] = None):
        return await asyncio.to_thread(mgr.send_draft, account_id, draft_id, body.content if body else None)

    @r.delete('/accounts/{account_id}/drafts/{draft_id}')
    async def discard_draft(account_id: str, draft_id: int):
        return mgr.discard_draft(account_id, draft_id)

    @r.get('/accounts/{account_id}/people')
    async def people(account_id: str, q: str = Query('', max_length=50), ids: str = Query('', max_length=4000)):
        """q: 按名字搜人;ids: 逗号分隔的 user_id,取名字。"""
        try:
            return await asyncio.to_thread(mgr.people, account_id, q.strip(), [i for i in ids.split(',') if i])
        except (AuthExpired, NotFound):
            raise
        except Exception as e:
            raise ValueError(f'搜索失败: {e}')

    @r.get('/accounts/{account_id}/memory')
    async def get_memory(account_id: str, scope: str = 'personal', target: str = ''):
        return mgr.memory(account_id, scope=scope, target=target)

    @r.post('/accounts/{account_id}/memory')
    async def add_memory(account_id: str, body: MemoryIn):
        return await asyncio.to_thread(mgr.memory_change, account_id, 'add', text=body.text, scope=body.scope, target=body.target)

    @r.get('/accounts/{account_id}/memory/projects')
    async def list_memory_projects(account_id: str):
        return mgr.memory_projects(account_id)

    @r.post('/accounts/{account_id}/memory/projects')
    async def create_memory_project(account_id: str, body: ProjectCreateIn):
        return await asyncio.to_thread(mgr.create_memory_project, account_id, body.name, body.description, body.chats)

    @r.put('/accounts/{account_id}/memory/projects/{project_id}')
    async def update_memory_project(account_id: str, project_id: str, body: ProjectUpdateIn):
        return await asyncio.to_thread(mgr.update_memory_project, account_id, project_id, body.name, body.description, body.chats)

    @r.delete('/accounts/{account_id}/memory/projects/{project_id}')
    async def delete_memory_project(account_id: str, project_id: str):
        return await asyncio.to_thread(mgr.delete_memory_project, account_id, project_id)

    @r.post('/accounts/{account_id}/memory/review')
    async def review_memory(account_id: str):
        return await asyncio.to_thread(mgr.memory_review, account_id)

    @r.put('/accounts/{account_id}/memory/{n}')
    async def edit_memory(account_id: str, n: int, body: MemoryIn):
        return await asyncio.to_thread(mgr.memory_change, account_id, 'edit', n=n, text=body.text, scope=body.scope, target=body.target)

    @r.delete('/accounts/{account_id}/memory/{n}')
    async def remove_memory(account_id: str, n: int, scope: str = 'personal', target: str = ''):
        return await asyncio.to_thread(mgr.memory_change, account_id, 'rm', n=n, scope=scope, target=target)

    @r.get('/accounts/{account_id}/briefings')
    async def list_briefings(account_id: str, limit: int = Query(14, ge=1, le=100)):
        return mgr.briefings(account_id, limit=limit)

    @r.get('/accounts/{account_id}/todos')
    async def list_todos(account_id: str, status: str = 'all', role: str = 'all'):
        return mgr.todos(account_id, status=status, role=role)

    @r.post('/accounts/{account_id}/todos')
    async def create_todo(account_id: str, body: TodoCreateIn):
        return mgr.create_todo(account_id, body.model_dump())

    @r.post('/accounts/{account_id}/todos/extract')
    async def extract_todos(account_id: str):
        return await asyncio.to_thread(mgr.extract_todos, account_id)

    @r.put('/accounts/{account_id}/todos/{todo_id}')
    async def update_todo(account_id: str, todo_id: int, body: TodoUpdateIn):
        return mgr.update_todo(account_id, todo_id, body.model_dump(exclude_none=True))

    @r.delete('/accounts/{account_id}/todos/{todo_id}')
    async def delete_todo(account_id: str, todo_id: int):
        return mgr.delete_todo(account_id, todo_id)

    @r.get('/accounts/{account_id}/reports')
    async def list_reports(account_id: str, kind: str = 'all'):
        return mgr.list_reports(account_id, kind=kind)

    @r.post('/accounts/{account_id}/reports/generate')
    async def generate_report(account_id: str, body: Optional[ReportGenerateIn] = None):
        return await asyncio.to_thread(mgr.generate_report, account_id, body.kind if body else 'daily')

    @r.put('/accounts/{account_id}/reports/{report_id}')
    async def update_report(account_id: str, report_id: int, body: ReportUpdateIn):
        return mgr.update_report(account_id, report_id, title=body.title, content=body.content)

    @r.post('/accounts/{account_id}/reports/{report_id}/send')
    async def send_report(account_id: str, report_id: int, body: ReportSendIn):
        return await asyncio.to_thread(mgr.send_report, account_id, report_id, body.chat_id, body.content)

    @r.delete('/accounts/{account_id}/reports/{report_id}')
    async def delete_report(account_id: str, report_id: int):
        return mgr.delete_report(account_id, report_id)

    @r.get('/accounts/{account_id}/tasks')
    async def list_tasks(account_id: str):
        return mgr.tasks(account_id)

    @r.get('/accounts/{account_id}/tasks/runs')
    async def list_task_runs(account_id: str, task_id: Optional[str] = None, limit: int = Query(50, ge=1, le=200)):
        tid = None
        if task_id is not None and task_id.strip() != '':
            try:
                tid = int(task_id)
            except ValueError:
                raise ValueError(f'无效的任务 ID: {task_id}')
        return mgr.task_runs(account_id, task_id=tid, limit=limit)

    @r.delete('/accounts/{account_id}/tasks/{task_id}')
    async def remove_task(account_id: str, task_id: int):
        return mgr.remove_task(account_id, task_id)

    @r.get('/accounts/{account_id}/ssh/servers')
    async def list_ssh_servers(account_id: str):
        return mgr.ssh_servers(account_id)

    @r.post('/accounts/{account_id}/ssh/servers')
    async def create_ssh_server(account_id: str, body: SshServerIn):
        return await asyncio.to_thread(mgr.create_ssh_server, account_id, body.model_dump())

    @r.put('/accounts/{account_id}/ssh/servers/{server_id}')
    async def update_ssh_server(account_id: str, server_id: str, body: SshServerIn):
        return await asyncio.to_thread(mgr.update_ssh_server, account_id, server_id, body.model_dump())

    @r.delete('/accounts/{account_id}/ssh/servers/{server_id}')
    async def delete_ssh_server(account_id: str, server_id: str):
        return await asyncio.to_thread(mgr.delete_ssh_server, account_id, server_id)

    @r.post('/accounts/{account_id}/ssh/servers/{server_id}/test')
    async def test_ssh_server(account_id: str, server_id: str):
        return await asyncio.to_thread(mgr.test_ssh_server, account_id, server_id)

    @r.post('/accounts/{account_id}/ssh/servers/{server_id}/exec')
    async def exec_ssh_command(account_id: str, server_id: str, body: SshExecIn):
        return await asyncio.to_thread(mgr.exec_ssh_command, account_id, server_id, body.command, body.bypass_approval)

    @r.post('/accounts/{account_id}/ssh/guard-check')
    async def ssh_guard_check(account_id: str, body: SshGuardCheckIn):
        return mgr.ssh_guard_check(account_id, body.command, body.mode, body.extra_blocked, body.extra_allowed)

    @r.get('/accounts/{account_id}/ssh/approvals')
    async def list_ssh_approvals(account_id: str, status: Optional[str] = None,
                                 server_id: Optional[str] = None,
                                 limit: int = Query(50, ge=1, le=200)):
        return mgr.ssh_approvals(account_id, status=status, server_id=server_id, limit=limit)

    @r.post('/accounts/{account_id}/ssh/approvals/{approval_id}/approve')
    async def approve_ssh_approval(account_id: str, approval_id: int):
        return await asyncio.to_thread(mgr.approve_ssh_approval, account_id, approval_id)

    @r.post('/accounts/{account_id}/ssh/approvals/{approval_id}/reject')
    async def reject_ssh_approval(account_id: str, approval_id: int):
        return mgr.reject_ssh_approval(account_id, approval_id)

    @r.get('/accounts/{account_id}/ssh/audit')
    async def list_ssh_audit(account_id: str, server_id: Optional[str] = None,
                             decision: Optional[str] = None,
                             limit: int = Query(50, ge=1, le=200)):
        return mgr.ssh_audit(account_id, server_id=server_id, decision=decision, limit=limit)

    @r.get('/accounts/{account_id}/logs')
    async def logs(account_id: str, since: int = 0):
        mgr.require(account_id)
        return mgr.logs.get(account_id, since)

    return r
