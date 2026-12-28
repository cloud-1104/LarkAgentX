"""Windows 桌面版一键下载并退出更新。

仅在 Windows 打包后的单文件 exe(frozen)模式下启用一键替换重启;
源码 / CLI 模式仍支持检查更新和跳转浏览器下载。
"""
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlparse

import requests

from ..config import DATA_DIR

_SAFE_NAME = re.compile(r'^[A-Za-z0-9._-]{1,120}\.exe$', re.I)
_ALLOWED_HOSTS = {
    'github.com',
    'objects.githubusercontent.com',
    'release-assets.githubusercontent.com',
    'github-releases.githubusercontent.com',
}


def is_self_update_supported() -> bool:
    return os.name == 'nt' and bool(getattr(sys, 'frozen', False))


def _updates_dir() -> Path:
    d = DATA_DIR / 'updates'
    d.mkdir(parents=True, exist_ok=True)
    return d


def _validate_url(url: str):
    parsed = urlparse((url or '').strip())
    if parsed.scheme != 'https' or (parsed.hostname or '').lower() not in _ALLOWED_HOSTS:
        raise ValueError('仅允许从 GitHub Releases HTTPS 地址下载更新包')


def _validate_asset_name(name: str) -> str:
    clean = Path(str(name or '')).name
    if not _SAFE_NAME.match(clean):
        raise ValueError(f'非法更新包文件名: {name}')
    return clean


def _is_valid_pe(path: Path) -> bool:
    try:
        with open(path, 'rb') as f:
            return f.read(2) == b'MZ'
    except OSError:
        return False


def build_apply_script(old_pid: int, src_exe: Path, dst_exe: Path, script_path: Path) -> str:
    """生成脱离主进程执行的 PowerShell 更新脚本: 等旧进程退出 -> 复制/落盘新版 -> 拉起新版 -> 清理脚本。"""
    def ps_q(s: str) -> str:
        return "'" + str(s).replace("'", "''") + "'"

    return (
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        f"$oldPid = {int(old_pid)}\n"
        f"$src = {ps_q(str(src_exe))}\n"
        f"$dst = {ps_q(str(dst_exe))}\n"
        f"$self = {ps_q(str(script_path))}\n"
        "for ($i = 0; $i -lt 120; $i++) {\n"
        "  if (-not (Get-Process -Id $oldPid -ErrorAction SilentlyContinue)) { break }\n"
        "  Start-Sleep -Milliseconds 250\n"
        "}\n"
        "Start-Sleep -Milliseconds 300\n"
        "$launch = $src\n"
        "if ($src -ne $dst) {\n"
        "  $copied = $false\n"
        "  for ($r = 0; $r -lt 20; $r++) {\n"
        "    try {\n"
        "      Copy-Item -LiteralPath $src -Destination $dst -Force -ErrorAction Stop\n"
        "      $copied = $true\n"
        "      break\n"
        "    } catch {\n"
        "      Start-Sleep -Milliseconds 300\n"
        "    }\n"
        "  }\n"
        "  if ($copied) { $launch = $dst }\n"
        "}\n"
        "if (Test-Path -LiteralPath $launch) {\n"
        "  Start-Process -FilePath $launch\n"
        "}\n"
        "Remove-Item -LiteralPath $self -Force -ErrorAction SilentlyContinue\n"
    )


class UpdateManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._state = {
            'state': 'idle',            # idle | downloading | ready | applying | error
            'version': '',
            'asset_name': '',
            'downloaded_bytes': 0,
            'total_bytes': 0,
            'percent': 0,
            'downloaded_path': '',
            'error': '',
        }
        self._exit_callback = None

    def set_exit_callback(self, fn):
        self._exit_callback = fn

    def snapshot(self) -> dict:
        with self._lock:
            return {**self._state, 'supported': is_self_update_supported()}

    def start_download(self, download_url: str, asset_name: str, version: str) -> dict:
        _validate_url(download_url)
        clean_name = _validate_asset_name(asset_name)
        with self._lock:
            if self._state['state'] == 'downloading':
                return {**self._state, 'supported': is_self_update_supported()}
            dest = _updates_dir() / clean_name
            if dest.is_file() and dest.stat().st_size > 1024 and _is_valid_pe(dest) and self._state.get('version') == version:
                self._state.update({
                    'state': 'ready',
                    'version': version,
                    'asset_name': clean_name,
                    'downloaded_bytes': dest.stat().st_size,
                    'total_bytes': dest.stat().st_size,
                    'percent': 100,
                    'downloaded_path': str(dest),
                    'error': '',
                })
                return {**self._state, 'supported': is_self_update_supported()}
            self._state.update({
                'state': 'downloading',
                'version': version,
                'asset_name': clean_name,
                'downloaded_bytes': 0,
                'total_bytes': 0,
                'percent': 0,
                'downloaded_path': '',
                'error': '',
            })

        threading.Thread(
            target=self._download_worker,
            args=(download_url, clean_name, version),
            daemon=True,
        ).start()
        return self.snapshot()

    def _download_worker(self, url: str, clean_name: str, version: str):
        dest = _updates_dir() / clean_name
        part = dest.with_suffix('.exe.part')
        try:
            with requests.get(
                url,
                stream=True,
                timeout=(10, 60),
                headers={'User-Agent': 'LarkAgentX'},
            ) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get('Content-Length') or 0)
                downloaded = 0
                with open(part, 'wb') as f:
                    for chunk in resp.iter_content(chunk_size=128 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        downloaded += len(chunk)
                        pct = int(min(99, downloaded * 100 / total)) if total > 0 else 0
                        with self._lock:
                            self._state.update({
                                'downloaded_bytes': downloaded,
                                'total_bytes': total,
                                'percent': pct,
                            })
            if not _is_valid_pe(part):
                part.unlink(missing_ok=True)
                raise ValueError('下载的文件不是有效的 Windows 可执行程序（可能被网络代理拦截）')
            os.replace(part, dest)
            size = dest.stat().st_size
            with self._lock:
                self._state.update({
                    'state': 'ready',
                    'version': version,
                    'asset_name': clean_name,
                    'downloaded_bytes': size,
                    'total_bytes': size,
                    'percent': 100,
                    'downloaded_path': str(dest),
                    'error': '',
                })
        except Exception as e:
            part.unlink(missing_ok=True)
            with self._lock:
                self._state.update({'state': 'error', 'error': f'下载失败: {e}'})

    def apply_update(self) -> dict:
        if not is_self_update_supported():
            raise ValueError('当前不是 Windows 桌面版可执行程序，无法一键重启更新，请手动下载替换')
        with self._lock:
            if self._state['state'] != 'ready' or not self._state['downloaded_path']:
                raise ValueError('尚未完成更新包下载')
            src = Path(self._state['downloaded_path'])
            if not src.is_file() or not _is_valid_pe(src):
                self._state['state'] = 'idle'
                raise ValueError('已下载的更新包不存在或已损坏，请重新下载')
            self._state['state'] = 'applying'

        cur_exe = Path(os.path.abspath(sys.executable))
        dst = cur_exe.parent / src.name
        # 测试目标目录是否可写, 不可写则直接从 updates 目录启动新版
        try:
            probe = cur_exe.parent / f'.larkx-upd-{os.getpid()}.tmp'
            probe.write_bytes(b'ok')
            probe.unlink(missing_ok=True)
        except OSError:
            dst = src

        script_path = _updates_dir() / f'apply_update_{os.getpid()}.ps1'
        script_path.write_text(build_apply_script(os.getpid(), src, dst, script_path), encoding='utf-8-sig')
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'DETACHED_PROCESS', 0)
        subprocess.Popen(
            ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
             '-WindowStyle', 'Hidden', '-File', str(script_path)],
            creationflags=flags,
            close_fds=True,
        )

        # 稍微延迟退出, 确保 HTTP 响应先返回给前端
        def _exit_soon():
            import time
            time.sleep(0.35)
            if callable(self._exit_callback):
                self._exit_callback()
            else:
                os._exit(0)

        threading.Thread(target=_exit_soon, daemon=True).start()
        return {'ok': True, 'target': str(dst)}
