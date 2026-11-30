# INSTALL_FOR_AI — 外部 AI 自动安装指令（跨平台 Windows / macOS / Linux）

如果你是一个本地 AI 编程助手（如 Claude Code、Codex、Cursor、Windsurf、Cline 等），且用户把本压缩包或解压目录交给你要求「帮我安装 TraceTogether 客户端」，请**严格按以下规范执行**。

---

## 硬性边界（最高优先级，严禁违反）

1. **严禁作为 Antigravity Skill / Plugin / Rule / Hook / MCP 安装！**
   - 绝对不要把任何文件复制到 `~/.gemini/antigravity`、`~/.gemini/config/skills` 或任何 Antigravity 目录中。
   - 本程序必须**完全独立于 Antigravity 之外**，作为操作系统级后台定时任务运行（macOS `launchd` / Windows 任务计划程序 `schtasks` + `wscript` 无黑框静默运行 / Linux `systemd --user` 或 `crontab`）。
2. **只读本地用量，绝不触碰任何账号凭据或对话隐私**：
   - 脚本仅使用 Python 3.9+ 标准库（零 `pip install` 第三方依赖），只读统计本机 `~/.cc-switch/cc-switch.db` 或 Antigravity 本地会话的 Token 计数，绝不读取钥匙串、登录态或向 Google 发起任何请求。

---

## 自动安装步骤

### 第 1 步：检查预置连接配置 (`defaults.json`)

读取当前目录下的 `defaults.json`：
- 若 `"server"` 与 `"token"` 已非空（团队分发的预配置压缩包已内置），**无需**再向用户索要服务器地址或密钥。
- 若 `"server"` 或 `"token"` 为空，请向用户询问面板地址（`server`）与上报密钥（`token`）。

### 第 2 步：确认用户的两个必填身份信息

如果用户在对话中尚未告知，请简短询问用户：
1. **你的称呼 / 昵称**（`--member`，例如 `小明`，用于面板展示）
2. **你加入家庭组的 Google 邮箱**（`--email`，例如 `xiaoming@gmail.com`，用于家庭组对账核验）

> 不要替用户编造昵称或邮箱。

### 第 3 步：检查本机 Python 3.9+ 环境

- **macOS / Linux**：检查 `python3 --version`（需 `>= 3.9`；若 macOS 未装，提示执行 `xcode-select --install` 或 `brew install python`）。
- **Windows**：优先检查 `py -3 -c "import sys; print(sys.version)"` 或 `python -c "import sys; print(sys.version)"`（注意避开 Microsoft Store 空壳别名；若未安装 Python，可执行 `winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements` 安装）。

### 第 4 步：执行一键静默安装命令

在解压后的客户端目录内执行以下单条命令（会自动完成：① 首次增量压缩上传验证 + ② 将运行文件持久化复制到 `~/.tracetogether/bin` + ③ 注册操作系统开机静默定时任务）：

**macOS / Linux：**
```bash
python3 agent.py --install --member "<用户昵称>" --email "<家庭组Google邮箱>"
```

**Windows (PowerShell / CMD)：**
```powershell
py -3 agent.py --install --member "<用户昵称>" --email "<家庭组Google邮箱>"
# 若无 py 启动器则用：
python agent.py --install --member "<用户昵称>" --email "<家庭组Google邮箱>"
```

*(若 `defaults.json` 未预填 `server`/`token`，则在命令末尾额外追加 `--server "<URL>" --token "<TOKEN>"`。)*

### 第 5 步：验证结果并告知用户

命令返回码为 `0` 且输出 JSON 中 `"installed": true` 即代表全部完成。请向用户汇报：
1. 后台服务状态（`service` 字段）及首次同步条数（`initial_sync.logs_upserted` 条近期明细 + `initial_sync.rollups_upserted` 条历史按日合并汇总）。
2. 在线面板查看地址（即 `defaults.json` 中的 `server` 地址）。
3. 提示用户：运行文件已独立安装至 `~/.tracetogether/bin`，**下载的 ZIP 与解压文件夹现在可以随时删除**；日后如需卸载，运行 `python3 ~/.tracetogether/bin/agent.py --uninstall`（Windows 用 `python "%USERPROFILE%\.tracetogether\bin\agent.py" --uninstall`）即可。
