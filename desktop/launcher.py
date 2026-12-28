"""LarkAgentX 桌面版单文件入口。

功能:
- 无参数双击启动: 单实例检测 -> 首次运行询问是否开机自启(写入 HKCU Run,无需管理员) ->
  后台静默启动 Web 控制台(无黑框) -> 自动打开浏览器登录页面 -> 右下角托盘常驻。
- --autostart 启动: 跳过弹窗和自动开浏览器,静默在后台运行。
- 其他命令行参数(send/memory/task/download 等): 直接透传给 larkx.cli.main(),
  并自动在 ~/.larkx/bin 安装 lark.exe,确保本机无需安装 Python 也能让 Agent 正常调用 `lark send`。
"""
import ctypes
import json
import os
import re
import socket
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime
from pathlib import Path

APP_NAME = 'LarkAgentX'
HOST = '127.0.0.1'
PORT = 8765
CONSOLE_URL = f'http://{HOST}:{PORT}/console'
REG_RUN_PATH = r'Software\Microsoft\Windows\CurrentVersion\Run'
REG_RUN_NAME = 'LarkAgentX'
MAX_LOG_BYTES = 10 * 1024 * 1024
APP_FLAGS = {'--autostart', '--background', '--no-browser'}
LEGACY_LARK_CMD = re.compile(rb'@echo off\r*\n"[^"\r\n]*[\\/]LarkAgentX[^"\\/\r\n]*\.exe" %\*\r*\n', re.I)


def _data_dir() -> Path:
    raw = os.environ.get('LARKX_HOME') or str(Path.home() / '.larkx')
    d = Path(os.path.expanduser(raw))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _exe_path() -> str:
    if getattr(sys, 'frozen', False):
        return os.path.abspath(sys.executable)
    return os.path.abspath(__file__)


def _resource_path(rel: str) -> Path:
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).parent))
    return base / rel


def _state_file() -> Path:
    return _data_dir() / 'desktop.json'


def _load_state() -> dict:
    p = _state_file()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _save_state(state: dict):
    p = _state_file()
    tmp = p.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, p)


def _msgbox(text: str, title: str = APP_NAME, flags: int = 0x40) -> int:
    if os.name != 'nt':
        return 0
    try:
        return ctypes.windll.user32.MessageBoxW(0, text, title, flags | 0x40000)  # MB_TOPMOST
    except Exception:
        return 0


# ---------- 开机自启 (HKCU\...\Run, 无需管理员权限) ----------
def _autostart_cmd() -> str:
    if getattr(sys, 'frozen', False):
        return f'"{_exe_path()}" --autostart'
    return f'"{sys.executable}" "{_exe_path()}" --autostart'


def get_autostart() -> bool:
    if os.name != 'nt':
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, REG_RUN_NAME)
            return bool(val)
    except OSError:
        return False


def set_autostart(enabled: bool) -> bool:
    if os.name != 'nt':
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, REG_RUN_NAME, 0, winreg.REG_SZ, _autostart_cmd())
            else:
                try:
                    winreg.DeleteValue(key, REG_RUN_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


def _sync_autostart_path():
    """如果用户移动了 exe 位置且已开启开机自启,自动更新注册表里的路径。"""
    if get_autostart():
        set_autostart(True)


def _maybe_ask_autostart():
    state = _load_state()
    if state.get('autostart_asked'):
        _sync_autostart_path()
        return
    # MB_YESNO (0x04) | MB_ICONQUESTION (0x20) -> IDYES == 6
    ans = _msgbox(
        '是否将 LarkAgentX 设为开机自启？\n\n'
        '开启后，下次登录 Windows 时会在后台静默运行（无黑框），'
        '可随时在右下角托盘菜单中开关或退出。',
        title=APP_NAME,
        flags=0x04 | 0x20,
    )
    if ans == 6:
        set_autostart(True)
    state['autostart_asked'] = True
    _save_state(state)


# ---------- 环境准备 ----------
def _add_bin_to_user_path(bin_dir: Path):
    """把 ~/.larkx/bin 加入 Windows 用户 PATH(无需管理员,幂等),让外部 Gemini/GPT/Claude 对话也能直接调用 lark。"""
    if os.name != 'nt':
        return
    import winreg
    target = str(bin_dir)
    target_norm = os.path.normcase(os.path.abspath(target))
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment', 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            try:
                cur_val, reg_type = winreg.QueryValueEx(key, 'Path')
            except FileNotFoundError:
                cur_val, reg_type = '', winreg.REG_EXPAND_SZ
            parts = [p for p in str(cur_val).split(os.pathsep) if p]
            if any(os.path.normcase(os.path.abspath(os.path.expandvars(p))) == target_norm for p in parts):
                return
            parts.append(target)
            new_type = reg_type if reg_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) else winreg.REG_EXPAND_SZ
            winreg.SetValueEx(key, 'Path', 0, new_type, os.pathsep.join(parts))
        # 通知系统环境变量已更新(新开终端/IDE 生效)
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, 'Environment', 0x0002, 2000, None)
    except OSError:
        pass


def _write_shim_file(path: Path, content: bytes):
    """仅在内容变化时原子更新命令入口或目标路径。"""
    if path.is_file() and path.read_bytes() == content:
        return
    pending = path.with_suffix(f'.{os.getpid()}.tmp')
    try:
        pending.write_bytes(content)
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def _install_lark_shim():
    """安装直接传递多行参数的控制台入口,并移除本程序生成的批处理脚本。"""
    if not getattr(sys, 'frozen', False) or os.name != 'nt':
        return
    bin_dir = _data_dir() / 'bin'
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim, target = bin_dir / 'lark.exe', bin_dir / 'lark.path'
    if shim.exists() and not target.is_file():
        raise FileExistsError(f'命令入口已被其他程序占用: {shim}')
    _write_shim_file(target, _exe_path().encode('utf-8'))
    _write_shim_file(shim, _resource_path(shim.name).read_bytes())
    batch = bin_dir / 'lark.cmd'
    if batch.is_file() and LEGACY_LARK_CMD.fullmatch(batch.read_bytes()):
        batch.unlink()
    _add_bin_to_user_path(bin_dir)


def _ensure_paths():
    front = [str(_data_dir() / 'bin')] if getattr(sys, 'frozen', False) else []
    extra = [
        str(Path.home() / '.local' / 'bin'),
        os.path.join(os.environ.get('APPDATA', ''), 'npm'),
        os.path.join(os.environ.get('LOCALAPPDATA', ''), 'agy', 'bin'),
    ]
    current = os.environ.get('PATH', '').split(os.pathsep) if os.environ.get('PATH') else []
    norm = {os.path.normcase(os.path.abspath(p)) for p in current if p}
    prepend = []
    for p in front + extra:
        if p and os.path.isdir(p) and os.path.normcase(os.path.abspath(p)) not in norm:
            prepend.append(p)
            norm.add(os.path.normcase(os.path.abspath(p)))
    if prepend:
        os.environ['PATH'] = os.pathsep.join(prepend + current)


def _load_env_files():
    from dotenv import load_dotenv
    exe_env = Path(_exe_path()).parent / '.env'
    home_env = _data_dir() / '.env'
    if exe_env.is_file():
        load_dotenv(exe_env)
    if home_env.is_file():
        load_dotenv(home_env)


def _setup_cli_stdio():
    """GUI 子系统 exe 在被 subprocess 管道调用时,如果 sys.stdout/stderr 为 None 就挂上 OS 管道或丢弃。"""
    if os.name == 'nt':
        import msvcrt
        kernel32 = ctypes.windll.kernel32
        for name, std_id, mode in (('stdout', -11, 'w'), ('stderr', -12, 'w')):
            if getattr(sys, name) is None:
                handle = kernel32.GetStdHandle(std_id)
                if handle and handle != -1:
                    try:
                        fd = msvcrt.open_osfhandle(handle, os.O_WRONLY)
                        setattr(sys, name, open(fd, mode, encoding='utf-8', errors='replace', buffering=1))
                        continue
                    except OSError:
                        pass
                setattr(sys, name, open(os.devnull, mode, encoding='utf-8'))


def _open_log():
    log_dir = _data_dir() / 'logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / 'web.log'
    try:
        if log_file.exists() and log_file.stat().st_size > MAX_LOG_BYTES:
            bak = log_file.with_suffix('.log.bak')
            if bak.exists():
                bak.unlink()
            log_file.replace(bak)
    except OSError:
        pass
    f = open(log_file, 'a', encoding='utf-8', buffering=1)
    sys.stdout = f
    sys.stderr = f
    return f, log_file


def _port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.8)
        return s.connect_ex((host, port)) == 0


def _wait_ready(host: str, port: int, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _port_open(host, port):
            return True
        time.sleep(0.2)
    return False


# ---------- 托盘图标 ----------
def _load_tray_image():
    from PIL import Image, ImageDraw
    for rel in ('LarkAgentX.ico', 'icon.ico', 'lark.png'):
        p = _resource_path(rel)
        if p.is_file():
            try:
                return Image.open(p).convert('RGBA').resize((64, 64))
            except Exception:
                pass
    img = Image.new('RGBA', (64, 64), (51, 112, 255, 255))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((8, 8, 56, 56), radius=12, fill=(51, 112, 255, 255))
    d.text((22, 20), 'L', fill=(255, 255, 255, 255))
    return img


def _open_folder(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        os.startfile(str(path))


def _run_app(is_autostart: bool, open_browser: bool):
    os.environ.setdefault('PYTHONIOENCODING', 'utf-8')
    os.environ.setdefault('PYTHONUTF8', '1')
    _install_lark_shim()
    _ensure_paths()
    _load_env_files()

    # 单实例: 已经在运行则直接打开控制台(自启模式则静默退出)
    if _port_open(HOST, PORT):
        if open_browser:
            webbrowser.open(CONSOLE_URL)
        return 0

    if not is_autostart:
        _maybe_ask_autostart()

    log_f, log_file = _open_log()
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    log_f.write(f'\n[{ts}] 启动 {APP_NAME} (pid={os.getpid()}, autostart={is_autostart})\n')

    try:
        os.chdir(_data_dir())
        import uvicorn
        from larkx.web.app import create_app, resolve_token

        state_refs = {'server': None, 'icon': None, 'exiting': False}

        def on_exit():
            state_refs['exiting'] = True
            srv = state_refs['server']
            if srv is not None:
                srv.should_exit = True
            ic = state_refs['icon']
            if ic is not None:
                try:
                    ic.stop()
                except Exception:
                    pass

        app = create_app(token=resolve_token(), autostart=True, on_exit=on_exit)
        config = uvicorn.Config(app, host=HOST, port=PORT, log_level='warning', log_config=None)
        server = uvicorn.Server(config)
        state_refs['server'] = server
        server_err = []

        def serve():
            try:
                server.run()
            except BaseException as e:
                server_err.append(e)
                traceback.print_exc(file=log_f)

        t = threading.Thread(target=serve, daemon=True)
        t.start()

        if not _wait_ready(HOST, PORT, timeout=15.0):
            err = f'无法启动控制台服务（端口 {PORT}），请查看日志：\n{log_file}'
            if server_err:
                err += f'\n\n错误：{server_err[0]}'
            if not is_autostart:
                _msgbox(err, title=f'{APP_NAME} 启动失败', flags=0x10)
            return 1

        log_f.write(f'[{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] 控制台已就绪: {CONSOLE_URL}\n')
        if open_browser:
            webbrowser.open(CONSOLE_URL)

        # 托盘常驻;若无 pystray 或异常则回退到等待服务线程结束
        try:
            import pystray

            def on_open(icon, item):
                webbrowser.open(CONSOLE_URL)

            def on_toggle_autostart(icon, item):
                set_autostart(not get_autostart())
                icon.update_menu()

            def on_logs(icon, item):
                _open_folder(_data_dir() / 'logs')

            def on_data(icon, item):
                _open_folder(_data_dir())

            def on_quit(icon, item):
                server.should_exit = True
                icon.stop()

            menu = pystray.Menu(
                pystray.MenuItem('打开控制台', on_open, default=True),
                pystray.MenuItem('开机自启', on_toggle_autostart, checked=lambda item: get_autostart()),
                pystray.MenuItem('打开日志目录', on_logs),
                pystray.MenuItem('打开数据目录', on_data),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem('退出 LarkAgentX', on_quit),
            )
            icon = pystray.Icon(APP_NAME, _load_tray_image(), f'{APP_NAME} ({CONSOLE_URL})', menu)
            state_refs['icon'] = icon
            if not state_refs['exiting']:
                icon.run()
        except Exception:
            traceback.print_exc(file=log_f)
            while t.is_alive():
                t.join(timeout=1.0)

        server.should_exit = True
        t.join(timeout=5.0)
        return 0
    except BaseException:
        traceback.print_exc(file=log_f)
        if not is_autostart:
            _msgbox(f'启动异常，请查看日志：\n{log_file}', title=f'{APP_NAME} 错误', flags=0x10)
        return 1
    finally:
        log_f.flush()
        log_f.close()


def _run_cli():
    _setup_cli_stdio()
    os.environ.setdefault('PYTHONIOENCODING', 'utf-8')
    os.environ.setdefault('PYTHONUTF8', '1')
    _ensure_paths()
    _load_env_files()
    from larkx.cli import main as cli_main
    sys.argv[0] = 'lark'
    return cli_main() or 0


def main():
    args = sys.argv[1:]
    if args and args[0] not in APP_FLAGS:
        return _run_cli()
    is_autostart = '--autostart' in args
    open_browser = (not is_autostart) and ('--background' not in args) and ('--no-browser' not in args)
    return _run_app(is_autostart=is_autostart, open_browser=open_browser)


if __name__ == '__main__':
    raise SystemExit(main())
