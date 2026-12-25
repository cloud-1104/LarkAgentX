"""构建轻量化单文件 Windows 可执行程序 dist/LarkAgentX.exe。

用法(在项目根目录):
    .venv\\Scripts\\python.exe desktop\\build_exe.py
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DESKTOP = ROOT / 'desktop'
SRC_ICON = ROOT / 'static' / 'resource' / 'mascot' / 'laptop.webp'
OUT_ICON = DESKTOP / 'LarkAgentX.ico'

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


def build():
    make_icon()
    sep = ';'
    cmd = [
        sys.executable, '-m', 'PyInstaller',
        '--noconfirm',
        '--clean',
        '--onefile',
        '--windowed',
        '--name', 'LarkAgentX',
        '--icon', str(OUT_ICON),
        '--distpath', str(ROOT / 'dist'),
        '--workpath', str(ROOT / 'build' / 'pyinstaller'),
        '--specpath', str(ROOT / 'build'),
        '--add-data', f'{ROOT / "larkx" / "proto" / "cmd_map.json"}{sep}larkx/proto',
        '--add-data', f'{ROOT / "larkx" / "web" / "static"}{sep}larkx/web/static',
        '--add-data', f'{OUT_ICON}{sep}.',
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
    exe = ROOT / 'dist' / 'LarkAgentX.exe'
    size_mb = exe.stat().st_size / (1024 * 1024)
    print(f'打包完成: {exe} ({size_mb:.1f} MB)')


if __name__ == '__main__':
    build()
