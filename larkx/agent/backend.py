import asyncio
import inspect
import json
import os
import shutil
import signal
import subprocess
import sysconfig
import uuid

from loguru import logger

from .. import accounts
from ..config import DATA_DIR

SESSIONS_PATH = DATA_DIR / 'agent_sessions.json'

BACKENDS = {
    'claude': {'label': 'Claude Code', 'binary': 'claude'},
    'codex': {'label': 'Codex', 'binary': 'codex'},
    'agy': {'label': 'Antigravity', 'binary': 'agy'},
    'none': {'label': '不接入 agent(仅入库)', 'binary': ''},
}

# Windows 无窗口模式(pythonw / 后台服务)下起子进程时不要弹出黑框
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0


def _agent_path() -> str:
    """agent 里执行的 lark 要和当前进程是同一个安装(同一个 Python、同样版本的依赖)。
    PATH 里先找到的 lark 是别的 Python 装的时,把当前 Python 的脚本目录放到最前面。"""
    path = os.environ.get('PATH', '')
    scripts = sysconfig.get_path('scripts')
    mine = shutil.which('lark', path=scripts) if scripts else None
    if not mine:
        return path
    found = shutil.which('lark', path=path)
    if found and os.path.normcase(os.path.dirname(os.path.abspath(found))) == os.path.normcase(os.path.dirname(os.path.abspath(mine))):
        return path
    return scripts + os.pathsep + path


def _kill_tree(proc):
    """连同子进程一起结束。只杀 agent 进程本身的话,Windows 上 codex 这类 .cmd 包装背后的 node、
    agent 正在执行的命令都还会接着跑,/stop 和超时就等于没停。"""
    if proc.returncode is not None:
        return
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)], capture_output=True, timeout=10, creationflags=NO_WINDOW)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


def _collect_add_dirs(images: list = None, extra_dirs: list = None) -> list:
    add_dirs = []
    seen = set()
    candidates = []
    for p in (images or []):
        if p:
            candidates.append(os.path.dirname(os.path.abspath(p)))
    for d in (extra_dirs or []):
        if d:
            candidates.append(os.path.abspath(d))
    for d in candidates:
        norm = os.path.normcase(d)
        if d and norm not in seen:
            seen.add(norm)
            add_dirs += ['--add-dir', d]
    return add_dirs


class AgentBackend:
    name = 'base'

    async def run(self, session_key: str, prompt: str, chat_id: str='', anchor: str='', images: list=None,
                  extra_dirs: list=None, extra_env: dict=None, on_proc=None) -> str:
        raise NotImplementedError

    def reset_session(self, session_key: str):
        pass

    def session_started(self, session_key: str) -> bool:
        """这个会话的 agent 上下文是否已经建立(第一轮成功跑完过)。"""
        return True

    def last_result(self, session_key: str) -> dict:
        return {'status': 'success', 'error': ''}


class CliBackend(AgentBackend):
    """把 prompt 经 stdin 交给本地 coding agent CLI,按 session_key 持久续聊。子类只管命令行和输出解析。"""
    binary = ''

    def __init__(self, storage=None, cfg: dict=None, account_id: str=None):
        self.account_id = accounts.normalize(account_id)
        self.log = logger.bind(account=self.account_id)
        self.cfg = cfg if cfg is not None else accounts.get_settings(self.account_id)
        if storage is None:
            from ..storage import Storage
            storage = Storage(account_id=self.account_id)
        self.storage = storage
        self._last_results = {}
        if self.account_id == accounts.DEFAULT_ID:
            self._migrate_json_sessions()

    def _migrate_json_sessions(self):
        if not SESSIONS_PATH.exists():
            return
        try:
            old = json.loads(SESSIONS_PATH.read_text(encoding='utf-8'))
            for key, v in old.items():
                chat_id, _, anchor = key.partition(':')
                if key == 'global':
                    chat_id, anchor = 'global', ''
                self.storage.session_upsert(key, chat_id, anchor if key != chat_id else '',
                                            v.get('id', ''), bool(v.get('started')))
            SESSIONS_PATH.rename(SESSIONS_PATH.with_suffix('.json.migrated'))
            self.log.info('已从 agent_sessions.json 迁移到 SQLite session 表')
        except Exception as e:
            self.log.warning(f'agent_sessions.json 迁移失败(忽略): {e}')

    def _new_session_id(self, session_key: str, stable: bool) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, 'larkx:' + session_key)) if stable else str(uuid.uuid4())

    def _key(self, session_key: str) -> str:
        """落库用的 key。不同 agent 的会话 id 互不通用,非默认后端加前缀,切后端不会拿错 id 去续聊。"""
        return session_key

    def _session(self, skey: str, chat_id: str='', anchor: str='') -> dict:
        row = self.storage.session_get(skey)
        if not row:
            sid = self._new_session_id(skey, stable=True)
            self.storage.session_upsert(skey, chat_id, anchor, sid, False)
            return {'id': sid, 'started': False}
        return {'id': row.agent_session_id, 'started': bool(row.started)}

    def reset_session(self, session_key: str):
        skey = self._key(session_key)
        row = self.storage.session_get(skey)
        if row:
            self.storage.session_upsert(skey, row.chat_id, row.anchor, self._new_session_id(skey, stable=False), False)

    def session_started(self, session_key: str) -> bool:
        row = self.storage.session_get(self._key(session_key))
        return bool(row and row.started)

    def model_args(self) -> list:
        return []

    def format_input(self, prompt: str) -> bytes:
        return prompt.encode('utf-8')

    def build_args(self, sess: dict, images: list=None, extra_dirs: list=None) -> list:
        raise NotImplementedError

    def parse(self, stdout: str, sess: dict) -> tuple:
        """返回 (给日志用的文本, 需要持久化的 agent session id;拿不到则为空)"""
        raise NotImplementedError

    def last_result(self, session_key: str) -> dict:
        return dict(self._last_results.get(session_key) or {'status': 'success', 'error': ''})

    async def run(self, session_key: str, prompt: str, chat_id: str='', anchor: str='', images: list=None,
                  extra_dirs: list=None, extra_env: dict=None, on_proc=None) -> str:
        self._last_results[session_key] = {'status': 'running', 'error': ''}
        skey = self._key(session_key)
        sess = self._session(skey, chat_id, anchor)
        exe = shutil.which(self.binary)
        if not exe:
            err = f'未找到 {self.binary} CLI,请确认已安装并在 PATH 中'
            self._last_results[session_key] = {'status': 'failed', 'error': err}
            self.log.error(err)
            return ''
        workdir = self.cfg.get('workdir') or None
        if workdir and not os.path.isdir(workdir):
            err = f'agent 工作目录不存在: {workdir}'
            self._last_results[session_key] = {'status': 'failed', 'error': err}
            self.log.error(err)
            return ''
        image_paths = [p for p in (images or []) if p and os.path.isfile(p)]
        dir_paths = [os.path.abspath(d) for d in (extra_dirs or []) if d and os.path.isdir(d)]
        if 'extra_dirs' in inspect.signature(self.build_args).parameters:
            args = [exe] + self.build_args(sess, images=image_paths, extra_dirs=dir_paths)
        else:
            args = [exe] + self.build_args(sess, images=image_paths)
        preview = prompt.replace('\n', ' ')[:300]
        self.log.info(f'调 agent [{session_key}]: {" ".join(args)} << {preview}' + ('…' if len(prompt) > 300 else ''))
        # 告诉 agent 里调用的 lark 命令:这是 agent 发的(加署名、标记),在哪个会话里(定时任务记到这个会话)
        env = {**os.environ, 'PATH': _agent_path(), 'LARKX_AGENT': '1', 'LARKX_ACCOUNT': self.account_id,
               'LARKX_CHAT_ID': chat_id or '', 'LARKX_ANCHOR': anchor or ''}
        for k, v in (extra_env or {}).items():
            if v is not None:
                env[str(k)] = str(v)
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=workdir,
                env=env,
                creationflags=NO_WINDOW,
                start_new_session=True,     # 非 Windows: 自成一个进程组,结束时整组杀掉(Windows 上忽略)
            )
        except FileNotFoundError:
            err = f'未找到 {self.binary} CLI,请确认已安装并在 PATH 中'
            self._last_results[session_key] = {'status': 'failed', 'error': err}
            self.log.error(err)
            return ''
        if callable(on_proc):
            on_proc(proc)
        timeout = int(self.cfg.get('agent_timeout') or 0) or None
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(self.format_input(prompt)), timeout)
        except asyncio.TimeoutError:
            _kill_tree(proc)
            await proc.wait()
            self._abandon_first_turn(skey, sess, chat_id, anchor)
            err = f'agent 超过 {timeout}s 未返回,已终止'
            self._last_results[session_key] = {'status': 'timeout', 'error': err}
            self.log.error(f'{err} [{session_key}]')
            return ''
        except asyncio.CancelledError:
            # /stop 打断或账号被停掉: 别留下无人收尾的 agent 进程
            _kill_tree(proc)
            self._abandon_first_turn(skey, sess, chat_id, anchor)
            self._last_results[session_key] = {'status': 'cancelled', 'error': '已打断或取消'}
            raise
        finally:
            if callable(on_proc):
                on_proc(None)
        out = stdout.decode('utf-8', errors='replace').strip()
        if proc.returncode != 0:
            err = stderr.decode('utf-8', errors='replace').strip()
            msg_err = f'agent 返回非零({proc.returncode}): {err[-500:]}'
            self._last_results[session_key] = {'status': 'failed', 'error': msg_err}
            self.log.error(msg_err)
            self._abandon_first_turn(skey, sess, chat_id, anchor)
            return ''
        text, agent_sid = self.parse(out, sess)
        if agent_sid and ((not sess['started']) or agent_sid != sess['id']):
            self.storage.session_upsert(skey, chat_id, anchor, agent_sid, True)
        self.storage.session_touch(skey)
        self._last_results[session_key] = {'status': 'success', 'error': ''}
        return text

    def _abandon_first_turn(self, skey: str, sess: dict, chat_id: str, anchor: str):
        """第一轮没跑完就换一个新的会话 id。claude 可能已经按这个 id 建了会话文件,
        下次再用 --session-id 会报「Session ID … is already in use」,这个会话之后的消息就全都失败了。"""
        if sess['started']:
            return
        try:
            self.storage.session_upsert(skey, chat_id, anchor, self._new_session_id(skey, stable=False), False)
        except Exception as e:
            self.log.warning(f'换新的 agent 会话 id 失败: {e}')


CLAUDE_FLAGS = ['-p', '--dangerously-skip-permissions']


class ClaudeCodeBackend(CliBackend):
    name = 'claude'
    binary = 'claude'

    def __init__(self, cmd_template: str=None, storage=None, cfg: dict=None, account_id: str=None):
        super().__init__(storage=storage, cfg=cfg, account_id=account_id)
        self.cmd_template = cmd_template
        if cmd_template:
            self.binary = cmd_template.split()[0]

    def model_args(self) -> list:
        model = self.cfg.get('agent_model')
        return ['--model', model] if model else []

    def build_args(self, sess: dict, images: list=None, extra_dirs: list=None) -> list:
        base = self.cmd_template.split()[1:] if self.cmd_template else CLAUDE_FLAGS
        add_dirs = _collect_add_dirs(images=images, extra_dirs=extra_dirs)
        return base + add_dirs + self.model_args() + (['--resume', sess['id']] if sess['started'] else ['--session-id', sess['id']])

    def parse(self, stdout: str, sess: dict) -> tuple:
        return stdout, sess['id']


CODEX_FLAGS = ['--json', '--skip-git-repo-check', '--dangerously-bypass-approvals-and-sandbox']


class CodexBackend(CliBackend):
    """codex exec --json: 会话 id 由 Codex 自己分配(thread.started),不能像 claude 那样预先指定,首轮跑完再记下来。"""
    name = 'codex'
    binary = 'codex'

    def _new_session_id(self, session_key: str, stable: bool) -> str:
        return ''

    def _key(self, session_key: str) -> str:
        return 'codex|' + session_key

    def model_args(self) -> list:
        model = self.cfg.get('agent_model')
        return ['-m', model] if model else []

    def build_args(self, sess: dict, images: list=None, extra_dirs: list=None) -> list:
        # 放在 CODEX_FLAGS 之前,让后面的 --json 截断 -i 的变长参数解析,避免误吞 session_id 或 '-'
        img_args = []
        for p in (images or []):
            img_args += ['-i', p]
        if sess['started'] and sess['id']:
            return ['exec', 'resume'] + img_args + CODEX_FLAGS + self.model_args() + [sess['id'], '-']
        return ['exec'] + img_args + CODEX_FLAGS + self.model_args() + ['-']

    def parse(self, stdout: str, sess: dict) -> tuple:
        thread_id, text = '', ''
        for line in stdout.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            kind = ev.get('type')
            if kind == 'thread.started':
                thread_id = ev.get('thread_id') or thread_id
            elif kind == 'item.completed':
                item = ev.get('item') or {}
                if item.get('type') == 'agent_message':
                    text = item.get('text') or text
            elif kind == 'turn.failed':
                self.log.warning(f'codex 本轮失败: {json.dumps(ev.get("error"), ensure_ascii=False)[:300]}')
        return text, thread_id


AGY_FLAGS = ['--input-format', 'stream-json', '--output-format', 'stream-json', '--dangerously-skip-permissions']


class AgyBackend(CliBackend):
    """agy --input-format stream-json --output-format stream-json:
    会话 id 由 agy 自己分配(init/result 的 conversation_id),首轮跑完再记下来,续聊传 --conversation。"""
    name = 'agy'
    binary = 'agy'

    def _new_session_id(self, session_key: str, stable: bool) -> str:
        return ''

    def _key(self, session_key: str) -> str:
        return 'agy|' + session_key

    def model_args(self) -> list:
        model = self.cfg.get('agent_model')
        return ['--model', model] if model else []

    def format_input(self, prompt: str) -> bytes:
        payload = {
            'event': 'user',
            'message': {'role': 'user', 'content': [{'type': 'text', 'text': prompt}]},
        }
        return (json.dumps(payload, ensure_ascii=False) + '\n').encode('utf-8')

    def build_args(self, sess: dict, images: list=None, extra_dirs: list=None) -> list:
        add_dirs = _collect_add_dirs(images=images, extra_dirs=extra_dirs)
        resume = ['--conversation', sess['id']] if (sess['started'] and sess['id']) else []
        return AGY_FLAGS + add_dirs + self.model_args() + resume

    def parse(self, stdout: str, sess: dict) -> tuple:
        conv_id, text = '', ''
        for line in stdout.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            kind = ev.get('event')
            if kind == 'init':
                conv_id = ev.get('conversation_id') or conv_id
            elif kind == 'result':
                res = ev.get('result') or {}
                conv_id = res.get('conversation_id') or conv_id
                if res.get('status') == 'ERROR' and res.get('error'):
                    self.log.warning(f'agy 本轮失败: {str(res["error"])[:300]}')
                text = res.get('response') or text
        return text, conv_id


def _load_codex_models() -> tuple:
    from pathlib import Path
    codex_home = Path(os.environ.get('CODEX_HOME') or (Path.home() / '.codex'))
    cache = codex_home / 'models_cache.json'
    if cache.is_file():
        data = json.loads(cache.read_text(encoding='utf-8'))
        models = []
        seen = set()
        for m in (data.get('models') or []):
            slug = str(m.get('slug') or '').strip()
            if slug and slug not in seen:
                seen.add(slug)
                models.append({'id': slug, 'label': str(m.get('display_name') or slug)})
        if models:
            return models, 'cache'
    cfg = codex_home / 'config.toml'
    if cfg.is_file():
        import re
        text = cfg.read_text(encoding='utf-8', errors='replace')
        m = re.search(r'(?m)^\s*model\s*=\s*"([^"]+)"', text)
        if m:
            return [{'id': m.group(1), 'label': m.group(1)}], 'config'
    return [], 'none'


def _load_claude_models() -> tuple:
    from pathlib import Path
    presets = [
        {'id': 'sonnet', 'label': 'Sonnet (默认别名)'},
        {'id': 'opus', 'label': 'Opus (别名)'},
        {'id': 'haiku', 'label': 'Haiku (别名)'},
    ]
    settings_path = Path.home() / '.claude' / 'settings.json'
    if settings_path.is_file():
        try:
            data = json.loads(settings_path.read_text(encoding='utf-8'))
            cur = str(data.get('model') or '').strip()
            if cur and all(p['id'] != cur for p in presets):
                presets.insert(0, {'id': cur, 'label': f'{cur} (当前默认)'})
        except Exception:
            pass
    return presets, 'preset'


def _load_agy_models() -> tuple:
    exe = shutil.which('agy')
    if not exe:
        return [], 'missing'
    r = subprocess.run([exe, 'models'], capture_output=True, timeout=15, text=True, encoding='utf-8', errors='replace', creationflags=NO_WINDOW)
    if r.returncode != 0:
        err = (r.stderr or r.stdout or '').strip()
        raise RuntimeError(err[-300:] or f'agy models 退出码 {r.returncode}')
    models, seen = [], set()
    for line in (r.stdout or '').splitlines():
        line = line.strip()
        if not line or line.lower().startswith('fetching '):
            continue
        if '\t' in line:
            mid, label = line.split('\t', 1)
            mid, label = mid.strip(), label.strip() or mid.strip()
        else:
            parts = line.split(None, 1)
            mid = parts[0].strip()
            label = parts[1].strip() if len(parts) > 1 else mid
        if mid and mid not in seen:
            seen.add(mid)
            models.append({'id': mid, 'label': label})
    return models, 'cli'


def list_models(backend_name: str) -> dict:
    """获取指定后端可用的模型列表。"""
    name = (backend_name or '').strip()
    if name == 'agy':
        models, source = _load_agy_models()
    elif name == 'codex':
        models, source = _load_codex_models()
    elif name == 'claude':
        models, source = _load_claude_models()
    else:
        models, source = [], 'none'
    return {'backend': name, 'source': source, 'models': models}


class NullBackend(AgentBackend):
    name = 'none'

    async def run(self, session_key: str, prompt: str, chat_id: str='', anchor: str='', images: list=None,
                  extra_dirs: list=None, extra_env: dict=None, on_proc=None) -> str:
        return ''


def get_backend(name: str=None, storage=None, cfg: dict=None, account_id: str=None) -> AgentBackend:
    account_id = accounts.normalize(account_id)
    cfg = cfg if cfg is not None else accounts.get_settings(account_id)
    name = name or cfg['agent_backend']
    if name == 'claude':
        return ClaudeCodeBackend(storage=storage, cfg=cfg, account_id=account_id)
    if name == 'codex':
        return CodexBackend(storage=storage, cfg=cfg, account_id=account_id)
    if name == 'agy':
        return AgyBackend(storage=storage, cfg=cfg, account_id=account_id)
    return NullBackend()
