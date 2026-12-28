"""SSH 服务器加密存储、会话权限隔离、Agent 提示词注入与 Paramiko 安全执行器。

每个账号独立存储于 <account_home>:
  .ssh_key          -> Fernet 对称密钥（懒创建，权限 0600）
  ssh_servers.json  -> 服务器配置（password / private_key / passphrase 均加密落盘）
  ssh_servers.lock  -> 跨进程写入互斥锁

安全原则:
1. 明文密码/私钥绝不落盘、绝不出现在公开 API 响应、绝不注入 Agent 提示词。
2. 提示词仅暴露已授权服务器的别名 id / 名称 / 安全模式 / 说明，不含 IP/主机/用户名/端口/密钥。
3. 外部群聊默认全部禁止访问（allow_external=False）；仅本人自聊或白名单会话可用。
4. 所有远端执行强制经过 ssh_guard.evaluate()；高危硬拦截与敏感密钥文件保护不可通过任何参数绕过。
"""
import io
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Optional
from xml.sax.saxutils import quoteattr

from cryptography.fernet import Fernet, InvalidToken

try:
    import paramiko
except ImportError:  # pragma: no cover
    paramiko = None

from . import accounts, ssh_guard
from .locks import FileLock

ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,40}$')
ENC_PREFIX = 'enc:v1:'
MAX_OUTPUT_BYTES = 16384
VALID_AUTH_TYPES = ('password', 'key_file', 'key_text')
VALID_MODES = ('readonly', 'confirm_write')


class SshError(ValueError):
    """SSH 服务器配置或执行校验错误。"""


def _store_path(account_id: str = None) -> Path:
    return accounts.home_of(account_id) / 'ssh_servers.json'


def _key_path(account_id: str = None) -> Path:
    return accounts.home_of(account_id) / '.ssh_key'


def _lock_path(account_id: str = None) -> Path:
    return accounts.home_of(account_id) / 'ssh_servers.lock'


def _key_lock_path(account_id: str = None) -> Path:
    return accounts.home_of(account_id) / '.ssh_key.lock'


def _get_fernet(account_id: str = None) -> Fernet:
    kp = _key_path(account_id)
    if kp.is_file():
        key = kp.read_bytes().strip()
        if key:
            return Fernet(key)
    kp.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(_key_lock_path(account_id)):
        if kp.is_file():
            key = kp.read_bytes().strip()
            if key:
                return Fernet(key)
        key = Fernet.generate_key()
        tmp = kp.with_suffix('.tmp')
        tmp.write_bytes(key)
        os.replace(tmp, kp)
        try:
            os.chmod(kp, 0o600)
        except OSError:
            pass
        return Fernet(key)


def _encrypt(account_id: str, plaintext: str) -> str:
    if not plaintext:
        return ''
    token = _get_fernet(account_id).encrypt(plaintext.encode('utf-8')).decode('ascii')
    return ENC_PREFIX + token


def _decrypt(account_id: str, ciphertext: str) -> str:
    if not ciphertext:
        return ''
    if not isinstance(ciphertext, str):
        return ''
    if not ciphertext.startswith(ENC_PREFIX):
        return ciphertext
    raw = ciphertext[len(ENC_PREFIX):].encode('ascii')
    try:
        return _get_fernet(account_id).decrypt(raw).decode('utf-8')
    except (InvalidToken, ValueError):
        raise SshError('服务器凭证解密失败（.ssh_key 可能已变更或损坏）')


def _read_raw_map(account_id: str = None) -> dict:
    p = _store_path(account_id)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
        if isinstance(data, dict) and isinstance(data.get('servers'), dict):
            return data['servers']
        return {}
    except Exception:
        return {}


def _write_raw_map(account_id: str, servers: dict):
    p = _store_path(account_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.json.tmp')
    tmp.write_text(json.dumps({'servers': servers}, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def _public_view(raw: dict) -> dict:
    """脱敏视图：不含任何明文或密文凭证，仅暴露布尔标志。"""
    return {
        'id': str(raw.get('id') or ''),
        'name': str(raw.get('name') or ''),
        'host': str(raw.get('host') or ''),
        'port': int(raw.get('port') or 22),
        'username': str(raw.get('username') or 'root'),
        'auth_type': str(raw.get('auth_type') or 'password'),
        'key_path': str(raw.get('key_path') or ''),
        'has_password': bool(raw.get('password')),
        'has_private_key': bool(raw.get('private_key')),
        'has_passphrase': bool(raw.get('passphrase')),
        'description': str(raw.get('description') or ''),
        'mode': str(raw.get('mode') or 'readonly'),
        'enabled': bool(raw.get('enabled', True)),
        'allow_external': bool(raw.get('allow_external', False)),
        'allowed_chats': [str(c) for c in (raw.get('allowed_chats') or []) if str(c).strip()],
        'extra_blocked': [str(x) for x in (raw.get('extra_blocked') or []) if str(x).strip()],
        'extra_allowed': [str(x) for x in (raw.get('extra_allowed') or []) if str(x).strip()],
        'timeout_sec': int(raw.get('timeout_sec') or 20),
        'created_at': int(raw.get('created_at') or 0),
        'updated_at': int(raw.get('updated_at') or 0),
    }


def _clean_str_list(items) -> list:
    if not items:
        return []
    if isinstance(items, str):
        items = [x.strip() for x in items.split(',')]
    return list(dict.fromkeys(str(x).strip() for x in items if str(x).strip()))


def list_servers(account_id: str = None) -> list:
    raw_map = _read_raw_map(account_id)
    out = []
    for sid, item in raw_map.items():
        if not ID_RE.match(str(sid)) or not isinstance(item, dict):
            continue
        merged = dict(item)
        merged['id'] = str(sid)
        out.append(_public_view(merged))
    out.sort(key=lambda x: (x['created_at'], x['id']))
    return out


def get_server(account_id: str, server_id: str, include_secrets: bool = False) -> Optional[dict]:
    sid = str(server_id or '').strip()
    if not sid or not ID_RE.match(sid):
        return None
    raw_map = _read_raw_map(account_id)
    item = raw_map.get(sid)
    if not isinstance(item, dict):
        return None
    merged = dict(item)
    merged['id'] = sid
    view = _public_view(merged)
    if include_secrets:
        view['password'] = _decrypt(account_id, merged.get('password') or '')
        view['private_key'] = _decrypt(account_id, merged.get('private_key') or '')
        view['passphrase'] = _decrypt(account_id, merged.get('passphrase') or '')
    return view


def save_server(account_id: str, data: dict, server_id: str = None) -> dict:
    """新增或更新服务器配置。更新时若密码/私钥/口令字段省略、为 None 或为空串，保留原加密凭证。"""
    if not isinstance(data, dict):
        raise SshError('服务器配置必须是对象')
    account_id = accounts.normalize(account_id)
    now = int(time.time())
    _store_path(account_id).parent.mkdir(parents=True, exist_ok=True)

    with FileLock(_lock_path(account_id)):
        servers = _read_raw_map(account_id)
        is_update = server_id is not None
        existing = None
        if is_update:
            sid = str(server_id).strip()
            if not ID_RE.match(sid):
                raise SshError(f'非法服务器 ID: {sid!r}（仅允许字母/数字/_/-，1-40 位）')
            existing = servers.get(sid)
            if not isinstance(existing, dict):
                raise KeyError(f'服务器不存在: {sid}')
        else:
            req_id = str(data.get('id') or '').strip()
            if req_id:
                if not ID_RE.match(req_id):
                    raise SshError(f'非法服务器 ID: {req_id!r}（仅允许字母/数字/_/-，1-40 位）')
                if req_id in servers:
                    raise SshError(f'服务器 ID 已存在: {req_id}')
                sid = req_id
            else:
                base_name = str(data.get('name') or '').strip()
                slug = re.sub(r'[^A-Za-z0-9_-]+', '-', base_name.lower()).strip('-')[:24]
                sid = slug if (slug and ID_RE.match(slug) and slug not in servers) else f'srv_{secrets.token_hex(3)}'
                while sid in servers:
                    sid = f'srv_{secrets.token_hex(3)}'

        def pick(field: str, default):
            if field in data and data[field] is not None:
                return data[field]
            if existing is not None and field in existing:
                return existing[field]
            return default

        name = str(pick('name', '')).strip()[:60]
        if not name:
            raise SshError('服务器名称不能为空')

        host = str(pick('host', '')).strip()[:255]
        if not host or any(c.isspace() or ord(c) < 32 for c in host):
            raise SshError('主机地址不能为空且不能包含空白或控制字符')

        try:
            port = int(pick('port', 22))
        except (TypeError, ValueError):
            raise SshError('端口必须是 1~65535 的整数')
        if not 1 <= port <= 65535:
            raise SshError('端口必须在 1~65535 范围内')

        username = str(pick('username', 'root')).strip()[:64]
        if not username:
            raise SshError('登录用户名不能为空')

        auth_type = str(pick('auth_type', 'password')).strip()
        if auth_type not in VALID_AUTH_TYPES:
            raise SshError(f'不支持的认证方式: {auth_type}')

        key_path = str(pick('key_path', '')).strip()[:500]
        description = str(pick('description', '')).strip()[:500]

        mode = str(pick('mode', 'readonly')).strip()
        if mode not in VALID_MODES:
            raise SshError(f'不支持的安全模式: {mode}（仅支持 readonly / confirm_write）')

        enabled = bool(pick('enabled', True))
        allow_external = bool(pick('allow_external', False))
        allowed_chats = _clean_str_list(pick('allowed_chats', []))
        extra_blocked = _clean_str_list(pick('extra_blocked', []))
        extra_allowed = _clean_str_list(pick('extra_allowed', []))

        try:
            timeout_sec = int(pick('timeout_sec', 20))
        except (TypeError, ValueError):
            raise SshError('超时时间必须是 5~60 的整数')
        if not 5 <= timeout_sec <= 60:
            raise SshError('超时时间必须在 5~60 秒范围内')

        # 加密凭证：更新时若字段缺失 / None / 空字符串，保留原有密文
        def resolve_secret(field: str, max_len: int) -> str:
            if field in data and data[field] is not None and str(data[field]) != '':
                val = str(data[field])
                if len(val) > max_len:
                    raise SshError(f'{field} 长度超过上限 ({max_len})')
                return _encrypt(account_id, val)
            if existing is not None:
                return str(existing.get(field) or '')
            return ''

        enc_password = resolve_secret('password', 1000)
        enc_private_key = resolve_secret('private_key', 20000)
        enc_passphrase = resolve_secret('passphrase', 1000)

        record = {
            'id': sid,
            'name': name,
            'host': host,
            'port': port,
            'username': username,
            'auth_type': auth_type,
            'password': enc_password,
            'key_path': key_path,
            'private_key': enc_private_key,
            'passphrase': enc_passphrase,
            'description': description,
            'mode': mode,
            'enabled': enabled,
            'allow_external': allow_external,
            'allowed_chats': allowed_chats,
            'extra_blocked': extra_blocked,
            'extra_allowed': extra_allowed,
            'timeout_sec': timeout_sec,
            'created_at': int(existing.get('created_at') or now) if existing else now,
            'updated_at': now,
        }
        servers[sid] = record
        _write_raw_map(account_id, servers)
        return _public_view(record)


def delete_server(account_id: str, server_id: str) -> bool:
    sid = str(server_id or '').strip()
    if not sid or not ID_RE.match(sid):
        return False
    account_id = accounts.normalize(account_id)
    _store_path(account_id).parent.mkdir(parents=True, exist_ok=True)
    with FileLock(_lock_path(account_id)):
        servers = _read_raw_map(account_id)
        if sid not in servers:
            return False
        servers.pop(sid, None)
        _write_raw_map(account_id, servers)
        return True


# ---------------- 会话授权与提示词隔离 ----------------

def is_chat_authorized(server: dict, chat_id: str = '', is_self_chat: bool = False) -> bool:
    """判断某会话是否被授权访问该服务器。

    规则:
    - 服务器必须处于 enabled=True。
    - 本人与自己的会话 (is_self_chat=True) 始终允许。
    - 外部会话仅当 allow_external=True 时允许；若配置了 allowed_chats，则必须命中白名单。
    """
    if not server or not server.get('enabled', True):
        return False
    if is_self_chat:
        return True
    if not server.get('allow_external', False):
        return False
    allowed = [str(c).strip() for c in (server.get('allowed_chats') or []) if str(c).strip()]
    if not allowed:
        return True
    cid = str(chat_id or '').strip()
    return bool(cid and cid in allowed)


def authorized_servers_for_chat(account_id: str, chat_id: str = '', is_self_chat: bool = False) -> list:
    return [s for s in list_servers(account_id) if is_chat_authorized(s, chat_id=chat_id, is_self_chat=is_self_chat)]


def prompt_block(account_id: str, chat_id: str = '', is_self_chat: bool = False) -> str:
    """返回注入给 Agent 的 <ssh_servers> XML 块；无授权服务器时返回空串。

    严格零泄露: 仅输出 id / name / mode / description，绝不含 host / port / username / key / password。
    """
    servers = authorized_servers_for_chat(account_id, chat_id=chat_id, is_self_chat=is_self_chat)
    if not servers:
        return ''
    acct_id = accounts.normalize(account_id)
    acct_flag = '' if acct_id == accounts.DEFAULT_ID else f' --account {acct_id}'
    lines = ['<ssh_servers>']
    for s in servers:
        attrs = [
            f'id={quoteattr(s["id"])}',
            f'name={quoteattr(s["name"])}',
            f'mode={quoteattr(s["mode"])}',
        ]
        if s.get('description'):
            attrs.append(f'description={quoteattr(s["description"])}')
        lines.append(f'  <server {" ".join(attrs)}/>')
    lines.append('</ssh_servers>')
    lines.append(
        f'以上是当前会话已授权的远端服务器别名(不含地址与凭证)。排查服务器请执行: '
        f'lark ssh exec <id> "<command>"{acct_flag}（列出可用服务器: lark ssh list{acct_flag}）。'
        f'若命令包含多层引号或 $VAR（如 docker exec ... sh -c \'mysql -u root -p"$MYSQL_ROOT_PASSWORD" -e "SELECT ..."\'），'
        f'建议通过标准输入模式 lark ssh exec <id> -{acct_flag} 传入原始命令，避免 Windows PowerShell 等本机 Shell 改写引号或变量。'
        f'readonly 模式放行只读排查、递归只读 docker exec、纯 SELECT/SHOW/DESC/EXPLAIN 查库及只读 redis-cli；'
        f'confirm_write 模式的变更命令会进入控制台人工审批队列，'
        f'高危命令与敏感密钥文件读取会被防火墙硬拦截。如命令待审批或被拦截，请如实向用户说明，严禁编造未核查的服务器状态。'
    )
    return '\n'.join(lines)


# ---------------- 序列化辅助（供 Web API / CLI 复用） ----------------

def serialize_approval(row) -> dict:
    return {
        'id': int(row.id),
        'server_id': row.server_id or '',
        'server_name': row.server_name or '',
        'chat_id': row.chat_id or '',
        'chat_name': row.chat_name or '',
        'sender': row.sender or '',
        'command': row.command or '',
        'risk': row.risk or 'medium',
        'reason': row.reason or '',
        'status': row.status or 'pending',
        'exit_code': int(row.exit_code or 0),
        'output_preview': row.output_preview or '',
        'error': row.error or '',
        'created_at': int(row.created_at or 0),
        'decided_at': int(row.decided_at or 0),
    }


def serialize_audit(row) -> dict:
    return {
        'id': int(row.id),
        'server_id': row.server_id or '',
        'server_name': row.server_name or '',
        'chat_id': row.chat_id or '',
        'chat_name': row.chat_name or '',
        'sender': row.sender or '',
        'source': row.source or 'agent',
        'command': row.command or '',
        'decision': row.decision or '',
        'risk': row.risk or 'low',
        'reason': row.reason or '',
        'exit_code': int(row.exit_code or 0),
        'duration_ms': int(row.duration_ms or 0),
        'output_preview': row.output_preview or '',
        'error': row.error or '',
        'created_at': int(row.created_at or 0),
    }


# ---------------- Paramiko 连接与安全执行器 ----------------

def _load_pkey_from_text(key_text: str, passphrase: Optional[str] = None):
    if paramiko is None:
        raise RuntimeError('未安装 paramiko 依赖，请执行 pip install paramiko')
    cleaned = (key_text or '').replace('\r\n', '\n').strip()
    if not cleaned:
        raise SshError('私钥文本为空')
    pw = passphrase if passphrase else None
    key_classes = [getattr(paramiko, name, None) for name in ('Ed25519Key', 'RSAKey', 'ECDSAKey', 'DSSKey')]
    last_err = None
    for cls in key_classes:
        if cls is None:
            continue
        try:
            return cls.from_private_key(io.StringIO(cleaned), password=pw)
        except Exception as e:
            last_err = e
    raise SshError(f'无法解析私钥文本（请检查格式与私钥口令）: {last_err}')


def _connect(server: dict):
    if paramiko is None:
        raise RuntimeError('未安装 paramiko 依赖，请执行 pip install paramiko')
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    timeout = min(15, max(5, int(server.get('timeout_sec') or 20)))
    kwargs = {
        'hostname': server['host'],
        'port': int(server.get('port') or 22),
        'username': server['username'],
        'timeout': timeout,
        'banner_timeout': timeout,
        'auth_timeout': timeout,
        'allow_agent': False,
        'look_for_keys': False,
    }
    auth_type = server.get('auth_type') or 'password'
    if auth_type == 'password':
        kwargs['password'] = server.get('password') or ''
    elif auth_type == 'key_file':
        kp = os.path.expanduser(server.get('key_path') or '').strip()
        if kp:
            kwargs['key_filename'] = kp
        else:
            kwargs['look_for_keys'] = True
        if server.get('passphrase'):
            kwargs['passphrase'] = server['passphrase']
    elif auth_type == 'key_text':
        kwargs['pkey'] = _load_pkey_from_text(server.get('private_key') or '', passphrase=server.get('passphrase') or None)
    else:
        raise SshError(f'不支持的认证方式: {auth_type}')

    client.connect(**kwargs)
    return client


def _read_stream(stream, limit: int) -> tuple:
    try:
        data = stream.read(limit + 1)
    except TypeError:
        data = stream.read()
    if data is None:
        data = b''
    if isinstance(data, str):
        data = data.encode('utf-8', errors='replace')
    truncated = len(data) > limit
    return data[:limit], truncated


def _run_remote(client, command: str, timeout_sec: int = 20) -> tuple:
    """在已建立的 SSHClient 上执行单条命令，截断超长输出并脱敏。

    返回: (exit_code, stdout_str, stderr_str, truncated)
    """
    stdin, stdout, stderr = client.exec_command(command, timeout=timeout_sec)
    try:
        if stdin is not None:
            stdin.close()
    except Exception:
        pass
    chan = getattr(stdout, 'channel', None)
    if chan is not None and hasattr(chan, 'settimeout'):
        try:
            chan.settimeout(timeout_sec)
        except Exception:
            pass
    out_bytes, out_trunc = _read_stream(stdout, MAX_OUTPUT_BYTES)
    err_bytes, err_trunc = _read_stream(stderr, MAX_OUTPUT_BYTES)
    truncated = out_trunc or err_trunc
    exit_code = 0
    if chan is not None and hasattr(chan, 'recv_exit_status'):
        if truncated and hasattr(chan, 'close'):
            # 输出超过上限提前截断时尝试快速取退出码，不无限等待远端继续刷屏
            if hasattr(chan, 'exit_status_ready') and chan.exit_status_ready():
                exit_code = int(chan.recv_exit_status())
            else:
                try:
                    chan.close()
                except Exception:
                    pass
                exit_code = 0
        else:
            exit_code = int(chan.recv_exit_status())
    stdout_str = ssh_guard.redact_output(out_bytes.decode('utf-8', errors='replace'))
    stderr_str = ssh_guard.redact_output(err_bytes.decode('utf-8', errors='replace'))
    return exit_code, stdout_str, stderr_str, truncated


def test_connection(account_id: str, server_id: str) -> dict:
    """测试 SSH 服务器连通性（执行 hostname && uname -sr）。"""
    try:
        server = get_server(account_id, server_id, include_secrets=True)
    except Exception as e:
        return {'ok': False, 'latency_ms': 0, 'hostname': '', 'uname': '', 'error': ssh_guard.redact_output(str(e))[:500]}
    if not server:
        return {'ok': False, 'latency_ms': 0, 'hostname': '', 'uname': '', 'error': f'服务器不存在: {server_id}'}

    t0 = time.monotonic()
    client = None
    try:
        client = _connect(server)
        exit_code, out, err, _ = _run_remote(client, 'hostname && uname -sr', timeout_sec=min(15, server['timeout_sec']))
        latency_ms = max(0, int((time.monotonic() - t0) * 1000))
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        hostname = lines[0] if len(lines) >= 1 else ''
        uname = lines[1] if len(lines) >= 2 else ''
        if exit_code != 0:
            return {
                'ok': False,
                'latency_ms': latency_ms,
                'hostname': hostname,
                'uname': uname,
                'error': (err.strip() or f'远端命令退出码 {exit_code}')[:500],
            }
        return {
            'ok': True,
            'latency_ms': latency_ms,
            'hostname': hostname,
            'uname': uname,
            'error': '',
        }
    except Exception as e:
        latency_ms = max(0, int((time.monotonic() - t0) * 1000))
        return {
            'ok': False,
            'latency_ms': latency_ms,
            'hostname': '',
            'uname': '',
            'error': ssh_guard.redact_output(str(e))[:500],
        }
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def exec_command(
    account_id: str,
    server_id: str,
    command: str,
    storage=None,
    chat_id: str = '',
    chat_name: str = '',
    sender: str = '',
    is_self_chat: bool = False,
    source: str = 'agent',
    bypass_approval: bool = False,
) -> dict:
    """经过权限检查与确定性命令防火墙后，在指定 SSH 服务器上执行命令并写入审计日志。

    返回 dict:
      {ok, decision, exit_code, stdout, stderr, duration_ms, truncated, risk, reason, approval_id, error}
    """
    owns_storage = False
    st = storage
    if st is None:
        from .storage import Storage
        st = Storage(account_id=account_id)
        owns_storage = True

    def _audit(server_name: str, decision: str, risk: str, reason: str,
               exit_code: int = 0, duration_ms: int = 0, output_preview: str = '', error: str = ''):
        try:
            st.ssh_audit_add(
                server_id=str(server_id or ''),
                server_name=server_name,
                command=ssh_guard.redact_command(str(command or '')),
                decision=decision,
                risk=risk,
                reason=reason,
                chat_id=chat_id,
                chat_name=chat_name,
                sender=sender,
                source=source,
                exit_code=exit_code,
                duration_ms=duration_ms,
                output_preview=output_preview,
                error=error,
            )
        except Exception:
            pass

    def _result(ok: bool, decision: str, risk: str, reason: str, exit_code: int = -1,
                stdout: str = '', stderr: str = '', duration_ms: int = 0,
                truncated: bool = False, approval_id: Optional[int] = None, error: str = '') -> dict:
        return {
            'ok': ok,
            'decision': decision,
            'exit_code': exit_code,
            'stdout': stdout,
            'stderr': stderr,
            'duration_ms': duration_ms,
            'truncated': truncated,
            'risk': risk,
            'reason': reason,
            'approval_id': approval_id,
            'error': error,
        }

    try:
        try:
            server = get_server(account_id, server_id, include_secrets=True)
        except Exception as e:
            err = ssh_guard.redact_output(str(e))[:500]
            _audit('', 'error', 'medium', err, exit_code=-1, error=err)
            return _result(False, 'error', 'medium', err, error=err)

        if not server:
            msg = f'服务器不存在: {server_id}'
            _audit('', 'denied', 'low', msg, exit_code=-1, error=msg)
            return _result(False, 'denied', 'low', msg, error=msg)

        sname = server['name']
        if not server.get('enabled', True):
            msg = f'服务器 {sname} ({server_id}) 已被禁用'
            _audit(sname, 'denied', 'low', msg, exit_code=-1, error=msg)
            return _result(False, 'denied', 'low', msg, error=msg)

        # Agent 来源严格校验会话级授权（防外部群聊越权访问内网服务器）
        if source == 'agent' and not is_chat_authorized(server, chat_id=chat_id, is_self_chat=is_self_chat):
            msg = f'当前会话未获授权访问服务器 {sname}（仅允许自聊或白名单群聊）'
            _audit(sname, 'denied', 'high', msg, exit_code=-1, error=msg)
            return _result(False, 'denied', 'high', msg, error=msg)

        # 确定性命令防火墙审查
        guard = ssh_guard.evaluate(
            command,
            mode=server['mode'],
            extra_blocked=server.get('extra_blocked') or [],
            extra_allowed=server.get('extra_allowed') or [],
        )
        action = guard['action']
        risk = guard['risk']
        reason = guard['reason']

        # 硬拦截不可被任何 bypass_approval 绕过！
        if action == 'deny':
            _audit(sname, 'denied', risk, reason, exit_code=-1, error=reason)
            return _result(False, 'denied', risk, reason, error=reason)

        # 变更命令未批准 -> 写入审批队列，拒绝直接执行
        if action == 'require_approval' and not bypass_approval:
            row = st.ssh_approval_add(
                server_id=server['id'],
                server_name=sname,
                command=command,
                risk=risk,
                reason=reason,
                chat_id=chat_id,
                chat_name=chat_name,
                sender=sender,
            )
            msg = f'该命令属于变更操作，已提交人工审批（审批单 #{row.id}）: {reason}'
            _audit(sname, 'pending_approval', risk, reason, exit_code=-1, error=msg)
            return _result(False, 'pending_approval', risk, reason, approval_id=row.id, error=msg)

        # 放行执行（只读白名单命令，或已人工批准的变更命令）
        final_decision = 'approved' if (source == 'approval' or (action == 'require_approval' and bypass_approval)) else 'allowed'
        t0 = time.monotonic()
        client = None
        try:
            client = _connect(server)
            exit_code, out, err, truncated = _run_remote(client, command, timeout_sec=server['timeout_sec'])
            duration_ms = max(0, int((time.monotonic() - t0) * 1000))
            preview = out.strip()
            if err.strip():
                preview = (preview + '\n[stderr]\n' + err.strip()).strip()
            preview = preview[:2000]
            ok = (exit_code == 0)
            err_summary = '' if ok else (err.strip()[:300] or f'远端命令退出码 {exit_code}')
            _audit(sname, final_decision, risk, reason, exit_code=exit_code, duration_ms=duration_ms,
                   output_preview=preview, error=err_summary)
            return _result(
                ok=ok,
                decision=final_decision,
                risk=risk,
                reason=reason,
                exit_code=exit_code,
                stdout=out,
                stderr=err,
                duration_ms=duration_ms,
                truncated=truncated,
                error=err_summary,
            )
        except Exception as e:
            duration_ms = max(0, int((time.monotonic() - t0) * 1000))
            err_msg = ssh_guard.redact_output(str(e))[:500]
            _audit(sname, 'error', risk, reason, exit_code=-1, duration_ms=duration_ms, error=err_msg)
            return _result(
                ok=False,
                decision='error',
                risk=risk,
                reason=reason,
                exit_code=-1,
                duration_ms=duration_ms,
                error=err_msg,
            )
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
    finally:
        if owns_storage:
            st.close()
