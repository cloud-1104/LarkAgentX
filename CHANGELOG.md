# 更新日志

## v1.1.2 (2026-12-25)

### 新增
- **桌面单文件 `.exe`**：免安装 Python / Node / git，内置吉祥物图标、无黑框托盘常驻、单实例防重复。
- **首次启动引导**：弹窗询问是否设置开机自启（写入 `HKCU\...\Run`，无需管理员权限），启动后自动打开浏览器扫码登录。
- **外部对话直调 `lark`**：自动在 `~/.larkx/bin/lark.cmd` 生成包装脚本并加入用户 `PATH`，外部 Gemini / GPT / Claude 对话窗口可直接调用 `lark send` 等命令。
- **接收图片能力**：支持独立 `IMAGE` 消息和 `POST` / `TEXT` 富文本多图，按魔数识别格式并兼容加密图片解密，按需下载并透传给 `Codex`（`-i`）/ `Claude Code` / `Antigravity`（`--add-dir`）。
- **Antigravity (`agy`) CLI 后端**：基于 `stream-json` 无长度限制输入、支持 `--conversation` 续聊及图片目录挂载。
- **模型列表获取**：新增 `GET /api/models` 与控制台「获取」下拉选择器（`agy` 实时拉取、`codex` 读取本地缓存、`claude` 常用别名）。
- **会话专属规则**：控制台聊天页右上角新增「规则」弹窗，支持为每个群聊/私聊单独配置提示词，下一条消息立即生效。
- **允许访问目录（软隔离）**：设置页新增 `allowed_dirs` 列表，通过提示词限制 Agent 仅访问指定目录（不影响 `lark send` 与 MCP）。
- **版本徽章与更新检查**：控制台右上角展示 `v1.1.2`，点击可检查 GitHub Releases 新版本、查看更新日志并直接下载新版 `.exe`。

### 修复
- 修复 `POST` 富文本图片 `ImageSetV2.ImageAttribute.attribute.{width,height}` 与 `lark.entities.Crypto.cipher`（`secret`/`nonce`/`additionalData`）字段差异导致解析失败的问题。
- 修复 `listener.py` 永久缓存失败姓名查询（`None`）导致会话与成员长期显示纯数字 ID 的问题。
- 修复 Windows 无窗口模式下调用 Agent/CLI 子进程弹出黑框的问题（统一添加 `CREATE_NO_WINDOW`）。
- 修复切换 Agent 后端后旧模型名过滤导致下拉列表显示为空的问题。
