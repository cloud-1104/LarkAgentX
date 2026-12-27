"""Windows 桌面版命令入口回归。运行 python -m unittest dev.test_desktop_reply。"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop import build_exe, launcher

PROBE_EXIT_CODE = 7
POWERSHELL_TIMEOUT_SECONDS = 15


@unittest.skipUnless(os.name == 'nt', '仅适用于 Windows 桌面版')
class DesktopReplyTests(unittest.TestCase):
    def test_multiline_arguments(self):
        """通过 PowerShell 核对升级后收到的完整正文、尾部参数和退出码。"""
        shim = build_exe.build_lark_shim()
        with tempfile.TemporaryDirectory(prefix='lark reply ') as home:
            bin_dir = Path(home) / 'bin'
            bin_dir.mkdir()
            batch = bin_dir / 'lark.cmd'
            batch.write_bytes(b'@echo off\r\r\n"C:\\Apps\\LarkAgentX.exe" %*\r\r\n')
            with patch.dict(os.environ, LARKX_HOME=home), patch.object(sys, 'frozen', True, create=True), \
                    patch.object(sys, '_MEIPASS', str(shim.parent), create=True), patch.object(launcher, '_add_bin_to_user_path'):
                launcher._install_lark_shim()
            self.assertFalse(batch.exists())

            # 入口指向当前 Python，只回显参数，不连接飞书。
            env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ['PATH'])
            for newline, reply_flag in (('\n', '--root'), ('\r\n', '--quote')):
                with self.subTest(newline=repr(newline), reply_flag=reply_flag):
                    body = newline.join(['处理结果如下：', '', '- 第一项 ✅', '- 第二项 100% & 完成'])
                    probe = f'import json, sys; print(json.dumps(sys.argv[1:])); sys.exit({PROBE_EXIT_CODE})'
                    command = f"lark -c '{probe}' send 123 -m '{body}' {reply_flag} 456 --account demo\nexit $LASTEXITCODE"
                    encoded = base64.b64encode(command.encode('utf-16-le')).decode('ascii')
                    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
                                            env=env, capture_output=True, timeout=POWERSHELL_TIMEOUT_SECONDS)
                    self.assertEqual(result.returncode, PROBE_EXIT_CODE, result.stderr)
                    self.assertEqual(json.loads(result.stdout), ['send', '123', '-m', body, reply_flag, '456', '--account', 'demo'])
