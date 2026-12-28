"""构建轻量化单文件 Windows 可执行程序 dist/LarkAgentX-v<version>.exe。

用法(在项目根目录):
    .venv\\Scripts\\python.exe desktop\\build_exe.py
    .venv\\Scripts\\python.exe desktop\\build_exe.py --version 1.1.3
"""
import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DESKTOP = ROOT / 'desktop'
SRC_ICON = ROOT / 'static' / 'resource' / 'mascot' / 'laptop.webp'
OUT_ICON = DESKTOP / 'LarkAgentX.ico'


def _read_default_version() -> str:
    init_py = ROOT / 'larkx' / '__init__.py'
    m = re.search(r'__app_version__\s*=\s*["\']([^"\']+)["\']', init_py.read_text(encoding='utf-8'))
    return m.group(1) if m else '1.2.3'


DEFAULT_VERSION = _read_default_version()

EXCLUDES = [
    'tkinter',
    '_tkinter',
    'matplotlib',
    'numpy',
    'pandas',
    'scipy',
    'pytest',
    'IPython',
    'jupyter',
    'notebook',
    'unittest',
    'pydoc',
    'doctest',
    'xmlrpc',
    'ftplib',
    'imaplib',
    'poplib',
    'smtplib',
    'nntplib',
    'telnetlib',
    'PyQt5',
    'PyQt6',
    'PySide2',
    'PySide6',
    'wx',
    'curses',
    'turtle',
    'lib2to3',
]

HIDDEN_IMPORTS = [
    'uvicorn.logging',
    'uvicorn.loops.auto',
    'uvicorn.protocols.http.auto',
    'uvicorn.protocols.websockets.auto',
    'uvicorn.lifespan.on',
    'socks',
    'cryptography.hazmat.primitives.ciphers.aead',
    'cryptography.hazmat.backends.openssl',
    'cryptography.fernet',
    'paramiko',
    'bcrypt',
    'nacl',
    'openpyxl',
    'et_xmlfile',
    'xlrd',
    'pypdf',
    'pystray._win32',
    'sqlalchemy.dialects.sqlite',
    'larkx.proto.lark_all_pb2',
    'larkx.proto.proto_pb2',
]


def make_icon():
    from PIL import Image
    img = Image.open(SRC_ICON).convert('RGBA')
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    w, h = img.size
    side = max(w, h)
    pad = int(side * 0.04)
    canvas = Image.new('RGBA', (side + pad * 2, side + pad * 2), (0, 0, 0, 0))
    canvas.paste(img, ((canvas.width - w) // 2, (canvas.height - h) // 2), img)
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    canvas.save(OUT_ICON, format='ICO', sizes=sizes)
    print(f'生成图标: {OUT_ICON} (源: {SRC_ICON.name})')


def build_lark_shim() -> Path:
    """用 Windows 自带的 .NET Framework 编译控制台入口。"""
    compiler = Path(os.environ['WINDIR']) / 'Microsoft.NET' / 'Framework' / 'v4.0.30319' / 'csc.exe'
    shim = ROOT / 'build' / 'lark.exe'
    shim.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([str(compiler), '/nologo', '/codepage:65001', '/optimize+', f'/out:{shim}',
                    str(DESKTOP / 'LarkShim.cs')], check=True)
    return shim


def build(version: str = DEFAULT_VERSION):
    """将桌面程序和控制台入口打包成单文件。"""
    ver = version.strip().lstrip('vV')
    if not ver:
        raise SystemExit('版本号不能为空')
    name = f'LarkAgentX-v{ver}'
    shim = build_lark_shim()
    make_icon()
    sep = ';'
    cmd = [
        sys.executable, '-m', 'PyInstaller',
        '--noconfirm',
        '--clean',
        '--onefile',
        '--windowed',
        '--name', name,
        '--icon', str(OUT_ICON),
        '--distpath', str(ROOT / 'dist'),
        '--workpath', str(ROOT / 'build' / 'pyinstaller'),
        '--specpath', str(ROOT / 'build'),
        '--add-data', f'{ROOT / "larkx" / "proto" / "cmd_map.json"}{sep}larkx/proto',
        '--add-data', f'{ROOT / "larkx" / "web" / "static"}{sep}larkx/web/static',
        '--add-data', f'{OUT_ICON}{sep}.',
        '--add-data', f'{shim}{sep}.',
        '--paths', str(ROOT),
    ]
    for mod in HIDDEN_IMPORTS:
        cmd += ['--hidden-import', mod]
    for mod in EXCLUDES:
        cmd += ['--exclude-module', mod]
    cmd.append(str(DESKTOP / 'launcher.py'))

    print('开始打包:', ' '.join(cmd[:10]), '...')
    r = subprocess.run(cmd, cwd=str(ROOT))
    if r.returncode != 0:
        raise SystemExit(r.returncode)
    exe = ROOT / 'dist' / f'{name}.exe'
    size_mb = exe.stat().st_size / (1024 * 1024)
    print(f'打包完成: {exe} ({size_mb:.1f} MB)')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='构建带版本号的 LarkAgentX 单文件 exe')
    parser.add_argument('--version', default=DEFAULT_VERSION, help=f'打包版本号(默认 {DEFAULT_VERSION})')
    build(parser.parse_args().version)
