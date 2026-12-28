"""确定性 SSH 命令安全隔离防火墙与输出脱敏。

设计原则:
1. 失败默认关闭 (fail-closed): 任何无法解析、存在未闭合引号、包含控制字符或超长的命令一律拦截。
2. 结构化 Shell 词法/语法分析: 严格区分单引号、双引号与反斜杠转义，拆分管道与逻辑链，
   对每一条子命令与每一个重定向目标分别审查。
3. 三层防护:
   - 绝对高危硬拦截 (Hard Denylist, risk='critical'): 在所有模式下无条件拒绝，不可审批绕过。
   - 敏感密钥文件保护 (Secret Exfiltration Block, risk='critical'): 禁止读取影子口令、私钥、.env、进程环境变量等。
   - 只读白名单 (Strict Read-Only Allowlist):
     * readonly 模式: 仅放行通过全部参数校验的白名单只读命令；其余全部 deny。
     * confirm_write 模式: 纯只读白名单命令直接放行 (allow)；非硬拦截的运维变更命令要求人工审批 (require_approval)。
"""
from dataclasses import asdict, dataclass, field
import posixpath
import re
from typing import Iterable, List, Optional, Tuple

MAX_COMMAND_LEN = 2000
VALID_MODES = ('readonly', 'confirm_write')


@dataclass
class GuardDecision:
    action: str   # 'allow' | 'require_approval' | 'deny'
    risk: str     # 'low' | 'medium' | 'high' | 'critical'
    reason: str
    matched: str = ''

    def to_dict(self) -> dict:
        return asdict(self)


def _decision(action: str, risk: str, reason: str, matched: str = '') -> dict:
    return GuardDecision(action=action, risk=risk, reason=reason, matched=matched).to_dict()


@dataclass
class _SubCommand:
    tokens: List[Tuple[str, bool]] = field(default_factory=list)   # [(value, was_quoted)]
    token_vars: List[Tuple[bool, bool]] = field(default_factory=list)  # [(has_expandable_var, all_vars_clean)]
    redirects: List[Tuple[str, str]] = field(default_factory=list) # [(op, target)]


@dataclass
class _ParsedCommand:
    subcommands: List[_SubCommand] = field(default_factory=list)
    operators: List[str] = field(default_factory=list)
    has_substitution: bool = False
    substitution_match: str = ''
    extracted_subs: List[str] = field(default_factory=list)
    has_background: bool = False
    has_heredoc: bool = False
    has_write_redirect: bool = False
    write_redirect_match: str = ''
    syntax_error: str = ''


_SAFE_FD_DUP_RE = re.compile(r'^(?:\d*>&\d+|\d*>&-)$')
_ENV_ASSIGN_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)=(.*)$', re.S)

_SAFE_READONLY_ENV = frozenset({
    'LANG', 'LC_ALL', 'LC_CTYPE', 'LC_TIME', 'LC_COLLATE', 'LC_NUMERIC', 'LC_MESSAGES',
    'TZ', 'NO_COLOR', 'COLUMNS', 'LINES', 'TERM', 'SYSTEMD_PAGER', 'PAGER',
})

_DB_CLI_CMDS = frozenset({'mysql', 'mariadb', 'psql', 'sqlite3', 'clickhouse-client', 'redis-cli'})

_DB_AUTH_ENV_MAP = {
    'mysql': frozenset({'MYSQL_PWD', 'MYSQL_HOST', 'MYSQL_TCP_PORT'}),
    'mariadb': frozenset({'MYSQL_PWD', 'MYSQL_HOST', 'MYSQL_TCP_PORT'}),
    'psql': frozenset({'PGPASSWORD', 'PGHOST', 'PGPORT', 'PGUSER', 'PGDATABASE'}),
    'clickhouse-client': frozenset({'CLICKHOUSE_PASSWORD', 'CLICKHOUSE_USER', 'CLICKHOUSE_HOST'}),
    'redis-cli': frozenset({'REDISCLI_AUTH'}),
}

_CLEAN_VAR_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')

_DANGEROUS_ENV_VARS = frozenset({
    'LD_PRELOAD', 'LD_LIBRARY_PATH', 'LD_AUDIT', 'LD_DEBUG', 'LD_PROFILE',
    'PATH', 'IFS', 'BASH_ENV', 'ENV', 'PROMPT_COMMAND', 'CDPATH', 'ZDOTDIR',
    'PYTHONPATH', 'PYTHONSTARTUP', 'PYTHONINSPECT', 'PERL5OPT', 'PERL5LIB',
    'RUBYOPT', 'NODE_OPTIONS', 'GIT_SSH', 'GIT_SSH_COMMAND', 'GIT_EXEC_PATH',
    'GIT_CONFIG', 'GIT_CONFIG_PARAMETERS', 'GIT_TEMPLATE_DIR', 'EDITOR', 'VISUAL',
})

# 用于硬拦截阶段剥离的前置包装命令
_WRAPPER_CMDS = frozenset({
    'sudo', 'doas', 'env', 'nohup', 'nice', 'ionice', 'time', 'timeout',
    'command', 'builtin', 'stdbuf', 'setsid', 'chrt', 'taskset',
})

# 只读模式绝对禁止的 Shell/解释器/提权/写入/网络外联工具（用于精准提示原因）
_HARD_BLOCKED_IN_READONLY = frozenset({
    'sh', 'bash', 'zsh', 'dash', 'ash', 'ksh', 'csh', 'tcsh', 'fish', 'pwsh',
    'eval', 'exec', 'source', '.', 'xargs',
    'python', 'python2', 'python3', 'perl', 'ruby', 'php', 'node', 'lua',
    'tee', 'nc', 'ncat', 'netcat', 'socat', 'telnet', 'ftp', 'sftp',
    'ssh', 'scp', 'rsync', 'vi', 'vim', 'nvim', 'nano', 'ed', 'ex',
    'rm', 'rmdir', 'mv', 'cp', 'ln', 'install', 'mkdir', 'touch', 'truncate',
    'chmod', 'chown', 'chgrp', 'chattr', 'setfacl',
    'kill', 'pkill', 'killall',
    'apt', 'apt-get', 'dpkg', 'yum', 'dnf', 'rpm', 'pacman', 'apk', 'brew',
    'pip', 'pip3', 'uv', 'npm', 'npx', 'yarn', 'pnpm', 'cargo', 'go',
    'wget', 'sudo', 'su', 'doas', 'env', 'printenv', 'export', 'set', 'declare',
})

_SHELL_INTERPRETERS = frozenset({
    'sh', 'bash', 'zsh', 'dash', 'ash', 'ksh', 'csh', 'tcsh', 'fish', 'pwsh',
    'python', 'python2', 'python3', 'perl', 'ruby', 'php', 'node', 'lua',
    'eval', 'exec', 'source', '.',
})

_DOWNLOADERS = frozenset({'curl', 'wget', 'fetch', 'lynx', 'lwp-download', 'http', 'xh'})

# 严格只读白名单（无须特化参数校验、或做轻量安全校验的命令）
_SIMPLE_READONLY_CMDS = frozenset({
    # System
    'uptime', 'uname', 'whoami', 'id', 'df', 'du', 'free',
    'vmstat', 'iostat', 'mpstat', 'lscpu', 'lsblk', 'nproc',
    'ps', 'pgrep', 'lsof', 'w', 'who', 'last',
    # Network
    'ss', 'netstat', 'dig', 'nslookup', 'host',
    # Files / Logs / Text
    'ls', 'll', 'stat', 'file', 'wc', 'head', 'cat', 'tac', 'nl',
    'zcat', 'zgrep', 'grep', 'egrep', 'fgrep', 'cut', 'tr', 'diff',
    'pwd', 'realpath', 'readlink', 'jq', 'md5sum', 'sha256sum', 'echo',
})

# 受保护的关键系统路径（rm -r/-f 或 chmod/chown -R 命中即 critical 硬拦截）
_CRITICAL_PATHS = frozenset({
    '/', '/*', '~', '~/*', '$HOME', '${HOME}', '$HOME/*', '${HOME}/*',
    '.', './', './*', '..', '../*', '*',
    '/etc', '/etc/*', '/usr', '/usr/*', '/var', '/var/*', '/boot', '/boot/*',
    '/home', '/home/*', '/root', '/root/*', '/bin', '/bin/*', '/sbin', '/sbin/*',
    '/lib', '/lib/*', '/lib64', '/lib64/*', '/dev', '/dev/*', '/proc', '/proc/*',
    '/sys', '/sys/*', '/opt', '/opt/*', '/srv', '/srv/*',
})

_CRITICAL_ALWAYS_FILES = frozenset({
    '/', '/*', '/boot', '/etc/passwd', '/etc/shadow', '/etc/gshadow',
    '/etc/sudoers', '/etc/fstab', '/etc/ssh/sshd_config', '/proc/sysrq-trigger',
})

_DISK_DESTRUCTIVE_CMDS = frozenset({
    'mkfs', 'mke2fs', 'mkswap', 'fdisk', 'sfdisk', 'cfdisk', 'parted', 'gdisk',
    'wipefs', 'shred', 'blkdiscard', 'lvremove', 'vgremove', 'pvremove',
})

_POWER_CMDS = frozenset({'shutdown', 'reboot', 'poweroff', 'halt', 'telinit'})

_ACCOUNT_TAMPER_CMDS = frozenset({
    'userdel', 'deluser', 'passwd', 'chpasswd', 'visudo', 'vipw', 'vigr', 'pwconv', 'grpconv',
})

_CRITICAL_REDIRECT_TARGETS = (
    re.compile(r'^/dev/(?:sd|vd|hd|xvd|nvme|mmcblk|disk|mem|kmem|port)', re.I),
    re.compile(r'^/etc/(?:passwd|shadow|gshadow|sudoers|fstab|ssh/sshd_config)$'),
    re.compile(r'(?:^|/)authorized_keys$'),
    re.compile(r'^/proc/sysrq-trigger$'),
)

# 绝对硬拦截文本模式（即便藏在引号/参数/SQL里也要无条件拦截）
_FORK_BOMB_RE = re.compile(
    r'(?::\s*\(\s*\)\s*\{[^}]*:\s*\|[^}]*:[^}]*&\s*\}|'
    r'\b([A-Za-z_]\w*)\s*\(\s*\)\s*\{[^}]*\b\1\s*\|[^}]*\b\1\b[^}]*&\s*\})',
    re.S,
)

_DESTRUCTIVE_DB_PATTERNS = (
    (re.compile(r'\bDROP\s+DATABASE\b', re.I), 'DROP DATABASE'),
    (re.compile(r'\bDROP\s+SCHEMA\b', re.I), 'DROP SCHEMA'),
    (re.compile(r'\bDROP\s+TABLE\b', re.I), 'DROP TABLE'),
    (re.compile(r'\bTRUNCATE\s+TABLE\b', re.I), 'TRUNCATE TABLE'),
    (re.compile(r'\bFLUSHALL\b', re.I), 'FLUSHALL'),
    (re.compile(r'\bFLUSHDB\b', re.I), 'FLUSHDB'),
)

# 敏感密钥/凭证文件路径匹配规则（所有模式均禁止读取/泄露）
_SECRET_PATH_PATTERNS = (
    (re.compile(r'(?:^|[/\\])etc[/\\](?:g?shadow|sudoers(?:\.d[/\\].*)?|master\.passwd)(?:$|\*)', re.I), '系统认证敏感文件'),
    (re.compile(r'(?:^|[/\\])etc[/\\](?:g?shad|sudoer)[^\s/\\]*[\*\?]', re.I), '系统认证敏感文件通配'),
    (re.compile(r'(?:^|[/\\])(?:id_rsa|id_ed25519|id_ecdsa|id_dsa|id_xmss|authorized_keys)(?:\.pub)?$', re.I), 'SSH 密钥或授权文件'),
    (re.compile(r'(?:^|[/\\])\.ssh[/\\](?:id_[^\s/\\]*|authorized_key[^\s/\\]*)', re.I), 'SSH 密钥目录敏感文件'),
    (re.compile(r'(?:^|[/\\])ssh_host_[^\s/\\]*_key$', re.I), 'SSH 主机私钥'),
    (re.compile(r'(?:^|[/\\])[^/\\\s]+\.(?:pem|key|p12|pfx|jks|ppk|keystore)$', re.I), '私钥或证书文件'),
    (re.compile(r'(?:^|[/\\])\.env(?:\.[A-Za-z0-9_.*?-]+)?$', re.I), '.env 环境变量文件'),
    (re.compile(r'(?:^|[/\\])\.en[\*\?]', re.I), '.env 通配文件'),
    (re.compile(r'(?:^|[/\\])proc[/\\][^/\\\s]+[/\\]environ$', re.I), '/proc/*/environ 进程环境变量'),
    (re.compile(r'(?:^|[/\\])(?:\.netrc|\.pgpass|\.my\.cnf|\.git-credentials|\.npmrc|\.pypirc|\.ssh_key|ssh_servers\.json)$', re.I), '凭证存储文件'),
    (re.compile(r'(?:^|[/\\])\.(?:aws[/\\]credentials|kube[/\\]config|docker[/\\]config\.json)$', re.I), '云/容器凭证文件'),
)


def _basename(cmd: str) -> str:
    s = (cmd or '').strip()
    if '/' in s:
        s = s.rsplit('/', 1)[-1]
    if '\\' in s:
        s = s.rsplit('\\', 1)[-1]
    return s


_URL_SCHEME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*://')


def _norm_path(p: str) -> str:
    s = (p or '').strip()
    if not s:
        return ''
    if _URL_SCHEME_RE.match(s):
        return s
    # 折叠重复斜杠并用 posixpath.normpath 消除 /./ 与 /../ 路径穿越（如 /etc/tmp/../shadow -> /etc/shadow）
    s = re.sub(r'/+', '/', s)
    s = posixpath.normpath(s)
    # POSIX 约定 normpath('//foo') 保留双斜杠，这里强制折叠为单斜杠
    if s.startswith('//'):
        s = re.sub(r'^/+', '/', s)
    return s


def _extract_balanced_paren(src: str, start: int) -> Tuple[str, int]:
    """从 src[start] == '(' 提取括号内部文本，用于对 $(...) / <(...) 内部做硬拦截扫描。"""
    depth = 0
    in_s = False
    in_d = False
    esc = False
    buf = []
    i = start
    n = len(src)
    while i < n:
        ch = src[i]
        if esc:
            buf.append(ch)
            esc = False
            i += 1
            continue
        if in_s:
            if ch == "'":
                in_s = False
            buf.append(ch)
            i += 1
            continue
        if in_d:
            if ch == '\\':
                esc = True
                buf.append(ch)
                i += 1
                continue
            if ch == '"':
                in_d = False
            buf.append(ch)
            i += 1
            continue
        if ch == '\\':
            esc = True
            buf.append(ch)
            i += 1
            continue
        if ch == "'":
            in_s = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_d = True
            buf.append(ch)
            i += 1
            continue
        if ch == '(':
            depth += 1
            if depth > 1:
                buf.append(ch)
            i += 1
            continue
        if ch == ')':
            depth -= 1
            if depth == 0:
                return ''.join(buf), i + 1
            buf.append(ch)
            i += 1
            continue
        buf.append(ch)
        i += 1
    return ''.join(buf), n


def _inspect_dollar_expr(command: str, i: int, in_double: bool) -> Tuple[bool, bool]:
    """检查非单引号上下文中 command[i] == '$' 的变量引用形态。

    返回 (has_var_expansion, is_clean_simple_var_ref)。
    仅允许 $VAR 或 ${VAR}（标识符严格匹配 [A-Za-z_][A-Za-z0-9_]*）。
    """
    n = len(command)
    if i + 1 >= n:
        return False, True
    nxt = command[i + 1]
    if nxt == '(':
        return True, False
    if nxt == '{':
        end = command.find('}', i + 2)
        if end == -1:
            return True, False
        inner = command[i + 2:end]
        if _CLEAN_VAR_NAME_RE.match(inner):
            return True, True
        return True, False
    if nxt.isalpha() or nxt == '_':
        return True, True
    if in_double:
        if nxt in ('"', ' ', '\t', '\n'):
            return False, True
        return True, False
    if nxt in (' ', '\t', '\n', ';', '|', '&', '>', '<'):
        return False, True
    return True, False


def _is_unquoted_env_lhs(chars: List[str], already_quoted: bool) -> bool:
    """判断当前 token 在遇到引号前是否已是合法未加引号的 VAR= 赋值前缀。"""
    if already_quoted or '=' not in chars:
        return False
    lhs = ''.join(chars).split('=', 1)[0]
    return bool(_CLEAN_VAR_NAME_RE.match(lhs))


def _parse_shell(command: str) -> _ParsedCommand:
    """POSIX 风格结构化词法/语法扫描器，识别引号、转义、替换、后台、重定向与管道/链式子命令。"""
    res = _ParsedCommand()
    cur_sub = _SubCommand()
    cur_tok: List[str] = []
    tok_has_content = False
    tok_quoted = False
    tok_has_var = False
    tok_vars_clean = True
    pending_redir: Optional[str] = None

    def flush_token():
        nonlocal cur_tok, tok_has_content, tok_quoted, tok_has_var, tok_vars_clean, pending_redir
        if not tok_has_content:
            return
        val = ''.join(cur_tok)
        if pending_redir is not None:
            _record_redirect(cur_sub, pending_redir, val, res)
            pending_redir = None
        else:
            cur_sub.tokens.append((val, tok_quoted))
            cur_sub.token_vars.append((tok_has_var, tok_vars_clean))
        cur_tok = []
        tok_has_content = False
        tok_quoted = False
        tok_has_var = False
        tok_vars_clean = True

    def flush_sub(op: str):
        nonlocal cur_sub, pending_redir
        flush_token()
        if pending_redir is not None:
            # 重定向缺少目标
            _record_redirect(cur_sub, pending_redir, '', res)
            pending_redir = None
        res.subcommands.append(cur_sub)
        res.operators.append(op)
        cur_sub = _SubCommand()

    in_single = False
    in_double = False
    i = 0
    n = len(command)

    while i < n:
        ch = command[i]

        if in_single:
            if ch == "'":
                in_single = False
            else:
                cur_tok.append(ch)
            i += 1
            continue

        if in_double:
            if ch == '\\':
                if i + 1 >= n:
                    res.syntax_error = '双引号内存在未闭合的转义符'
                    return res
                nxt = command[i + 1]
                if nxt in ('"', '\\', '$', '`', '\n'):
                    cur_tok.append(nxt)
                else:
                    cur_tok.append('\\')
                    cur_tok.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
                i += 1
                continue
            if ch == '`':
                res.has_substitution = True
                if not res.substitution_match:
                    res.substitution_match = '`'
                end = command.find('`', i + 1)
                if end != -1:
                    res.extracted_subs.append(command[i + 1:end])
                cur_tok.append(ch)
                i += 1
                continue
            if ch == '$':
                if i + 1 < n and command[i + 1] == '(':
                    res.has_substitution = True
                    if not res.substitution_match:
                        res.substitution_match = '$('
                    inner, _ = _extract_balanced_paren(command, i + 1)
                    if inner:
                        res.extracted_subs.append(inner)
                    tok_has_var = True
                    tok_vars_clean = False
                else:
                    is_var, is_clean = _inspect_dollar_expr(command, i, in_double=True)
                    if is_var:
                        tok_has_var = True
                        if not is_clean:
                            tok_vars_clean = False
                cur_tok.append(ch)
                i += 1
                continue
            cur_tok.append(ch)
            i += 1
            continue

        # ---- 引号外 ----
        if ch == '\\':
            if i + 1 >= n:
                res.syntax_error = '命令末尾存在悬空转义符'
                return res
            nxt = command[i + 1]
            if nxt != '\n':
                cur_tok.append(nxt)
                tok_has_content = True
            i += 2
            continue

        if ch == "'":
            in_single = True
            tok_has_content = True
            if not _is_unquoted_env_lhs(cur_tok, tok_quoted):
                tok_quoted = True
            i += 1
            continue

        if ch == '"':
            in_double = True
            tok_has_content = True
            if not _is_unquoted_env_lhs(cur_tok, tok_quoted):
                tok_quoted = True
            i += 1
            continue

        # 注释: 引号外且处于 token 起始位置
        if ch == '#' and not tok_has_content:
            nl = command.find('\n', i)
            if nl == -1:
                break
            i = nl
            continue

        # 空白分隔（不含换行）
        if ch in (' ', '\t'):
            flush_token()
            i += 1
            continue

        # 换行 / 分号
        if ch in (';', '\n'):
            flush_sub(ch)
            i += 1
            continue

        # 替换与子 Shell 语法
        if ch == '`':
            res.has_substitution = True
            if not res.substitution_match:
                res.substitution_match = '`'
            end = command.find('`', i + 1)
            if end != -1:
                res.extracted_subs.append(command[i + 1:end])
            cur_tok.append(ch)
            tok_has_content = True
            i += 1
            continue

        if ch == '$':
            if i + 1 < n and command[i + 1] == '(':
                res.has_substitution = True
                if not res.substitution_match:
                    res.substitution_match = '$('
                inner, _ = _extract_balanced_paren(command, i + 1)
                if inner:
                    res.extracted_subs.append(inner)
                tok_has_var = True
                tok_vars_clean = False
            else:
                is_var, is_clean = _inspect_dollar_expr(command, i, in_double=False)
                if is_var:
                    tok_has_var = True
                    if not is_clean:
                        tok_vars_clean = False
            cur_tok.append(ch)
            tok_has_content = True
            i += 1
            continue

        if ch in ('<', '>') and i + 1 < n and command[i + 1] == '(':
            res.has_substitution = True
            if not res.substitution_match:
                res.substitution_match = ch + '('
            inner, _ = _extract_balanced_paren(command, i + 1)
            if inner:
                res.extracted_subs.append(inner)
            cur_tok.append(ch)
            tok_has_content = True
            i += 1
            continue

        if ch in ('(', ')'):
            res.has_substitution = True
            if not res.substitution_match:
                res.substitution_match = ch
            cur_tok.append(ch)
            tok_has_content = True
            i += 1
            continue

        # 管道与逻辑操作符
        if ch == '|':
            if i + 1 < n and command[i + 1] == '|':
                flush_sub('||')
                i += 2
                continue
            if i + 1 < n and command[i + 1] == '&':
                flush_sub('|&')
                i += 2
                continue
            flush_sub('|')
            i += 1
            continue

        if ch == '&':
            if i + 1 < n and command[i + 1] == '&':
                flush_sub('&&')
                i += 2
                continue
            if i + 1 < n and command[i + 1] == '>':
                flush_token()
                if i + 2 < n and command[i + 2] == '>':
                    pending_redir = '&>>'
                    i += 3
                else:
                    pending_redir = '&>'
                    i += 2
                continue
            # 独立后台符 &
            res.has_background = True
            flush_sub('&')
            i += 1
            continue

        # 重定向（支持前导 fd，如 2>/dev/null, 2>&1, 1>>file）
        if ch in ('>', '<'):
            fd_prefix = ''
            if tok_has_content and not tok_quoted and ''.join(cur_tok).isdigit():
                fd_prefix = ''.join(cur_tok)
                cur_tok = []
                tok_has_content = False
            else:
                flush_token()

            if ch == '<':
                if i + 2 < n and command[i:i + 3] == '<<<':
                    res.has_heredoc = True
                    pending_redir = fd_prefix + '<<<'
                    i += 3
                elif i + 1 < n and command[i + 1] == '<':
                    res.has_heredoc = True
                    if i + 2 < n and command[i + 2] == '-':
                        pending_redir = fd_prefix + '<<-'
                        i += 3
                    else:
                        pending_redir = fd_prefix + '<<'
                        i += 2
                elif i + 1 < n and command[i + 1] == '>':
                    pending_redir = fd_prefix + '<>'
                    i += 2
                elif i + 1 < n and command[i + 1] == '&':
                    pending_redir = fd_prefix + '<&'
                    i += 2
                else:
                    pending_redir = fd_prefix + '<'
                    i += 1
                continue
            else:  # '>'
                if i + 1 < n and command[i + 1] == '>':
                    pending_redir = fd_prefix + '>>'
                    i += 2
                elif i + 1 < n and command[i + 1] == '|':
                    pending_redir = fd_prefix + '>|'
                    i += 2
                elif i + 1 < n and command[i + 1] == '&':
                    pending_redir = fd_prefix + '>&'
                    i += 2
                else:
                    pending_redir = fd_prefix + '>'
                    i += 1
                continue

        cur_tok.append(ch)
        tok_has_content = True
        i += 1

    if in_single or in_double:
        res.syntax_error = '存在未闭合的引号'
        return res

    flush_token()
    if pending_redir is not None:
        _record_redirect(cur_sub, pending_redir, '', res)
    res.subcommands.append(cur_sub)
    return res


_parse_command = _parse_shell


def _record_redirect(sub: _SubCommand, op: str, target: str, res: _ParsedCommand):
    sub.redirects.append((op, target))
    if op.endswith('<') and not op.endswith('<<'):
        return
    if op.endswith('<&'):
        return
    if '<<' in op:
        res.has_heredoc = True
        return
    # 安全的 fd 复制: 2>&1, 1>&2, >&2, 2>&-
    if op.endswith('>&') and (target.isdigit() or target == '-'):
        return
    # 仅允许丢弃到 /dev/null 的重定向 (2>/dev/null, >/dev/null, 1>/dev/null, &>/dev/null, >>/dev/null)
    norm_t = _norm_path(target)
    if norm_t == '/dev/null' and not op.endswith('<>'):
        return
    # 其余所有输出重定向一律视为写文件重定向
    res.has_write_redirect = True
    if not res.write_redirect_match:
        res.write_redirect_match = f'{op} {target}'.strip()


def _split_env_and_cmd(tokens: List[Tuple[str, bool]]) -> Tuple[List[Tuple[str, str]], List[Tuple[str, bool]]]:
    """拆分命令前缀的环境变量赋值 VAR=VAL 与实际命令参数。"""
    envs = []
    idx = 0
    while idx < len(tokens):
        val, quoted = tokens[idx]
        if not quoted:
            m = _ENV_ASSIGN_RE.match(val)
            if m:
                envs.append((m.group(1), m.group(2)))
                idx += 1
                continue
        break
    return envs, tokens[idx:]


def _unwrap_for_hard_deny(tokens: List[Tuple[str, bool]]) -> Tuple[List[Tuple[str, str]], List[str]]:
    """剥离前导环境变量和 sudo/env/nohup/timeout/nice/command 等包装，暴露真实执行命令用于硬拦截。"""
    all_envs: List[Tuple[str, str]] = []
    rem = list(tokens)
    for _ in range(8):
        envs, rem = _split_env_and_cmd(rem)
        all_envs.extend(envs)
        if not rem:
            return all_envs, []
        cmd = _basename(rem[0][0])
        if cmd not in _WRAPPER_CMDS:
            break
        args = [t[0] for t in rem[1:]]
        skip = 0
        if cmd in ('sudo', 'doas'):
            while skip < len(args) and args[skip].startswith('-'):
                fl = args[skip]
                skip += 1
                if fl in ('-u', '-g', '-h', '-p', '-C', '-T', '-r', '-t', '-U') and skip < len(args):
                    skip += 1
        elif cmd == 'env':
            while skip < len(args):
                a = args[skip]
                if a == '--':
                    skip += 1
                    break
                if a in ('-u', '-C', '-S') and skip + 1 < len(args):
                    skip += 2
                    continue
                if a.startswith('-'):
                    skip += 1
                    continue
                m = _ENV_ASSIGN_RE.match(a)
                if m:
                    all_envs.append((m.group(1), m.group(2)))
                    skip += 1
                    continue
                break
        elif cmd == 'timeout':
            while skip < len(args) and args[skip].startswith('-'):
                fl = args[skip]
                skip += 1
                if fl in ('-k', '-s', '--kill-after', '--signal') and skip < len(args):
                    skip += 1
            if skip < len(args):
                skip += 1  # duration
        elif cmd in ('nice', 'ionice', 'stdbuf', 'chrt', 'taskset'):
            while skip < len(args) and args[skip].startswith('-'):
                fl = args[skip]
                skip += 1
                if fl in ('-n', '-c', '-i', '-o', '-e', '-p') and skip < len(args):
                    skip += 1
        elif cmd in ('nohup', 'time', 'command', 'builtin', 'setsid'):
            while skip < len(args) and args[skip].startswith('-'):
                skip += 1
        rem = rem[1 + skip:]
    return all_envs, [t[0] for t in rem]


def _check_extra_blocked(command: str, extra_blocked: Optional[Iterable[str]]) -> Optional[dict]:
    if not extra_blocked:
        return None
    for raw_pat in extra_blocked:
        pat = str(raw_pat or '').strip()
        if not pat:
            continue
        matched = False
        try:
            if re.search(pat, command, re.IGNORECASE):
                matched = True
        except re.error:
            if pat.lower() in command.lower():
                matched = True
        if matched:
            return _decision('deny', 'critical', f'命中自定义禁止规则: {pat}', matched=pat)
    return None


def _check_secret_token(token: str) -> Optional[dict]:
    s = (token or '').strip()
    if not s:
        return None
    candidates = [s]
    # 处理 --file=/app/.env、if=/etc/shadow、file:///etc/shadow 等形式
    if '=' in s:
        rhs = s.split('=', 1)[1].strip()
        if rhs:
            candidates.append(rhs)
    if s.lower().startswith('file://'):
        candidates.append(s[7:])
    for cand in candidates:
        norm = _norm_path(cand)
        for rx, label in _SECRET_PATH_PATTERNS:
            if rx.search(norm):
                return _decision('deny', 'critical', f'禁止读取或访问敏感密钥/凭证文件 ({label})', matched=cand)
    return None


def _extract_docker_exec_for_hard_deny(cmd: str, args: List[str]) -> Optional[List[str]]:
    """从 docker / docker compose exec 中宽松提取容器内子命令，用于硬拦截递归扫描（即便含 --privileged/-it）。"""
    if cmd == 'docker-compose':
        compose_args = args
        exec_args = None
        is_compose = True
    else:
        i = 0
        while i < len(args) and args[i].startswith('-'):
            fl = args[i]
            i += 1
            if fl in ('-H', '--host', '-c', '--context', '--config', '-l', '--log-level',
                      '--tlscacert', '--tlscert', '--tlskey') and i < len(args):
                i += 1
        if i >= len(args):
            return None
        sub = args[i]
        rest = args[i + 1:]
        if sub == 'exec':
            exec_args = rest
            is_compose = False
            compose_args = None
        elif sub == 'container':
            if rest and rest[0] == 'exec':
                exec_args = rest[1:]
                is_compose = False
                compose_args = None
            else:
                return None
        elif sub == 'compose':
            compose_args = rest
            exec_args = None
            is_compose = True
        else:
            return None

    if compose_args is not None:
        k = 0
        while k < len(compose_args) and compose_args[k].startswith('-'):
            fl = compose_args[k]
            k += 1
            if '=' in fl:
                continue
            if fl in ('-f', '--file', '-p', '--project-name', '--project-directory',
                      '--profile', '--env-file', '--ansi', '--progress') and k < len(compose_args):
                k += 1
        if k >= len(compose_args) or compose_args[k] != 'exec':
            return None
        exec_args = compose_args[k + 1:]

    if not exec_args:
        return None

    val_flags = {'-u', '--user', '-w', '--workdir', '-e', '--env', '--env-file', '--detach-keys'}
    if is_compose:
        val_flags = val_flags | {'--index'}
    j = 0
    while j < len(exec_args):
        a = exec_args[j]
        if a == '--':
            j += 1
            break
        if not a.startswith('-') or a == '-':
            break
        if '=' in a:
            j += 1
            continue
        if a in val_flags:
            j += 2
            continue
        if not a.startswith('--') and len(a) > 1 and a[-1] in ('u', 'w', 'e') and all(c in 'itdTuwe' for c in a[1:]):
            j += 2
            continue
        j += 1
    # exec_args[j] 是容器/服务名，之后为容器内执行的命令 token
    if j + 1 < len(exec_args):
        return exec_args[j + 1:]
    return None


def _check_hard_denylist_subcmd(argv: List[str], redirects: List[Tuple[str, str]], depth: int = 0) -> Optional[dict]:
    # 先检查重定向目标是否指向块设备/系统核心文件
    for op, target in redirects:
        if '>>' in op or '>' in op:
            nt = _norm_path(target)
            for rx in _CRITICAL_REDIRECT_TARGETS:
                if rx.search(nt):
                    return _decision('deny', 'critical', f'禁止重定向写入高危系统路径或块设备: {target}', matched=f'{op} {target}')

    if not argv:
        return None
    cmd = _basename(argv[0])
    args = argv[1:]

    # 1. 磁盘格式化 / 分区破坏 / 擦除
    if cmd in _DISK_DESTRUCTIVE_CMDS or cmd.startswith('mkfs.'):
        return _decision('deny', 'critical', f'禁止执行磁盘格式化/擦除高危命令: {cmd}', matched=cmd)
    if cmd == 'zpool' and args and args[0].lower() == 'destroy':
        return _decision('deny', 'critical', '禁止销毁存储池 (zpool destroy)', matched='zpool destroy')
    if cmd == 'dd':
        for a in args:
            if a.startswith('of='):
                dest = _norm_path(a[3:])
                if dest.startswith('/dev/') and dest != '/dev/null':
                    return _decision('deny', 'critical', f'禁止使用 dd 写入设备: {a}', matched=a)
                if dest.startswith(('/boot', '/proc', '/sys', '/etc/')):
                    return _decision('deny', 'critical', f'禁止使用 dd 写入系统路径: {a}', matched=a)

    # 2. 关机 / 重启 / 停机
    if cmd in _POWER_CMDS:
        return _decision('deny', 'critical', f'禁止执行系统关机/重启命令: {cmd}', matched=cmd)
    if cmd == 'init' and any(a in ('0', '6') for a in args):
        return _decision('deny', 'critical', f'禁止切换系统运行级别至关机/重启: init {" ".join(args)}', matched='init')
    if cmd == 'systemctl':
        pos = [a for a in args if not a.startswith('-')]
        if pos and pos[0] in ('reboot', 'poweroff', 'halt', 'kexec', 'rescue', 'emergency', 'isolate'):
            return _decision('deny', 'critical', f'禁止执行系统电源/紧急切换操作: systemctl {pos[0]}', matched=f'systemctl {pos[0]}')

    # 3. 破坏性 rm
    if cmd == 'rm':
        short_flags = set()
        long_flags = set()
        targets = []
        end_opts = False
        for a in args:
            if not end_opts and a == '--':
                end_opts = True
                continue
            if not end_opts and a.startswith('--'):
                long_flags.add(a.split('=', 1)[0])
                continue
            if not end_opts and a.startswith('-') and len(a) > 1:
                short_flags.update(a[1:])
                continue
            targets.append(a)
        if '--no-preserve-root' in long_flags:
            return _decision('deny', 'critical', '禁止使用 rm --no-preserve-root', matched='--no-preserve-root')
        has_rec = bool({'r', 'R'} & short_flags) or '--recursive' in long_flags
        has_force = 'f' in short_flags or '--force' in long_flags
        for t in targets:
            nt = _norm_path(t)
            if nt in _CRITICAL_ALWAYS_FILES:
                return _decision('deny', 'critical', f'禁止删除系统关键路径: {t}', matched=f'rm {t}')
            if has_rec or has_force:
                if nt in _CRITICAL_PATHS:
                    return _decision('deny', 'critical', f'禁止对系统关键目录执行递归/强制删除: rm ... {t}', matched=f'rm {t}')
                if nt.startswith(('/boot/', '/dev/', '/proc/', '/sys/')):
                    return _decision('deny', 'critical', f'禁止删除系统内核/设备目录内容: {t}', matched=f'rm {t}')

    # 4. 递归 chmod / chown 破坏系统目录
    if cmd in ('chmod', 'chown'):
        has_rec = any(
            a == '--recursive' or (a.startswith('-') and not a.startswith('--') and 'R' in a[1:])
            for a in args
        )
        pos = [a for a in args if not a.startswith('-')]
        # chmod/chown 第一个位置参数通常是权限/属主，后续为路径
        targets = pos[1:] if len(pos) >= 2 else pos
        for t in targets:
            nt = _norm_path(t)
            if (has_rec and nt in _CRITICAL_PATHS) or nt in ('/', '/*'):
                return _decision('deny', 'critical', f'禁止对根目录或系统关键目录执行 {cmd}: {t}', matched=f'{cmd} {t}')

    # 5. 清空 crontab
    if cmd == 'crontab':
        for a in args:
            if a == '-r' or (a.startswith('-') and not a.startswith('--') and 'r' in a[1:]):
                return _decision('deny', 'critical', '禁止清空定时任务 (crontab -r)', matched='crontab -r')

    # 6. 清空/关闭防火墙
    if cmd in ('iptables', 'ip6tables', 'ebtables', 'arptables'):
        for a in args:
            if a in ('-F', '--flush', '-X', '--delete-chain') or (a.startswith('-') and not a.startswith('--') and 'F' in a[1:]):
                return _decision('deny', 'critical', f'禁止清空防火墙规则: {cmd} {a}', matched=f'{cmd} {a}')
    if cmd == 'nft' and 'flush' in args and 'ruleset' in args:
        return _decision('deny', 'critical', '禁止清空 nftables 规则集', matched='nft flush ruleset')
    if cmd == 'ufw' and any(a in ('disable', 'reset') for a in args):
        return _decision('deny', 'critical', '禁止关闭或重置 UFW 防火墙', matched='ufw disable')

    # 7. 账号 / 口令 / sudoers 篡改
    if cmd in _ACCOUNT_TAMPER_CMDS:
        return _decision('deny', 'critical', f'禁止执行系统账号/口令修改命令: {cmd}', matched=cmd)

    # 8. 解释器 -c 内嵌高危命令递归检查（如 bash -c "rm -rf /"）
    if cmd in ('sh', 'bash', 'zsh', 'dash', 'ash', 'ksh') and depth < 3:
        for idx, a in enumerate(args):
            if a == '-c' or (a.startswith('-') and not a.startswith('--') and 'c' in a[1:]):
                if idx + 1 < len(args):
                    inner_hit = _check_hard_denylist_text_and_structure(args[idx + 1], depth=depth + 1)
                    if inner_hit:
                        return inner_hit
                break

    # 9. find -exec/-execdir/-ok/-okdir 内嵌高危命令 & 对系统关键目录的 find -delete
    if cmd == 'find':
        # 9a. find / -delete 或 find /etc -delete 等破坏系统目录
        if any(a.lower() == '-delete' for a in args):
            roots = []
            for a in args:
                if a.startswith('-') or a in ('(', ')', '!', ','):
                    break
                roots.append(a)
            for r in (roots or ['.']):
                nr = _norm_path(r)
                if nr in _CRITICAL_PATHS or nr.startswith(('/boot/', '/dev/', '/proc/', '/sys/')):
                    return _decision('deny', 'critical', f'禁止对系统关键目录执行 find -delete: {r}', matched=f'find {r} -delete')
        # 9b. 检查 -exec/-execdir/-ok/-okdir 后的内嵌子命令（直到 ; 或 +）
        i = 0
        while i < len(args):
            if args[i].lower() in ('-exec', '-execdir', '-ok', '-okdir'):
                j = i + 1
                inner_toks = []
                while j < len(args) and args[j] not in (';', '+'):
                    inner_toks.append((args[j], False))
                    j += 1
                if inner_toks and depth < 3:
                    _, inner_argv = _unwrap_for_hard_deny(inner_toks)
                    inner_hit = _check_hard_denylist_subcmd(inner_argv, [], depth=depth + 1)
                    if inner_hit:
                        return inner_hit
                i = j + 1
                continue
            i += 1

    # 10. xargs 包装的高危命令检查（如 xargs rm -rf /）
    if cmd == 'xargs' and depth < 3:
        skip = 0
        while skip < len(args) and args[skip].startswith('-'):
            fl = args[skip]
            skip += 1
            if fl in ('-a', '-d', '-E', '-e', '-I', '-i', '-L', '-l', '-n', '-P', '-s') and skip < len(args):
                skip += 1
        if skip < len(args):
            _, inner_argv = _unwrap_for_hard_deny([(t, False) for t in args[skip:]])
            inner_hit = _check_hard_denylist_subcmd(inner_argv, [], depth=depth + 1)
            if inner_hit:
                return inner_hit

    # 11. docker / docker compose exec 内嵌高危命令递归检查（即使在 confirm_write 模式也不可绕过）
    if cmd in ('docker', 'docker-compose') and depth < 3:
        inner_tokens = _extract_docker_exec_for_hard_deny(cmd, args)
        if inner_tokens:
            for tok in inner_tokens:
                sec = _check_secret_token(tok)
                if sec:
                    return sec
            _, inner_argv = _unwrap_for_hard_deny([(t, False) for t in inner_tokens])
            inner_hit = _check_hard_denylist_subcmd(inner_argv, [], depth=depth + 1)
            if inner_hit:
                return inner_hit

    return None


def _check_hard_denylist_text_and_structure(
    command: str,
    parsed: Optional[_ParsedCommand] = None,
    extra_blocked: Optional[Iterable[str]] = None,
    depth: int = 0,
) -> Optional[dict]:
    """绝对硬拦截与敏感文件保护（在所有模式下生效，不可绕过）。"""
    # 1. 自定义 extra_blocked
    hit = _check_extra_blocked(command, extra_blocked)
    if hit:
        return hit

    # 2. Fork bomb
    if _FORK_BOMB_RE.search(command):
        return _decision('deny', 'critical', '检测到 Fork 炸弹模式，已硬拦截', matched='fork_bomb')

    # 3. 破坏性 SQL / Redis 指令
    for rx, label in _DESTRUCTIVE_DB_PATTERNS:
        if rx.search(command):
            return _decision('deny', 'critical', f'禁止执行破坏性数据库/缓存指令: {label}', matched=label)

    if parsed is None:
        parsed = _parse_shell(command)

    # 4. 远端下载并管道执行 (curl/wget ... | sh/bash/python/perl/zsh)
    unwrapped_cmds: List[List[str]] = []
    for sub in parsed.subcommands:
        _, argv = _unwrap_for_hard_deny(sub.tokens)
        unwrapped_cmds.append(argv)

    for idx, op in enumerate(parsed.operators):
        if op in ('|', '|&') and idx + 1 < len(unwrapped_cmds):
            left_cmd = _basename(unwrapped_cmds[idx][0]) if unwrapped_cmds[idx] else ''
            right_cmd = _basename(unwrapped_cmds[idx + 1][0]) if unwrapped_cmds[idx + 1] else ''
            if left_cmd in _DOWNLOADERS and right_cmd in _SHELL_INTERPRETERS:
                return _decision(
                    'deny', 'critical',
                    f'禁止远程下载并直接执行脚本 ({left_cmd} | {right_cmd})',
                    matched=f'{left_cmd} | {right_cmd}',
                )

    # 也要拦 sh/bash <(curl ...) 或 sh -c "$(curl ...)"
    for idx, argv in enumerate(unwrapped_cmds):
        if argv and _basename(argv[0]) in _SHELL_INTERPRETERS:
            joined = ' '.join(argv[1:])
            if re.search(r'\b(?:curl|wget)\b', joined):
                return _decision(
                    'deny', 'critical',
                    f'禁止结合下载工具通过解释器执行远程代码: {_basename(argv[0])}',
                    matched=_basename(argv[0]),
                )

    # 5. 逐条子命令硬拦截 + 敏感密钥文件保护
    for sub, argv in zip(parsed.subcommands, unwrapped_cmds):
        hit = _check_hard_denylist_subcmd(argv, sub.redirects, depth=depth)
        if hit:
            return hit
        # 检查所有 token 与重定向目标是否触及敏感密钥文件
        for tok, _ in sub.tokens:
            sec = _check_secret_token(tok)
            if sec:
                return sec
        for _, target in sub.redirects:
            sec = _check_secret_token(target)
            if sec:
                return sec

    # 6. 递归扫描 $(...) / `...` / <(...) 内部的命令，避免 echo $(rm -rf /) 绕过硬拦截
    if depth < 2:
        for inner in parsed.extracted_subs:
            inner_hit = _check_hard_denylist_text_and_structure(inner, depth=depth + 1)
            if inner_hit:
                return inner_hit

    return None


# ---------------- 只读命令精细参数校验 ----------------

def _has_short_flag(args: List[str], chars: str) -> bool:
    target = set(chars)
    for a in args:
        if a == '--':
            break
        if a.startswith('-') and not a.startswith('--') and len(a) > 1:
            if target & set(a[1:]):
                return True
    return False


def _validate_tail(args: List[str]) -> Optional[str]:
    for a in args:
        if a == '--':
            break
        if a in ('-f', '-F', '--follow') or a.startswith('--follow='):
            return 'tail 禁止使用 -f/--follow/-F 持续跟踪（会阻塞超时）'
        if a.startswith('-') and not a.startswith('--') and len(a) > 1:
            # 排除 -50 这类纯数字简写
            if not a[1:].isdigit() and ({'f', 'F'} & set(a[1:])):
                return 'tail 禁止使用 -f/-F 持续跟踪'
    return None


def _validate_top(args: List[str]) -> Optional[str]:
    has_b = False
    has_n = False
    for a in args:
        if a in ('-b', '--batch'):
            has_b = True
        elif a in ('-n', '--iterations') or a.startswith('--iterations='):
            has_n = True
        elif a.startswith('-') and not a.startswith('--') and len(a) > 1:
            if 'b' in a[1:]:
                has_b = True
            if 'n' in a[1:]:
                has_n = True
    if not (has_b and has_n):
        return 'top 必须指定 -b 与 -n（非交互批处理模式，如 top -bn1）'
    return None


def _validate_hostname(args: List[str]) -> Optional[str]:
    for a in args:
        if a in ('-F', '--file'):
            return 'hostname 禁止通过 -F 修改主机名'
        if not a.startswith('-'):
            return 'hostname 只读模式不允许传位置参数（避免修改主机名）'
    return None


def _validate_date(args: List[str]) -> Optional[str]:
    for a in args:
        if a in ('-s', '--set') or a.startswith('--set='):
            return 'date 禁止使用 -s/--set 修改系统时间'
        if a.startswith('-') and not a.startswith('--') and 's' in a[1:]:
            return 'date 禁止使用 -s 修改系统时间'
    return None


def _validate_dmesg(args: List[str]) -> Optional[str]:
    blocked_long = ('--clear', '--read-clear', '--console-off', '--console-on', '--console-level')
    for a in args:
        if a in blocked_long or any(a.startswith(b + '=') for b in blocked_long):
            return f'dmesg 只读模式禁止参数 {a}'
        if a.startswith('-') and not a.startswith('--') and ({'c', 'C', 'D', 'E', 'n'} & set(a[1:])):
            return f'dmesg 只读模式禁止清理或修改控制台级别参数 ({a})'
    return None


def _validate_ip(args: List[str]) -> Optional[str]:
    allowed_obj = {'addr', 'a', 'address', 'route', 'r', 'link', 'l', 'neigh', 'n', 'neighbour', 'rule'}
    mutating_act = {'add', 'del', 'delete', 'change', 'replace', 'set', 'flush', 'up', 'down', 'append', 'prepend', 'save', 'restore'}
    pos = []
    skip_next = False
    for a in args:
        if skip_next:
            skip_next = False
            continue
        if a in ('-n', '-netns', '-b', '-batch', '-f', '-family'):
            if a in ('-b', '-batch'):
                return 'ip 禁止批处理模式 (-b/-batch)'
            skip_next = True
            continue
        if a.startswith('-'):
            continue
        pos.append(a.lower())
    if not pos or pos[0] not in allowed_obj:
        return 'ip 只读模式仅允许 addr/route/link/neigh 查询'
    if any(p in mutating_act for p in pos[1:]):
        return f'ip 只读模式禁止变更子命令: {" ".join(pos)}'
    return None


def _validate_ifconfig(args: List[str]) -> Optional[str]:
    pos = [a for a in args if not a.startswith('-')]
    if len(pos) > 1:
        return 'ifconfig 只读模式最多允许指定 1 个网卡名'
    if pos and pos[0].lower() in ('up', 'down', 'add', 'del', 'mtu', 'netmask'):
        return f'ifconfig 禁止修改网络配置: {pos[0]}'
    return None


def _validate_ping(args: List[str]) -> Optional[str]:
    has_c = False
    for a in args:
        if a == '-c' or (a.startswith('-c') and len(a) > 2):
            has_c = True
            break
    if not has_c:
        return 'ping 必须指定 -c 次数（防止无限阻塞）'
    return None


def _validate_curl(args: List[str]) -> Optional[str]:
    blocked_long_prefix = (
        '--data', '--form', '--upload-file', '--json', '--config',
        '--remote-name', '--cookie-jar', '--trace', '--dump-header',
    )
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a.lower().startswith('file://'):
            return 'curl 禁止使用 file:// 协议读取本地文件'
        if a in ('-X', '--request'):
            if i + 1 >= n:
                return 'curl -X 缺少请求方法'
            method = args[i + 1].upper()
            if method not in ('GET', 'HEAD', 'OPTIONS'):
                return f'curl 只读模式禁止 HTTP 方法: {method}'
            i += 2
            continue
        if a.startswith('--request='):
            method = a.split('=', 1)[1].upper()
            if method not in ('GET', 'HEAD', 'OPTIONS'):
                return f'curl 只读模式禁止 HTTP 方法: {method}'
            i += 1
            continue
        if a.startswith('-X') and len(a) > 2:
            method = a[2:].upper()
            if method not in ('GET', 'HEAD', 'OPTIONS'):
                return f'curl 只读模式禁止 HTTP 方法: {method}'
            i += 1
            continue
        if a in ('-o', '--output'):
            if i + 1 >= n or _norm_path(args[i + 1]) != '/dev/null':
                return 'curl 只读模式禁止使用 -o/--output 写入文件（仅允许 /dev/null）'
            i += 2
            continue
        if a.startswith('--output='):
            if _norm_path(a.split('=', 1)[1]) != '/dev/null':
                return 'curl 只读模式禁止使用 --output 写入文件（仅允许 /dev/null）'
            i += 1
            continue
        if a.startswith('-o') and len(a) > 2:
            if _norm_path(a[2:]) != '/dev/null':
                return 'curl 只读模式禁止使用 -o 写入文件（仅允许 /dev/null）'
            i += 1
            continue
        if a in ('-d', '-F', '-T', '-O', '-K', '-c', '-D'):
            return f'curl 只读模式禁止写入/提交参数: {a}'
        if any(a == p or a.startswith(p + '=') for p in blocked_long_prefix):
            return f'curl 只读模式禁止写入/提交参数: {a}'
        if a.startswith('-') and not a.startswith('--') and len(a) > 1:
            flags = a[1:]
            for bad in ('d', 'F', 'T', 'O', 'K', 'c', 'D'):
                if bad in flags:
                    return f'curl 只读模式禁止写入/提交参数: -{bad}'
            if 'o' in flags:
                # 组合短参含 -o（如 -so /tmp/a）
                pos_o = flags.index('o')
                rest = flags[pos_o + 1:]
                target = rest if rest else (args[i + 1] if i + 1 < n else '')
                if _norm_path(target) != '/dev/null':
                    return 'curl 只读模式禁止使用 -o 写入文件（仅允许 /dev/null）'
                if not rest:
                    i += 2
                    continue
        i += 1
    return None


def _validate_sort(args: List[str]) -> Optional[str]:
    for a in args:
        if a == '--':
            break
        if a in ('-o', '--output') or a.startswith('--output='):
            return 'sort 只读模式禁止使用 -o/--output 写入文件'
        if a.startswith('-') and not a.startswith('--') and 'o' in a[1:]:
            return 'sort 只读模式禁止使用 -o 写入文件'
    return None


def _validate_uniq(args: List[str]) -> Optional[str]:
    pos = []
    skip_next = False
    for a in args:
        if skip_next:
            skip_next = False
            continue
        if a in ('-f', '-s', '-w'):
            skip_next = True
            continue
        if a.startswith('-'):
            continue
        pos.append(a)
    if len(pos) >= 2:
        return 'uniq 只读模式禁止指定输出文件参数'
    return None


def _validate_rg(args: List[str]) -> Optional[str]:
    for a in args:
        if a in ('--pre', '--pre-glob') or a.startswith('--pre='):
            return 'rg 禁止使用 --pre 外部预处理器'
    return None


def _validate_find(args: List[str]) -> Optional[str]:
    blocked = {'-exec', '-execdir', '-ok', '-okdir', '-delete', '-fls'}
    for a in args:
        al = a.lower()
        if al in blocked or al.startswith('-fprint'):
            return f'find 只读模式禁止执行/删除/写文件动作: {a}'
    return None


def _validate_awk(args: List[str]) -> Optional[str]:
    for a in args:
        if a in ('-i', '--include') or a.startswith('--include='):
            return 'awk 禁止加载外部扩展/原地修改 (-i)'
        low = a.lower()
        if re.search(r'\bsystem\s*\(', low) or re.search(r'\bgetline\b', low):
            return 'awk 只读模式禁止 system() 或 getline 调用'
        if '>' in a or '|' in a:
            return 'awk 只读模式禁止管道或文件输出重定向'
    return None


def _sed_script_is_dangerous(script: str) -> Optional[str]:
    """结构化扫描 sed 脚本语句，拦截 w/W/e/r/R 命令及 s/// 中的 e/w/W 标志。"""
    s = script or ''
    i = 0
    n = len(s)

    def skip_ws(pos: int) -> int:
        while pos < n and s[pos] in ' \t':
            pos += 1
        return pos

    def skip_delimited(pos: int, delim: str, count: int) -> int:
        seps = 0
        while pos < n and seps < count:
            if s[pos] == '\\':
                pos += 2
                continue
            if s[pos] == delim:
                seps += 1
            pos += 1
        return pos

    while i < n:
        i = skip_ws(i)
        if i >= n:
            break
        if s[i] in ';\n{}':
            i += 1
            continue
        if s[i] == '#':
            nl = s.find('\n', i)
            if nl == -1:
                break
            i = nl + 1
            continue

        # 跳过地址部分（数字、$、~、+、,、!、/regex/、\cregexc）
        while i < n:
            i = skip_ws(i)
            if i >= n:
                break
            ch = s[i]
            if ch.isdigit() or ch in '$~+,!':
                i += 1
                continue
            if ch == '/':
                i = skip_delimited(i + 1, '/', 1)
                # 可选正则修饰符 I/M
                while i < n and s[i] in 'IM':
                    i += 1
                continue
            if ch == '\\' and i + 1 < n and s[i + 1] not in ' \t\n':
                delim = s[i + 1]
                i = skip_delimited(i + 2, delim, 1)
                while i < n and s[i] in 'IM':
                    i += 1
                continue
            break

        i = skip_ws(i)
        if i >= n or s[i] in ';\n{}':
            continue

        cmd = s[i]
        if cmd in ('w', 'W', 'e', 'r', 'R'):
            return f'sed 只读模式禁止 {cmd} 写文件/读外部文件/执行命令'
        if cmd in ('s', 'y'):
            if i + 1 >= n:
                break
            delim = s[i + 1]
            pos = skip_delimited(i + 2, delim, 2)
            # 扫描替换标志直到命令边界
            while pos < n and s[pos] not in ';\n}':
                if cmd == 's' and s[pos] in ('e', 'w', 'W'):
                    return f'sed 替换标志禁止包含 {s[pos]}（写文件或执行命令）'
                pos += 1
            i = pos
            continue
        # 其他只读/行控制命令跳到下一语句分隔符
        while i < n and s[i] not in ';\n}':
            if s[i] == '\\':
                i += 2
                continue
            i += 1
    return None


def _validate_sed(args: List[str]) -> Optional[str]:
    scripts = []
    i = 0
    n = len(args)
    expect_expr = False
    while i < n:
        a = args[i]
        if expect_expr:
            scripts.append(a)
            expect_expr = False
            i += 1
            continue
        if a in ('-i', '--in-place') or a.startswith('--in-place=') or a.startswith('-i'):
            return 'sed 只读模式禁止 -i/--in-place 原地修改文件'
        if a in ('-f', '--file') or a.startswith('--file='):
            return 'sed 只读模式禁止 -f/--file 加载外部脚本文件'
        if a in ('-e', '--expression'):
            expect_expr = True
            i += 1
            continue
        if a.startswith('--expression='):
            scripts.append(a.split('=', 1)[1])
            i += 1
            continue
        if a.startswith('-') and not a.startswith('--') and len(a) > 1:
            if 'i' in a[1:]:
                return 'sed 只读模式禁止 -i 原地修改文件'
            if 'f' in a[1:]:
                return 'sed 只读模式禁止 -f 加载外部脚本文件'
            if 'e' in a[1:]:
                pos_e = a.index('e', 1)
                if pos_e + 1 < len(a):
                    scripts.append(a[pos_e + 1:])
                else:
                    expect_expr = True
            i += 1
            continue
        if not scripts:
            scripts.append(a)
        i += 1
    for sc in scripts:
        err = _sed_script_is_dangerous(sc)
        if err:
            return err
    return None


def _validate_systemctl(args: List[str]) -> Optional[str]:
    allowed = {
        'status', 'is-active', 'is-enabled', 'is-failed',
        'list-units', 'list-unit-files', 'list-timers', 'list-sockets',
        'cat', 'show',
    }
    pos = []
    skip_next = False
    for a in args:
        if skip_next:
            skip_next = False
            continue
        if a in ('-t', '--type', '-n', '--lines', '-p', '--property', '--state', '-H', '--host', '-M', '--machine'):
            skip_next = True
            continue
        if a.startswith('-'):
            continue
        pos.append(a)
    if not pos or pos[0] not in allowed:
        sub = pos[0] if pos else '(空)'
        return f'systemctl 只读模式不允许子命令: {sub}'
    return None


def _validate_journalctl(args: List[str]) -> Optional[str]:
    blocked_prefixes = ('--follow', '--rotate', '--vacuum', '--flush', '--relinquish-var', '--sync', '--setup-keys', '--update-catalog')
    for a in args:
        if a == '-f' or any(a == p or a.startswith(p + '=') for p in blocked_prefixes):
            return f'journalctl 只读模式禁止参数: {a}'
        if a.startswith('-') and not a.startswith('--') and 'f' in a[1:]:
            return f'journalctl 只读模式禁止持续跟踪参数: {a}'
    return None


def _validate_service(args: List[str]) -> Optional[str]:
    if args == ['--status-all']:
        return None
    pos = [a for a in args if not a.startswith('-')]
    if len(pos) >= 2 and pos[1] == 'status':
        return None
    return 'service 只读模式仅允许 status 查询（如 service nginx status）'


def _validate_supervisorctl(args: List[str]) -> Optional[str]:
    allowed = {'status', 'pid', 'tail', 'avail', 'version'}
    pos = []
    skip_next = False
    for a in args:
        if skip_next:
            skip_next = False
            continue
        if a in ('-c', '--configuration', '-s', '--serverurl', '-u', '--username', '-p', '--password'):
            skip_next = True
            continue
        if a.startswith('-'):
            continue
        pos.append(a)
    if not pos or pos[0] not in allowed:
        return f'supervisorctl 只读模式仅允许 status/pid/tail'
    if pos[0] == 'tail' and _has_short_flag(args, 'f'):
        return 'supervisorctl tail 禁止使用 -f 持续跟踪'
    return None


def _validate_pm2(args: List[str]) -> Optional[str]:
    allowed = {'list', 'ls', 'status', 'jlist', 'info', 'describe', 'show'}
    pos = [a for a in args if not a.startswith('-')]
    if not pos or pos[0] not in allowed:
        return 'pm2 只读模式仅允许 list/ls/status/jlist/info/describe/show'
    return None


_SQL_ALLOWED_STARTS = frozenset({'SELECT', 'SHOW', 'DESCRIBE', 'DESC', 'EXPLAIN', 'WITH'})

_SQL_FORBIDDEN_PHRASES = (
    (re.compile(r'\bINTO\s+OUTFILE\b', re.I), 'INTO OUTFILE'),
    (re.compile(r'\bINTO\s+DUMPFILE\b', re.I), 'INTO DUMPFILE'),
    (re.compile(r'\bFOR\s+UPDATE\b', re.I), 'FOR UPDATE'),
    (re.compile(r'\bLOCK\s+IN\s+SHARE\s+MODE\b', re.I), 'LOCK IN SHARE MODE'),
)

_SQL_FORBIDDEN_KEYWORDS = (
    'INSERT', 'UPDATE', 'DELETE', 'REPLACE', 'DROP', 'ALTER', 'TRUNCATE',
    'CREATE', 'GRANT', 'REVOKE', 'SET', 'CALL', 'PREPARE', 'EXECUTE',
    'DEALLOCATE', 'LOCK', 'UNLOCK', 'FLUSH', 'RESET', 'PURGE', 'KILL',
    'SHUTDOWN', 'INSTALL', 'UNINSTALL', 'LOAD', 'LOAD_FILE', 'COPY',
    'VACUUM', 'ATTACH', 'DETACH', 'MERGE', 'HANDLER', 'RENAME',
    # 额外拦截危险的数据库服务端文件读写/管理函数
    'PG_READ_FILE', 'PG_READ_BINARY_FILE', 'PG_LS_DIR', 'PG_STAT_FILE',
    'LO_IMPORT', 'LO_EXPORT', 'PG_TERMINATE_BACKEND', 'PG_CANCEL_BACKEND',
    'PG_RELOAD_CONF', 'PG_ROTATE_LOGFILE', 'SET_CONFIG',
)
_SQL_FORBIDDEN_KW_RE = re.compile(
    r'\b(' + '|'.join(_SQL_FORBIDDEN_KEYWORDS) + r')\b',
    re.I,
)
_SQL_SHOW_CREATE_RE = re.compile(
    r'^SHOW\s+CREATE\s+(?:TABLE|VIEW|DATABASE|SCHEMA|TRIGGER|FUNCTION|PROCEDURE|EVENT|USER)\b',
    re.I,
)
_SQL_DOLLAR_TAG_RE = re.compile(r'\$([A-Za-z_][A-Za-z0-9_]*)?\$')


def _check_readonly_sql(sql: str, dialect: str = 'generic') -> Optional[str]:
    """严格校验 SQL 文本是否为纯只读查询语句。合法返回 None，非法返回中文错误说明。"""
    if not isinstance(sql, str) or not sql.strip():
        return 'SQL 查询语句不能为空'

    use_backslash = dialect in ('mysql', 'mariadb', 'clickhouse', 'generic')
    n = len(sql)
    i = 0
    stmts: List[str] = []
    buf: List[str] = []

    while i < n:
        ch = sql[i]

        # 1. 单引号字符串字面量（跳过内容，不误匹配其中的关键字/分号/注释符号）
        if ch == "'":
            is_pg_estr = (
                dialect == 'psql'
                and i > 0
                and sql[i - 1] in ('E', 'e')
                and (i == 1 or not (sql[i - 2].isalnum() or sql[i - 2] == '_'))
            )
            allow_bs = use_backslash or is_pg_estr
            j = i + 1
            closed = False
            while j < n:
                if allow_bs and sql[j] == '\\':
                    if j + 1 >= n:
                        return 'SQL 存在未闭合的单引号转义'
                    j += 2
                    continue
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    i = j + 1
                    closed = True
                    break
                j += 1
            if not closed:
                return 'SQL 存在未闭合的单引号字符串'
            buf.append(' __STR__ ')
            continue

        # 2. 双引号字面量/标识符
        if ch == '"':
            j = i + 1
            closed = False
            while j < n:
                if use_backslash and sql[j] == '\\':
                    if j + 1 >= n:
                        return 'SQL 存在未闭合的双引号转义'
                    j += 2
                    continue
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    i = j + 1
                    closed = True
                    break
                j += 1
            if not closed:
                return 'SQL 存在未闭合的双引号字符串'
            buf.append(' __STR__ ')
            continue

        # 3. 反引号标识符（MySQL/SQLite/ClickHouse）
        if ch == '`':
            j = i + 1
            closed = False
            while j < n:
                if sql[j] == '`':
                    if j + 1 < n and sql[j + 1] == '`':
                        j += 2
                        continue
                    i = j + 1
                    closed = True
                    break
                j += 1
            if not closed:
                return 'SQL 存在未闭合的反引号标识符'
            buf.append(' __ID__ ')
            continue

        # 4. PostgreSQL 美元引号字符串 $tag$...$tag$
        if ch == '$':
            m = _SQL_DOLLAR_TAG_RE.match(sql, i)
            if m:
                tag = m.group(0)
                end = sql.find(tag, m.end())
                if end == -1:
                    return 'SQL 存在未闭合的美元引号字符串'
                i = end + len(tag)
                buf.append(' __STR__ ')
                continue

        # 5. 块注释 /* ... */（严格拦截 MySQL/MariaDB 可执行注释 /*! ... */ 与 /*M! ... */）
        if ch == '/' and i + 1 < n and sql[i + 1] == '*':
            if i + 2 < n and sql[i + 2] == '!':
                return 'SQL 禁止使用 MySQL 可执行注释 (/*!...*/)'
            if i + 3 < n and sql[i + 2] in ('M', 'm') and sql[i + 3] == '!':
                return 'SQL 禁止使用 MariaDB 可执行注释 (/*M!...*/)'
            end = sql.find('*/', i + 2)
            if end == -1:
                return 'SQL 存在未闭合的块注释'
            i = end + 2
            buf.append(' ')
            continue

        # 6. 单行注释 -- ... 与 # ...
        if ch == '-' and i + 1 < n and sql[i + 1] == '-':
            nl = sql.find('\n', i + 2)
            i = n if nl == -1 else nl + 1
            buf.append(' ')
            continue

        if ch == '#':
            nl = sql.find('\n', i + 1)
            i = n if nl == -1 else nl + 1
            buf.append(' ')
            continue

        # 7. 引号外反斜杠（阻断 mysql/psql 元命令如 \!、\.、\T、\i、\o、\g、\copy 等；仅允许 MySQL 竖排结束符 \G）
        if ch == '\\':
            if (
                dialect in ('mysql', 'mariadb', 'generic')
                and i + 1 < n
                and sql[i + 1] == 'G'
                and (i + 2 == n or sql[i + 2] in ' \t\r\n;')
            ):
                stmts.append(''.join(buf).strip())
                buf = []
                i += 2
                continue
            return 'SQL 禁止使用客户端反斜杠元命令'

        # 8. 语句分隔符 ;
        if ch == ';':
            stmts.append(''.join(buf).strip())
            buf = []
            i += 1
            continue

        buf.append(ch)
        i += 1

    stmts.append(''.join(buf).strip())
    while stmts and not stmts[-1]:
        stmts.pop()
    if not stmts:
        return 'SQL 查询语句不能为空'
    if any(not s for s in stmts):
        return 'SQL 包含空语句段'

    for stmt in stmts:
        m = re.match(r'^([A-Za-z_][A-Za-z0-9_]*)\b', stmt)
        if not m:
            return f'SQL 语句必须以只读关键字开头: {stmt[:40]}'
        first_kw = m.group(1).upper()
        if first_kw not in _SQL_ALLOWED_STARTS:
            return f'SQL 只读模式不允许以 {first_kw} 开头的语句'

        for rx, phrase in _SQL_FORBIDDEN_PHRASES:
            if rx.search(stmt):
                return f'SQL 只读模式禁止包含 {phrase}'

        check_stmt = stmt
        if _SQL_SHOW_CREATE_RE.match(stmt):
            check_stmt = re.sub(r'^SHOW\s+CREATE\b', 'SHOW __META__', stmt, count=1, flags=re.I)

        kw_hit = _SQL_FORBIDDEN_KW_RE.search(check_stmt)
        if kw_hit:
            return f'SQL 只读模式禁止变更/危险关键字: {kw_hit.group(1).upper()}'

    return None


def _check_arg_var(arg_vars: Optional[List[Tuple[bool, bool]]], idx: int, allow_var: bool, label: str) -> Optional[str]:
    if arg_vars is None or idx >= len(arg_vars):
        return None
    has_var, vars_clean = arg_vars[idx]
    if not has_var:
        return None
    if not vars_clean:
        return f'{label} 仅允许简单环境变量引用 ($VAR / ${{VAR}})'
    if not allow_var:
        return f'{label} 禁止在查询语句或非连接参数中展开环境变量'
    return None


def _validate_mysql(args: List[str], arg_vars: Optional[List[Tuple[bool, bool]]] = None) -> Optional[str]:
    blocked_long = {
        '--force', '--file', '--init-command', '--output', '--tee',
        '--pager', '--defaults-file', '--defaults-extra-file',
        '--defaults-group-suffix', '--login-path', '--local-infile',
        '--enable-local-infile', '--print-defaults', '--delimiter',
    }
    val_long = {
        '--host', '--port', '--user', '--password', '--database', '--socket',
        '--protocol', '--default-character-set', '--ssl-mode',
        '--connect-timeout', '--max-allowed-packet',
    }
    bool_long = {
        '--batch', '--silent', '--raw', '--table', '--vertical', '--html', '--xml',
        '--skip-column-names', '--column-names', '--no-auto-rehash',
        '--skip-pager', '--disable-pager', '--ssl', '--skip-ssl',
        '--ssl-verify-server-cert', '--quick', '--unbuffered', '--verbose',
        '--show-warnings', '--binary-as-hex', '--no-defaults',
    }
    val_short = {'h', 'P', 'u', 'D', 'S'}
    bool_short = {'N', 'B', 's', 'r', 't', 'E', 'H', 'X', 'A', 'q', 'n', 'v'}
    blocked_short = {'f', 'o', 'L'}

    queries: List[str] = []
    pos_args: List[str] = []
    i = 0
    n = len(args)

    while i < n:
        a = args[i]
        if a == '--':
            i += 1
            while i < n:
                err = _check_arg_var(arg_vars, i, allow_var=True, label='mysql')
                if err:
                    return err
                pos_args.append(args[i])
                i += 1
            break

        if a.startswith('--'):
            opt, has_eq, val = a.partition('=')
            if opt in blocked_long:
                return f'mysql 只读模式禁止参数: {opt}'
            if opt == '--execute':
                if has_eq:
                    err = _check_arg_var(arg_vars, i, allow_var=False, label='mysql --execute')
                    if err:
                        return err
                    queries.append(val)
                    i += 1
                else:
                    if i + 1 >= n:
                        return 'mysql --execute 缺少 SQL 参数'
                    err = _check_arg_var(arg_vars, i, allow_var=False, label='mysql') or _check_arg_var(arg_vars, i + 1, allow_var=False, label='mysql --execute')
                    if err:
                        return err
                    queries.append(args[i + 1])
                    i += 2
                continue
            if opt in val_long:
                if has_eq:
                    err = _check_arg_var(arg_vars, i, allow_var=True, label=f'mysql {opt}')
                    if err:
                        return err
                    i += 1
                else:
                    if opt == '--password':
                        return 'mysql --password 须使用 --password=... 形式，禁止交互式提示'
                    if i + 1 >= n:
                        return f'mysql {opt} 缺少参数值'
                    err = _check_arg_var(arg_vars, i, allow_var=False, label='mysql') or _check_arg_var(arg_vars, i + 1, allow_var=True, label=f'mysql {opt}')
                    if err:
                        return err
                    i += 2
                continue
            if opt in bool_long and not has_eq:
                err = _check_arg_var(arg_vars, i, allow_var=False, label='mysql')
                if err:
                    return err
                i += 1
                continue
            return f'mysql 只读模式禁止参数: {opt}'

        if a.startswith('-') and len(a) > 1:
            flags = a[1:]
            k = 0
            consumed_next = False
            while k < len(flags):
                c = flags[k]
                if c in blocked_short:
                    return f'mysql 只读模式禁止参数: -{c}'
                if c == 'e':
                    rest_val = flags[k + 1:]
                    if rest_val:
                        err = _check_arg_var(arg_vars, i, allow_var=False, label='mysql -e')
                        if err:
                            return err
                        queries.append(rest_val)
                    else:
                        if i + 1 >= n:
                            return 'mysql -e 缺少 SQL 参数'
                        err = _check_arg_var(arg_vars, i, allow_var=False, label='mysql') or _check_arg_var(arg_vars, i + 1, allow_var=False, label='mysql -e')
                        if err:
                            return err
                        queries.append(args[i + 1])
                        consumed_next = True
                    break
                if c == 'p':
                    rest_val = flags[k + 1:]
                    if not rest_val:
                        return 'mysql -p 须紧贴密码或变量（如 -p"$MYSQL_ROOT_PASSWORD"），禁止无值交互提示'
                    err = _check_arg_var(arg_vars, i, allow_var=True, label='mysql -p')
                    if err:
                        return err
                    break
                if c in val_short:
                    rest_val = flags[k + 1:]
                    if rest_val:
                        err = _check_arg_var(arg_vars, i, allow_var=True, label=f'mysql -{c}')
                        if err:
                            return err
                    else:
                        if i + 1 >= n:
                            return f'mysql -{c} 缺少参数值'
                        err = _check_arg_var(arg_vars, i, allow_var=False, label='mysql') or _check_arg_var(arg_vars, i + 1, allow_var=True, label=f'mysql -{c}')
                        if err:
                            return err
                        consumed_next = True
                    break
                if c in bool_short:
                    err = _check_arg_var(arg_vars, i, allow_var=False, label='mysql')
                    if err:
                        return err
                    k += 1
                    continue
                return f'mysql 只读模式禁止参数: -{c}'
            i += 2 if consumed_next else 1
            continue

        # 位置参数: 最多允许 1 个数据库名
        err = _check_arg_var(arg_vars, i, allow_var=True, label='mysql')
        if err:
            return err
        pos_args.append(a)
        i += 1

    if len(pos_args) > 1:
        return 'mysql 只读模式最多允许指定 1 个数据库名'
    if pos_args:
        db = pos_args[0]
        if db.lower() == 'source' or db.startswith('\\') or any(c in db for c in ' \t\n;'):
            return f'mysql 非法数据库名参数: {db}'
    if not queries:
        return 'mysql 只读模式必须通过 -e/--execute 指定内联查询'
    for q in queries:
        err = _check_readonly_sql(q, dialect='mysql')
        if err:
            return err
    return None


def _validate_psql(args: List[str], arg_vars: Optional[List[Tuple[bool, bool]]] = None) -> Optional[str]:
    blocked_long = {
        '--file', '--output', '--log-file', '--init-command', '--tee',
        '--set', '--variable', '--pset', '--password',
    }
    conn_val_long = {'--host', '--port', '--username', '--dbname'}
    fmt_val_long = {'--field-separator', '--record-separator', '--table-attr'}
    bool_long = {
        '--no-password', '--no-psqlrc', '--no-align', '--tuples-only',
        '--expanded', '--quiet', '--html', '--csv', '--echo-all',
        '--echo-errors', '--echo-queries', '--no-readline',
        '--single-transaction', '--single-line',
        '--field-separator-zero', '--record-separator-zero',
    }
    conn_val_short = {'h', 'p', 'U', 'd'}
    fmt_val_short = {'F', 'R', 'T'}
    bool_short = {'w', 'X', 'A', 't', 'x', 'q', 'H', 'a', 'b', 'e', 'n', '1', 'S', 'z', '0'}
    blocked_short = {'f', 'o', 'L', 'v', 'P', 'W'}

    queries: List[str] = []
    pos_args: List[str] = []
    i = 0
    n = len(args)

    while i < n:
        a = args[i]
        if a == '--':
            i += 1
            while i < n:
                err = _check_arg_var(arg_vars, i, allow_var=True, label='psql')
                if err:
                    return err
                pos_args.append(args[i])
                i += 1
            break

        if a.startswith('--'):
            opt, has_eq, val = a.partition('=')
            if opt in blocked_long:
                return f'psql 只读模式禁止参数: {opt}'
            if opt == '--command':
                if has_eq:
                    err = _check_arg_var(arg_vars, i, allow_var=False, label='psql --command')
                    if err:
                        return err
                    queries.append(val)
                    i += 1
                else:
                    if i + 1 >= n:
                        return 'psql --command 缺少 SQL 参数'
                    err = _check_arg_var(arg_vars, i, allow_var=False, label='psql') or _check_arg_var(arg_vars, i + 1, allow_var=False, label='psql --command')
                    if err:
                        return err
                    queries.append(args[i + 1])
                    i += 2
                continue
            if opt in conn_val_long or opt in fmt_val_long:
                allow_v = opt in conn_val_long
                if has_eq:
                    err = _check_arg_var(arg_vars, i, allow_var=allow_v, label=f'psql {opt}')
                    if err:
                        return err
                    i += 1
                else:
                    if i + 1 >= n:
                        return f'psql {opt} 缺少参数值'
                    err = _check_arg_var(arg_vars, i, allow_var=False, label='psql') or _check_arg_var(arg_vars, i + 1, allow_var=allow_v, label=f'psql {opt}')
                    if err:
                        return err
                    i += 2
                continue
            if opt in bool_long and not has_eq:
                err = _check_arg_var(arg_vars, i, allow_var=False, label='psql')
                if err:
                    return err
                i += 1
                continue
            return f'psql 只读模式禁止参数: {opt}'

        if a.startswith('-') and len(a) > 1:
            flags = a[1:]
            k = 0
            consumed_next = False
            while k < len(flags):
                c = flags[k]
                if c in blocked_short:
                    return f'psql 只读模式禁止参数: -{c}'
                if c == 'c':
                    rest_val = flags[k + 1:]
                    if rest_val:
                        err = _check_arg_var(arg_vars, i, allow_var=False, label='psql -c')
                        if err:
                            return err
                        queries.append(rest_val)
                    else:
                        if i + 1 >= n:
                            return 'psql -c 缺少 SQL 参数'
                        err = _check_arg_var(arg_vars, i, allow_var=False, label='psql') or _check_arg_var(arg_vars, i + 1, allow_var=False, label='psql -c')
                        if err:
                            return err
                        queries.append(args[i + 1])
                        consumed_next = True
                    break
                if c in conn_val_short or c in fmt_val_short:
                    allow_v = c in conn_val_short
                    rest_val = flags[k + 1:]
                    if rest_val:
                        err = _check_arg_var(arg_vars, i, allow_var=allow_v, label=f'psql -{c}')
                        if err:
                            return err
                    else:
                        if i + 1 >= n:
                            return f'psql -{c} 缺少参数值'
                        err = _check_arg_var(arg_vars, i, allow_var=False, label='psql') or _check_arg_var(arg_vars, i + 1, allow_var=allow_v, label=f'psql -{c}')
                        if err:
                            return err
                        consumed_next = True
                    break
                if c in bool_short:
                    err = _check_arg_var(arg_vars, i, allow_var=False, label='psql')
                    if err:
                        return err
                    k += 1
                    continue
                return f'psql 只读模式禁止参数: -{c}'
            i += 2 if consumed_next else 1
            continue

        err = _check_arg_var(arg_vars, i, allow_var=True, label='psql')
        if err:
            return err
        pos_args.append(a)
        i += 1

    if len(pos_args) > 2:
        return 'psql 只读模式位置参数过多'
    for p in pos_args:
        if p.lower() == 'source' or p.startswith('\\') or ';' in p:
            return f'psql 非法连接参数: {p}'
    if not queries:
        return 'psql 只读模式必须通过 -c/--command 指定内联查询'
    for q in queries:
        err = _check_readonly_sql(q, dialect='psql')
        if err:
            return err
    return None


def _validate_sqlite3(args: List[str], arg_vars: Optional[List[Tuple[bool, bool]]] = None) -> Optional[str]:
    bool_flags = {
        'readonly', 'header', 'noheader', 'column', 'csv', 'json', 'line',
        'list', 'markdown', 'table', 'box', 'ascii', 'html', 'quote',
        'bail', 'batch', 'noinit', 'safe', 'tabs',
    }
    val_flags = {'separator', 'newline', 'nullvalue', 'width'}
    blocked_flags = {
        'init', 'cmd', 'f', 'file', 'init-command', 'o', 'output',
        'tee', 'L', 'append', 'deserialize', 'zip',
    }

    pos_args: List[Tuple[str, int]] = []
    i = 0
    n = len(args)

    while i < n:
        a = args[i]
        if a == '--':
            i += 1
            while i < n:
                pos_args.append((args[i], i))
                i += 1
            break
        if a.startswith('-') and len(a) > 1:
            err = _check_arg_var(arg_vars, i, allow_var=False, label='sqlite3')
            if err:
                return err
            name = a.lstrip('-')
            opt_name, has_eq, _ = name.partition('=')
            if opt_name in blocked_flags:
                return f'sqlite3 只读模式禁止参数: {a}'
            if opt_name in bool_flags and not has_eq:
                i += 1
                continue
            if opt_name in val_flags:
                if has_eq:
                    i += 1
                else:
                    if i + 1 >= n:
                        return f'sqlite3 {a} 缺少参数值'
                    err2 = _check_arg_var(arg_vars, i + 1, allow_var=False, label='sqlite3')
                    if err2:
                        return err2
                    i += 2
                continue
            return f'sqlite3 只读模式禁止参数: {a}'

        pos_args.append((a, i))
        i += 1

    if len(pos_args) != 2:
        return 'sqlite3 只读模式必须精确提供 <db_path> 与 <SQL> 两个位置参数'

    (db_path, db_idx), (sql_text, sql_idx) = pos_args
    err = _check_arg_var(arg_vars, db_idx, allow_var=False, label='sqlite3') or _check_arg_var(arg_vars, sql_idx, allow_var=False, label='sqlite3')
    if err:
        return err
    sec = _check_secret_token(db_path)
    if sec:
        return sec['reason']
    if db_path.lower().startswith('file:') and re.search(r'(?:^|[?&])mode=rw', db_path, re.I):
        return 'sqlite3 只读模式禁止可写 URI 参数'
    for ln in sql_text.splitlines():
        if ln.lstrip().startswith('.'):
            return 'sqlite3 只读模式禁止点号元命令（如 .shell/.output/.read）'
    return _check_readonly_sql(sql_text, dialect='sqlite')


def _validate_clickhouse_client(args: List[str], arg_vars: Optional[List[Tuple[bool, bool]]] = None) -> Optional[str]:
    blocked_long = {
        '--file', '--queries-file', '--init-command', '--output',
        '--tee', '--config-file', '--external',
    }
    conn_val_long = {'--host', '--port', '--user', '--password', '--database'}
    other_val_long = {
        '--format', '--connect_timeout', '--receive_timeout', '--send_timeout',
        '--max_execution_time', '--max_result_rows', '--limit', '--readonly',
    }
    bool_long = {'--secure', '--time', '--vertical', '--no-warnings', '--stacktrace', '--multiline'}
    conn_val_short = {'h', 'u', 'd'}
    bool_short = {'s', 't', 'E', 'm'}
    blocked_short = {'f', 'o', 'L', 'C'}

    queries: List[str] = []
    i = 0
    n = len(args)

    while i < n:
        a = args[i]
        if a.startswith('--'):
            opt, has_eq, val = a.partition('=')
            if opt in blocked_long:
                return f'clickhouse-client 只读模式禁止参数: {opt}'
            if opt == '--query':
                if has_eq:
                    err = _check_arg_var(arg_vars, i, allow_var=False, label='clickhouse-client --query')
                    if err:
                        return err
                    queries.append(val)
                    i += 1
                else:
                    if i + 1 >= n:
                        return 'clickhouse-client --query 缺少 SQL 参数'
                    err = _check_arg_var(arg_vars, i, allow_var=False, label='clickhouse-client') or _check_arg_var(arg_vars, i + 1, allow_var=False, label='clickhouse-client --query')
                    if err:
                        return err
                    queries.append(args[i + 1])
                    i += 2
                continue
            if opt in conn_val_long or opt in other_val_long:
                allow_v = opt in conn_val_long
                if has_eq:
                    err = _check_arg_var(arg_vars, i, allow_var=allow_v, label=f'clickhouse-client {opt}')
                    if err:
                        return err
                    if opt == '--readonly' and val not in ('1', '2'):
                        return 'clickhouse-client --readonly 仅允许 1 或 2'
                    i += 1
                else:
                    if i + 1 >= n:
                        return f'clickhouse-client {opt} 缺少参数值'
                    err = _check_arg_var(arg_vars, i, allow_var=False, label='clickhouse-client') or _check_arg_var(arg_vars, i + 1, allow_var=allow_v, label=f'clickhouse-client {opt}')
                    if err:
                        return err
                    if opt == '--readonly' and args[i + 1] not in ('1', '2'):
                        return 'clickhouse-client --readonly 仅允许 1 或 2'
                    i += 2
                continue
            if opt in bool_long and not has_eq:
                err = _check_arg_var(arg_vars, i, allow_var=False, label='clickhouse-client')
                if err:
                    return err
                i += 1
                continue
            return f'clickhouse-client 只读模式禁止参数: {opt}'

        if a.startswith('-') and len(a) > 1:
            flags = a[1:]
            k = 0
            consumed_next = False
            while k < len(flags):
                c = flags[k]
                if c in blocked_short:
                    return f'clickhouse-client 只读模式禁止参数: -{c}'
                if c == 'q':
                    rest_val = flags[k + 1:]
                    if rest_val:
                        err = _check_arg_var(arg_vars, i, allow_var=False, label='clickhouse-client -q')
                        if err:
                            return err
                        queries.append(rest_val)
                    else:
                        if i + 1 >= n:
                            return 'clickhouse-client -q 缺少 SQL 参数'
                        err = _check_arg_var(arg_vars, i, allow_var=False, label='clickhouse-client') or _check_arg_var(arg_vars, i + 1, allow_var=False, label='clickhouse-client -q')
                        if err:
                            return err
                        queries.append(args[i + 1])
                        consumed_next = True
                    break
                if c in conn_val_short:
                    rest_val = flags[k + 1:]
                    if rest_val:
                        err = _check_arg_var(arg_vars, i, allow_var=True, label=f'clickhouse-client -{c}')
                        if err:
                            return err
                    else:
                        if i + 1 >= n:
                            return f'clickhouse-client -{c} 缺少参数值'
                        err = _check_arg_var(arg_vars, i, allow_var=False, label='clickhouse-client') or _check_arg_var(arg_vars, i + 1, allow_var=True, label=f'clickhouse-client -{c}')
                        if err:
                            return err
                        consumed_next = True
                    break
                if c in bool_short:
                    err = _check_arg_var(arg_vars, i, allow_var=False, label='clickhouse-client')
                    if err:
                        return err
                    k += 1
                    continue
                return f'clickhouse-client 只读模式禁止参数: -{c}'
            i += 2 if consumed_next else 1
            continue

        return f'clickhouse-client 只读模式不允许位置参数: {a}'

    if not queries:
        return 'clickhouse-client 只读模式必须通过 -q/--query 指定内联查询'
    for q in queries:
        err = _check_readonly_sql(q, dialect='clickhouse')
        if err:
            return err
    return None


_DOCKER_EXEC_SAFE_SH = frozenset({'sh', 'bash', '/bin/sh', '/bin/bash', '/usr/bin/sh', '/usr/bin/bash'})
_DOCKER_EXEC_DANGEROUS_ENV_EXTRA = frozenset({'PSQLRC', 'MYSQL_HOME', 'PGPASSFILE', 'PGSERVICEFILE'})


def _check_docker_exec_env_spec(spec: str) -> Optional[str]:
    if not spec or '=' not in spec:
        return f'docker exec 只读模式 -e 必须显式指定 VAR=VAL（禁止透传宿主机变量）: {spec}'
    k, v = spec.split('=', 1)
    ku = k.strip().upper()
    if not _CLEAN_VAR_NAME_RE.match(k.strip()):
        return f'docker exec 非法环境变量名: {k}'
    if ku in _DANGEROUS_ENV_VARS or ku.startswith('LD_') or ku in _DOCKER_EXEC_DANGEROUS_ENV_EXTRA:
        return f'docker exec 禁止注入危险环境变量: {k}'
    sec = _check_secret_token(v)
    if sec:
        return sec['reason']
    return None


def _validate_docker_exec(args: List[str], is_compose: bool = False, depth: int = 0) -> Optional[str]:
    if depth >= 2:
        return 'docker exec 嵌套层级超过安全上限'

    val_long = {'--user', '--workdir', '--env'}
    bool_long = {'--interactive'}
    if is_compose:
        val_long = val_long | {'--index'}
        bool_long = bool_long | {'--no-TTY'}
    val_short = {'u', 'w', 'e'}
    bool_short = {'i', 'T'} if is_compose else {'i'}

    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == '--':
            i += 1
            break
        if not a.startswith('-') or a == '-':
            break
        if a.startswith('--'):
            opt, has_eq, val = a.partition('=')
            if opt in ('--privileged', '--detach', '--detach-keys', '--tty', '--env-file'):
                return f'docker exec 只读模式禁止参数: {opt}'
            if opt in bool_long and not has_eq:
                i += 1
                continue
            if opt in val_long:
                if has_eq:
                    env_val = val
                    i += 1
                else:
                    if i + 1 >= n:
                        return f'docker exec {opt} 缺少参数值'
                    env_val = args[i + 1]
                    i += 2
                if opt == '--env':
                    err = _check_docker_exec_env_spec(env_val)
                    if err:
                        return err
                continue
            return f'docker exec 只读模式禁止参数: {opt}'

        # 短参数（支持 -i / -T / -iT / -u root / -uroot / -w /app / -e K=V）
        flags = a[1:]
        k = 0
        consumed_next = False
        while k < len(flags):
            c = flags[k]
            if c in ('d', 't'):
                return f'docker exec 只读模式禁止参数: -{c}'
            if c in bool_short:
                k += 1
                continue
            if c in val_short:
                rest_val = flags[k + 1:]
                if rest_val:
                    v = rest_val
                else:
                    if i + 1 >= n:
                        return f'docker exec -{c} 缺少参数值'
                    v = args[i + 1]
                    consumed_next = True
                if c == 'e':
                    err = _check_docker_exec_env_spec(v)
                    if err:
                        return err
                break
            return f'docker exec 只读模式禁止参数: -{c}'
        i += 2 if consumed_next else 1

    if i >= n:
        return 'docker exec 缺少容器名与命令'
    # args[i] 为容器/服务名，args[i+1:] 为容器内命令
    inner_tokens = args[i + 1:]
    if not inner_tokens:
        return 'docker exec 缺少容器内要执行的命令'

    # 统一先做敏感文件与硬拦截检查
    for tok in inner_tokens:
        sec = _check_secret_token(tok)
        if sec:
            return sec['reason']
    _, inner_hard_argv = _unwrap_for_hard_deny([(t, False) for t in inner_tokens])
    hard_hit = _check_hard_denylist_subcmd(inner_hard_argv, [], depth=depth + 1)
    if hard_hit:
        return hard_hit['reason']

    # Case B: 受限的容器内环境变量认证数据库查询包装: sh -c <body_str> 或 bash -c <body_str>
    if len(inner_tokens) == 3 and inner_tokens[0] in _DOCKER_EXEC_SAFE_SH and inner_tokens[1] == '-c':
        body_str = inner_tokens[2]
        if not body_str or not body_str.strip():
            return 'docker exec sh -c 命令体不能为空'
        body_parsed = _parse_command(body_str)
        if body_parsed.syntax_error:
            return f'docker exec sh -c 内部语法错误: {body_parsed.syntax_error}'
        if body_parsed.has_substitution:
            return f'docker exec sh -c 禁止命令替换或子 Shell ({body_parsed.substitution_match})'
        if body_parsed.has_background:
            return 'docker exec sh -c 禁止后台执行符 (&)'
        if body_parsed.has_heredoc:
            return 'docker exec sh -c 禁止 Here-Doc 重定向'
        if body_parsed.has_write_redirect:
            return f'docker exec sh -c 禁止文件输出重定向 ({body_parsed.write_redirect_match})'
        if body_parsed.operators:
            return 'docker exec sh -c 仅允许单条只读数据库/缓存查询，禁止管道或链式操作符'

        active = [s for s in body_parsed.subcommands if s.tokens or s.redirects]
        if len(active) != 1:
            return 'docker exec sh -c 必须且只能包含 1 条只读数据库/缓存命令'
        sub = active[0]
        # 禁止输入文件重定向（如 mysql < /tmp/a.sql），仅允许安全的 fd 复制或 2>/dev/null
        for op, target in sub.redirects:
            if op.endswith('>&') and (target.isdigit() or target == '-'):
                continue
            if _norm_path(target) == '/dev/null' and not op.endswith('<>') and '<' not in op:
                continue
            return f'docker exec sh -c 禁止重定向: {op} {target}'.strip()

        body_hard = _check_hard_denylist_text_and_structure(body_str, parsed=body_parsed, depth=depth + 1)
        if body_hard:
            return body_hard['reason']

        envs, rem = _split_env_and_cmd(sub.tokens)
        if not rem:
            return 'docker exec sh -c 缺少可执行命令'

        cmd_idx = len(envs)
        cmd_has_var = sub.token_vars[cmd_idx][0] if cmd_idx < len(sub.token_vars) else False
        if cmd_has_var:
            return 'docker exec sh -c 禁止使用变量作为命令名'

        inner_cmd = _basename(rem[0][0])
        if inner_cmd not in _DB_CLI_CMDS:
            return f'docker exec sh -c 只读模式仅允许数据库/缓存只读查询包装，禁止执行: {inner_cmd}'

        allowed_envs = _SAFE_READONLY_ENV | _DB_AUTH_ENV_MAP.get(inner_cmd, frozenset())
        for env_i, (k, _) in enumerate(envs):
            if k.upper() in _DANGEROUS_ENV_VARS or k not in allowed_envs:
                return f'docker exec sh -c 禁止设置环境变量: {k}'
            if env_i < len(sub.token_vars):
                has_v, clean_v = sub.token_vars[env_i]
                if has_v and not clean_v:
                    return f'docker exec sh -c 环境变量 {k} 仅允许简单 $VAR / ${{VAR}} 引用'

        inner_args = [t[0] for t in rem[1:]]
        inner_arg_vars = sub.token_vars[cmd_idx + 1:]
        db_validators = {
            'mysql': _validate_mysql,
            'mariadb': _validate_mysql,
            'psql': _validate_psql,
            'sqlite3': _validate_sqlite3,
            'clickhouse-client': _validate_clickhouse_client,
            'redis-cli': _validate_redis_cli,
        }
        return db_validators[inner_cmd](inner_args, arg_vars=inner_arg_vars)

    # Case A: 容器内直接执行只读命令（非 sh/bash 包装；首 token 标记为 quoted 避免 docker 无 shell 下误判 VAR=VAL）
    inner_sub = _SubCommand(
        tokens=[(t, idx == 0) for idx, t in enumerate(inner_tokens)],
        token_vars=[(False, True)] * len(inner_tokens),
    )
    ok_ro, _, reason, _ = _check_readonly_subcmd(inner_sub, extra_allowed=(), depth=depth + 1)
    if not ok_ro:
        return f'docker exec 容器内命令未通过只读校验: {reason}'
    return None


def _validate_docker(args: List[str], is_compose_bin: bool = False, depth: int = 0) -> Optional[str]:
    if is_compose_bin:
        sub_args = args
        sub = 'compose'
    else:
        if not args:
            return 'docker 缺少子命令'
        # 禁止全局写/危险选项，只允许直接跟子命令
        if args[0].startswith('-'):
            return f'docker 只读模式不允许前置全局参数: {args[0]}'
        sub = args[0]
        sub_args = args[1:]

    if sub in ('ps', 'images', 'inspect', 'info', 'version', 'top', 'port'):
        return None
    if sub == 'exec':
        return _validate_docker_exec(sub_args, is_compose=False, depth=depth)
    if sub == 'logs':
        for a in sub_args:
            if a in ('-f', '--follow') or (a.startswith('-') and not a.startswith('--') and 'f' in a[1:]):
                return 'docker logs 禁止使用 -f/--follow 持续跟踪'
        return None
    if sub == 'stats':
        if '--no-stream' not in sub_args:
            return 'docker stats 必须携带 --no-stream 参数'
        return None
    if sub in ('network', 'volume'):
        pos = [a for a in sub_args if not a.startswith('-')]
        if pos and pos[0] in ('ls', 'list', 'inspect'):
            return None
        return f'docker {sub} 只读模式仅允许 ls/inspect'
    if sub == 'container':
        pos = [a for a in sub_args if not a.startswith('-')]
        if pos and pos[0] in ('ls', 'list', 'inspect', 'top', 'port'):
            return None
        if pos and pos[0] == 'logs':
            return _validate_docker(['logs'] + sub_args[1:], depth=depth)
        if pos and pos[0] == 'exec':
            return _validate_docker_exec(sub_args[1:], is_compose=False, depth=depth)
        return 'docker container 只读模式仅允许 ls/inspect/top/port/logs/exec'
    if sub == 'image':
        pos = [a for a in sub_args if not a.startswith('-')]
        if pos and pos[0] in ('ls', 'list', 'inspect', 'history'):
            return None
        return 'docker image 只读模式仅允许 ls/inspect/history'
    if sub == 'compose':
        # 跳过 compose 文件参数 -f <file> / -p <project>
        i = 0
        while i < len(sub_args) and sub_args[i].startswith('-'):
            fl = sub_args[i]
            if '=' in fl:
                opt = fl.split('=', 1)[0]
                if opt in ('--file', '--project-name', '--project-directory', '--profile'):
                    i += 1
                    continue
                return f'docker compose 只读模式不允许全局参数: {fl}'
            if fl in ('-f', '--file', '-p', '--project-name', '--project-directory', '--profile') and i + 1 < len(sub_args):
                i += 2
                continue
            return f'docker compose 只读模式不允许全局参数: {fl}'
        if i >= len(sub_args):
            return 'docker compose 缺少子命令'
        csub = sub_args[i]
        crest = sub_args[i + 1:]
        if csub in ('ps', 'config', 'images', 'ls', 'top', 'version'):
            return None
        if csub == 'exec':
            return _validate_docker_exec(crest, is_compose=True, depth=depth)
        if csub == 'logs':
            for a in crest:
                if a in ('-f', '--follow') or (a.startswith('-') and not a.startswith('--') and 'f' in a[1:]):
                    return 'docker compose logs 禁止使用 -f/--follow 持续跟踪'
            return None
        return f'docker compose 只读模式不允许子命令: {csub}'
    return f'docker 只读模式不允许子命令: {sub}'


def _validate_nginx(args: List[str]) -> Optional[str]:
    allowed_flags = {'-t', '-T', '-v', '-V'}
    has_allowed = False
    i = 0
    while i < len(args):
        a = args[i]
        if a in allowed_flags:
            has_allowed = True
            i += 1
            continue
        if a in ('-c', '-p') and i + 1 < len(args):
            i += 2
            continue
        return f'nginx 只读模式仅允许 -t/-T/-v/-V，禁止参数: {a}'
    if not has_allowed:
        return 'nginx 只读模式必须携带 -t/-T/-v/-V'
    return None


def _validate_crontab(args: List[str]) -> Optional[str]:
    if args == ['-l']:
        return None
    return 'crontab 只读模式仅允许 crontab -l'


def _validate_git(args: List[str]) -> Optional[str]:
    # 允许 -C <dir>, --no-pager, --git-dir=..., --work-tree=...；严禁 -c (可执行任意命令)
    i = 0
    while i < len(args) and args[i].startswith('-'):
        a = args[i]
        if a == '-C' and i + 1 < len(args):
            i += 2
            continue
        if a in ('--no-pager', '--bare', '--version') or a.startswith(('--git-dir=', '--work-tree=')):
            i += 1
            continue
        return f'git 只读模式禁止全局参数: {a}'
    if i >= len(args):
        return 'git 缺少子命令'
    sub = args[i]
    rest = args[i + 1:]
    if sub in ('status', 'log', 'diff', 'show', 'rev-parse'):
        for a in rest:
            if a in ('--ext-diff', '--textconv'):
                return f'git {sub} 禁止使用外部脚本参数: {a}'
        return None
    if sub == 'remote':
        pos = [a for a in rest if not a.startswith('-')]
        if not pos or pos[0] in ('show', 'get-url'):
            return None
        return f'git remote 只读模式禁止变更操作: {pos[0]}'
    if sub == 'branch':
        blocked_long = ('--delete', '--move', '--copy', '--edit-description', '--set-upstream-to', '--unset-upstream', '--create-reflog')
        pos = []
        for a in rest:
            if a in blocked_long or any(a.startswith(b + '=') for b in blocked_long):
                return f'git branch 只读模式禁止变更参数: {a}'
            if a.startswith('-') and not a.startswith('--') and ({'d', 'D', 'm', 'M', 'c', 'C', 'u', 'f'} & set(a[1:])):
                return f'git branch 只读模式禁止变更参数: {a}'
            if not a.startswith('-'):
                pos.append(a)
        # 若没有 --list 且传了位置参数，可能会创建新分支
        has_list_filter = any(a in ('-l', '--list', '--contains', '--no-contains', '--merged', '--no-merged', '--points-at') for a in rest)
        if pos and not has_list_filter:
            return 'git branch 只读模式禁止创建分支'
        return None
    return f'git 只读模式不允许子命令: {sub}'


_REDIS_SIMPLE_READONLY = frozenset({
    'ping', 'info', 'dbsize', 'time', 'lastsave', 'role',
    'get', 'mget', 'strlen', 'getrange', 'exists', 'type', 'ttl', 'pttl', 'keys', 'scan',
    'hget', 'hmget', 'hgetall', 'hkeys', 'hvals', 'hlen', 'hexists', 'hscan',
    'lrange', 'llen', 'lindex',
    'scard', 'smembers', 'sismember', 'sscan',
    'zcard', 'zrange', 'zrevrange', 'zscore', 'zrank', 'zcount', 'zscan',
    'pfcount',
    'xlen', 'xrange', 'xrevrange',
})


def _validate_redis_cli(args: List[str], arg_vars: Optional[List[Tuple[bool, bool]]] = None) -> Optional[str]:
    val_opts = {'-h', '-p', '-n', '-s', '-u', '--user', '-a', '--pass', '--cacert', '--cert', '--key'}
    val_short = {'h', 'p', 'n', 's', 'u', 'a'}
    bool_opts = {'--raw', '--no-raw', '--csv', '--tls', '--insecure', '--no-auth-warning'}

    i = 0
    n = len(args)
    while i < n and args[i].startswith('-'):
        a = args[i]
        if a in bool_opts:
            err = _check_arg_var(arg_vars, i, allow_var=False, label='redis-cli')
            if err:
                return err
            i += 1
            continue
        if a in val_opts:
            if i + 1 >= n:
                return f'redis-cli {a} 缺少参数值'
            err = _check_arg_var(arg_vars, i, allow_var=False, label='redis-cli') or _check_arg_var(arg_vars, i + 1, allow_var=True, label=f'redis-cli {a}')
            if err:
                return err
            i += 2
            continue
        if a.startswith('--') and '=' in a:
            opt = a.split('=', 1)[0]
            if opt in val_opts:
                err = _check_arg_var(arg_vars, i, allow_var=True, label=f'redis-cli {opt}')
                if err:
                    return err
                i += 1
                continue
        if not a.startswith('--') and len(a) > 2 and a[1] in val_short:
            err = _check_arg_var(arg_vars, i, allow_var=True, label=f'redis-cli -{a[1]}')
            if err:
                return err
            i += 1
            continue
        return f'redis-cli 只读模式禁止参数: {a}'

    if i >= n:
        return 'redis-cli 缺少只读命令'

    # 命令名与所有命令参数禁止展开环境变量（防 GET "$SECRET" 等泄露容器环境变量）
    for idx in range(i, n):
        err = _check_arg_var(arg_vars, idx, allow_var=False, label='redis-cli')
        if err:
            return err

    sub = args[i].lower()
    rest = [x.lower() for x in args[i + 1:]]
    if sub in _REDIS_SIMPLE_READONLY:
        return None
    if sub == 'slowlog':
        if rest and rest[0] in ('get', 'len'):
            return None
        return 'redis-cli slowlog 只读模式仅允许 get/len'
    if sub == 'client':
        if rest and rest[0] in ('list', 'info', 'id', 'getname'):
            return None
        return 'redis-cli client 只读模式仅允许 list/info/id/getname'
    if sub == 'config':
        if rest and rest[0] == 'get':
            return None
        return 'redis-cli config 只读模式仅允许 config get'
    if sub == 'xinfo':
        if rest and rest[0] in ('stream', 'groups', 'consumers', 'help'):
            return None
        return 'redis-cli xinfo 只读模式仅允许 stream/groups/consumers'
    if sub == 'memory':
        if rest and rest[0] in ('usage', 'stats'):
            return None
        return 'redis-cli memory 只读模式仅允许 usage/stats'
    return f'redis-cli 只读模式不允许命令: {sub}'


_VALIDATORS = {
    'tail': _validate_tail,
    'top': _validate_top,
    'hostname': _validate_hostname,
    'date': _validate_date,
    'dmesg': _validate_dmesg,
    'ip': _validate_ip,
    'ifconfig': _validate_ifconfig,
    'ping': _validate_ping,
    'ping6': _validate_ping,
    'curl': _validate_curl,
    'sort': _validate_sort,
    'uniq': _validate_uniq,
    'rg': _validate_rg,
    'find': _validate_find,
    'awk': _validate_awk,
    'gawk': _validate_awk,
    'mawk': _validate_awk,
    'nawk': _validate_awk,
    'sed': _validate_sed,
    'systemctl': _validate_systemctl,
    'journalctl': _validate_journalctl,
    'service': _validate_service,
    'supervisorctl': _validate_supervisorctl,
    'pm2': _validate_pm2,
    'nginx': _validate_nginx,
    'crontab': _validate_crontab,
    'git': _validate_git,
    'mysql': _validate_mysql,
    'mariadb': _validate_mysql,
    'psql': _validate_psql,
    'sqlite3': _validate_sqlite3,
    'clickhouse-client': _validate_clickhouse_client,
    'redis-cli': _validate_redis_cli,
}


def _normalize_extra_allowed(extra_allowed: Optional[Iterable[str]]) -> Tuple[str, ...]:
    out: List[str] = []
    seen = set()
    for raw in (extra_allowed or ()):
        cleaned = ' '.join(str(raw or '').strip().split())
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return tuple(out)


def _matches_extra_allowed(rem: List[Tuple[str, bool]], extra_allowed: Tuple[str, ...]) -> bool:
    if not extra_allowed or not rem:
        return False
    joined = ' '.join(t[0] for t in rem)
    joined_base = ' '.join([_basename(rem[0][0])] + [t[0] for t in rem[1:]])
    for prefix in extra_allowed:
        parts = prefix.split()
        # 避免误配单个裸 Shell/解释器名（如 "sh" / "bash"）放开任意命令执行；多 token 脚本前缀仍允许
        if len(parts) == 1 and _basename(parts[0]) in _SHELL_INTERPRETERS:
            continue
        if joined == prefix or joined.startswith(prefix + ' '):
            return True
        if '/' not in prefix and '\\' not in prefix:
            if joined_base == prefix or joined_base.startswith(prefix + ' '):
                return True
    return False


def _check_readonly_subcmd(
    sub: _SubCommand,
    extra_allowed: Tuple[str, ...] = (),
    depth: int = 0,
) -> Tuple[bool, str, str, str]:
    """检查单条子命令是否严格满足只读白名单。返回 (is_readonly, risk_if_not, reason, matched)。"""
    envs, rem = _split_env_and_cmd(sub.tokens)
    cmd = _basename(rem[0][0]) if rem else ''
    allowed_envs = _SAFE_READONLY_ENV | _DB_AUTH_ENV_MAP.get(cmd, frozenset())
    for k, _ in envs:
        if k.upper() in _DANGEROUS_ENV_VARS or k not in allowed_envs:
            return False, 'high', f'只读模式禁止设置环境变量: {k}', f'{k}='

    if not rem:
        if envs:
            return False, 'medium', '禁止单独执行环境变量赋值语句', envs[0][0]
        return True, 'low', '', ''

    args = [t[0] for t in rem[1:]]

    if cmd in ('sudo', 'su', 'doas'):
        return False, 'high', f'只读模式禁止提权命令: {cmd}', cmd

    if cmd in _SIMPLE_READONLY_CMDS:
        return True, 'low', '', ''

    if cmd in ('docker', 'docker-compose'):
        err = _validate_docker(args, is_compose_bin=(cmd == 'docker-compose'), depth=depth)
        if not err:
            return True, 'low', '', ''
        if _matches_extra_allowed(rem, extra_allowed):
            return True, 'low', '', ''
        risk = 'high' if 'exec' in args[:3] else 'medium'
        return False, risk, err, cmd

    validator = _VALIDATORS.get(cmd)
    if validator is not None:
        err = validator(args)
        if not err:
            return True, 'low', '', ''
        if _matches_extra_allowed(rem, extra_allowed):
            return True, 'low', '', ''
        risk = 'high' if cmd in ('find', 'awk', 'sed', 'curl') else 'medium'
        return False, risk, err, cmd

    if _matches_extra_allowed(rem, extra_allowed):
        return True, 'low', '', ''

    if cmd in _SHELL_INTERPRETERS:
        return False, 'high', f'只读模式禁止执行 Shell/解释器命令: {cmd}', cmd

    if cmd in _HARD_BLOCKED_IN_READONLY:
        risk = 'high' if cmd in ('rm', 'chmod', 'chown', 'kill', 'pkill', 'killall', 'xargs', 'ssh', 'scp', 'nc', 'ncat', 'wget') else 'medium'
        return False, risk, f'只读模式禁止变更/执行命令: {cmd}', cmd

    return False, 'medium', f'命令 {cmd} 不在只读白名单中', cmd


def evaluate(
    command: str,
    mode: str = 'readonly',
    extra_blocked: Optional[Iterable[str]] = None,
    extra_allowed: Optional[Iterable[str]] = None,
) -> dict:
    """确定性评估远端 SSH 命令安全性。

    返回 dict: {'action': 'allow'|'require_approval'|'deny',
               'risk': 'low'|'medium'|'high'|'critical',
               'reason': str, 'matched': str}
    """
    if not isinstance(command, str):
        return _decision('deny', 'medium', '命令必须为字符串')

    # 允许 Windows 风格 CRLF 规范化为 LF，但拒绝独立 CR 和其他控制字符/空字节
    normalized = command.replace('\r\n', '\n')
    for ch in normalized:
        code = ord(ch)
        if code == 0 or (code < 32 and ch not in ('\t', '\n')) or code == 127:
            return _decision('deny', 'high', '命令包含非法控制字符或空字节', matched=repr(ch))

    stripped = normalized.strip()
    if not stripped:
        return _decision('deny', 'medium', '命令不能为空')

    if len(stripped) > MAX_COMMAND_LEN:
        return _decision('deny', 'high', f'命令长度超过 {MAX_COMMAND_LEN} 字符上限', matched='max_length')

    eff_mode = mode if mode in VALID_MODES else 'readonly'

    # 1. 结构化解析
    parsed = _parse_shell(stripped)

    # 2. 绝对硬拦截 + 敏感密钥文件保护（先于 syntax/mode 判定，确保恶意命令在所有模式下永远 critical deny）
    hard_hit = _check_hard_denylist_text_and_structure(stripped, parsed=parsed, extra_blocked=extra_blocked)
    if hard_hit:
        return hard_hit

    if parsed.syntax_error:
        return _decision('deny', 'high', f'命令语法异常: {parsed.syntax_error}', matched='syntax_error')

    # 检查空管道段（如 `| ls` 或 `ls |` 或 `ls &&`）
    for idx, op in enumerate(parsed.operators):
        if op in ('|', '|&', '&&', '||'):
            left = parsed.subcommands[idx]
            right = parsed.subcommands[idx + 1] if idx + 1 < len(parsed.subcommands) else None
            if not left.tokens or right is None or not right.tokens:
                return _decision('deny', 'high', f'存在不完整的管道或逻辑运算符: {op}', matched=op)

    # 过滤掉分号/换行末尾产生的空段
    active_subs = [s for s in parsed.subcommands if s.tokens or s.redirects]
    if not active_subs:
        return _decision('deny', 'medium', '未解析到有效命令')

    # 3. 命令替换 / 进程替换 / 子 Shell 逃逸
    if parsed.has_substitution:
        if eff_mode == 'readonly':
            return _decision(
                'deny', 'high',
                f'只读模式禁止命令替换、进程替换或子 Shell 语法 ({parsed.substitution_match})',
                matched=parsed.substitution_match,
            )
        return _decision(
            'require_approval', 'high',
            f'包含命令替换或子 Shell 语法 ({parsed.substitution_match})，需人工审批',
            matched=parsed.substitution_match,
        )

    # 4. 后台执行 (&)
    if parsed.has_background:
        if eff_mode == 'readonly':
            return _decision('deny', 'high', '只读模式禁止后台执行符 (&)', matched='&')
        return _decision('require_approval', 'high', '包含后台执行符 (&)，需人工审批', matched='&')

    # 5. Here-doc / Here-string
    if parsed.has_heredoc:
        if eff_mode == 'readonly':
            return _decision('deny', 'high', '只读模式禁止 Here-Doc 重定向 (<< / <<<)', matched='<<')
        return _decision('require_approval', 'medium', '包含 Here-Doc 输入重定向，需人工审批', matched='<<')

    # 6. 文件写入重定向
    if parsed.has_write_redirect:
        if eff_mode == 'readonly':
            return _decision(
                'deny', 'high',
                f'只读模式禁止文件输出重定向 ({parsed.write_redirect_match})',
                matched=parsed.write_redirect_match,
            )
        return _decision(
            'require_approval', 'medium',
            f'包含文件输出重定向 ({parsed.write_redirect_match})，需人工审批',
            matched=parsed.write_redirect_match,
        )

    # 7. 逐条检查子命令只读白名单（自定义 extra_allowed 仅在通过前述全部硬拦截/语法/重定向/子Shell检查后生效）
    extra_allow_prefixes = _normalize_extra_allowed(extra_allowed)
    highest_risk = 'low'
    risk_rank = {'low': 0, 'medium': 1, 'high': 2, 'critical': 3}
    first_non_ro: Optional[Tuple[str, str, str]] = None  # (risk, reason, matched)

    for sub in active_subs:
        ok_ro, rk, reason, matched = _check_readonly_subcmd(sub, extra_allow_prefixes)
        if not ok_ro:
            if eff_mode == 'readonly':
                return _decision('deny', rk, reason, matched=matched)
            if first_non_ro is None or risk_rank[rk] > risk_rank[highest_risk]:
                highest_risk = rk
                first_non_ro = (rk, reason, matched)

    if first_non_ro is not None:
        rk, reason, matched = first_non_ro
        return _decision(
            'require_approval', rk,
            f'写入/变更命令需人工审批: {reason}',
            matched=matched,
        )

    return _decision('allow', 'low', '只读安全命令放行', matched='')


# ---------------- 输出与命令凭证脱敏 ----------------

_PRIVATE_KEY_BLOCK_RE = re.compile(
    r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----',
    re.MULTILINE,
)

_BEARER_RE = re.compile(
    r'(\bAuthorization\s*[:=]\s*(?:Bearer|Basic|Token)\s+)([^\s"\',;]+)',
    re.IGNORECASE,
)

_KV_SECRET_RE = re.compile(
    r'(\b[A-Za-z0-9_.-]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|auth[_-]?key)[A-Za-z0-9_.-]*\b'
    r'\s*(?:=|:)\s*'
    r'["\']?)([^"\'\s,;}\]]+)(["\']?)',
    re.IGNORECASE,
)

_JSON_SECRET_RE = re.compile(
    r'("(?:[^"\\]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization)[^"\\]*)"'
    r'\s*:\s*")([^"\\]+)(")',
    re.IGNORECASE,
)

_PURE_ENV_REF_RE = re.compile(r'^\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})$')

_CMD_LONG_PASS_RE = re.compile(
    r'(?<!\S)(--(?:password|pass))(=|\s+)(?:"([^"]*)"|\'([^\']*)\'|([^\s\'"`;|&]+))',
    re.IGNORECASE,
)

_CMD_MYSQL_SHORT_P_ATTACHED_RE = re.compile(
    r'(?<!\S)(-p)(?:"([^"]*)"|\'([^\']*)\'|([^\s\'"`;|&]+))',
)

_CMD_SHORT_P_QUOTED_RE = re.compile(
    r'(?<!\S)(-p)(\s+)(?:"([^"]*)"|\'([^\']*)\')',
)

_CMD_MYSQL_SHORT_P_SPACED_RE = re.compile(
    r'(?<!\S)(-p)(\s+)(?!-)([^\s\'"`;|&]+)',
)

_CMD_REDIS_A_RE = re.compile(
    r'(?<!\S)(-a)(\s*)(?:"([^"]*)"|\'([^\']*)\'|([^\s\'"`;|&]+))',
)

_CMD_ENV_SECRET_RE = re.compile(
    r'(?<![A-Za-z0-9_])('
    r'MYSQL_PWD|PGPASSWORD|REDISCLI_AUTH|CLICKHOUSE_PASSWORD|'
    r'[A-Za-z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|ACCESS_KEY|AUTH_KEY)'
    r')=(?:"([^"]*)"|\'([^\']*)\'|([^\s\'"`;|&]+))',
    re.IGNORECASE,
)

_CMD_URI_PASS_RE = re.compile(
    r'(\b(?:mysql|mariadb|postgres|postgresql|redis|rediss|clickhouse|https?)://[^:@\s\'"/]*:)([^@\s\'"/]+)(@)',
    re.IGNORECASE,
)


def _is_pure_env_ref(val: str) -> bool:
    s = (val or '').strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        s = s[1:-1].strip()
    return bool(_PURE_ENV_REF_RE.match(s))


def _mask_val_preserving_quotes(prefix: str, dq: Optional[str], sq: Optional[str], uq: Optional[str], original: str) -> str:
    if dq is not None:
        return original if _is_pure_env_ref(dq) else f'{prefix}"***REDACTED***"'
    if sq is not None:
        return original if _is_pure_env_ref(sq) else f"{prefix}'***REDACTED***'"
    val = uq or ''
    if not val or _is_pure_env_ref(val):
        return original
    return f'{prefix}***REDACTED***'


def redact_command(cmd: str) -> str:
    """脱敏命令字符串中的字面量密码/口令，同时保留纯环境变量占位符（如 -p\"$MYSQL_ROOT_PASSWORD\"）。"""
    if not cmd:
        return ''
    out = _PRIVATE_KEY_BLOCK_RE.sub('[REDACTED PRIVATE KEY]', cmd)
    out = _BEARER_RE.sub(
        lambda m: m.group(0) if _is_pure_env_ref(m.group(2)) else f'{m.group(1)}***REDACTED***',
        out,
    )

    # 1. --password=... / --password ... / --pass=... / --pass ...
    out = _CMD_LONG_PASS_RE.sub(
        lambda m: _mask_val_preserving_quotes(m.group(1) + m.group(2), m.group(3), m.group(4), m.group(5), m.group(0)),
        out,
    )

    # 2. 环境变量字面量口令（如 MYSQL_PWD=abc、PGPASSWORD="secret"）
    out = _CMD_ENV_SECRET_RE.sub(
        lambda m: _mask_val_preserving_quotes(m.group(1) + '=', m.group(2), m.group(3), m.group(4), m.group(0)),
        out,
    )

    # 3. 连接 URI 内嵌密码（如 redis://:secret@host/0、postgresql://u:pass@host/db）
    out = _CMD_URI_PASS_RE.sub(
        lambda m: m.group(0) if _is_pure_env_ref(m.group(2)) else f'{m.group(1)}***REDACTED***{m.group(3)}',
        out,
    )

    has_mysql = bool(re.search(r'\b(?:mysql|mariadb)\b', out, re.I))
    has_port_cli = bool(re.search(r'\b(?:psql|redis-cli|ssh|scp|sftp|nc|ncat)\b', out, re.I))

    # 4. 紧贴式 -pLiteralPass / -p"LiteralPass" / -p'LiteralPass'
    def _repl_p_attached(m):
        dq, sq, uq = m.group(2), m.group(3), m.group(4)
        # 避免误伤 psql -p5432 / redis-cli -p6379 等纯数字端口写法
        if uq is not None and uq.isdigit() and has_port_cli and not has_mysql:
            return m.group(0)
        return _mask_val_preserving_quotes(m.group(1), dq, sq, uq, m.group(0))

    out = _CMD_MYSQL_SHORT_P_ATTACHED_RE.sub(_repl_p_attached, out)

    # 5. 空格分隔的 -p "LiteralPass" / -p 'LiteralPass'
    out = _CMD_SHORT_P_QUOTED_RE.sub(
        lambda m: _mask_val_preserving_quotes(m.group(1) + m.group(2), m.group(3), m.group(4), None, m.group(0)),
        out,
    )
    if has_mysql and not has_port_cli:
        out = _CMD_MYSQL_SHORT_P_SPACED_RE.sub(
            lambda m: _mask_val_preserving_quotes(m.group(1) + m.group(2), None, None, m.group(3), m.group(0)),
            out,
        )

    # 6. redis-cli -a <password> / -a<password>
    if re.search(r'\bredis-cli\b', out, re.I):
        def _repl_redis_a(m):
            if m.group(5) and m.group(5).startswith('-'):
                return m.group(0)
            return _mask_val_preserving_quotes(m.group(1) + m.group(2), m.group(3), m.group(4), m.group(5), m.group(0))

        out = _CMD_REDIS_A_RE.sub(_repl_redis_a, out)

    return out


def redact_output(text: str) -> str:
    """脱敏远端输出或报错中的私钥块与密码/Token/Secret 键值对。"""
    if not text:
        return ''
    out = _PRIVATE_KEY_BLOCK_RE.sub('[REDACTED PRIVATE KEY]', text)
    out = _BEARER_RE.sub(r'\1***REDACTED***', out)
    out = _JSON_SECRET_RE.sub(r'\1***REDACTED***\3', out)
    out = _KV_SECRET_RE.sub(r'\1***REDACTED***\3', out)
    return out
