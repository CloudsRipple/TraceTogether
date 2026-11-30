# TraceTogether — 己方多机 Antigravity 用量汇总与额度对账面板

基于 [CC Switch (`farion1231/cc-switch`)](https://github.com/farion1231/cc-switch) 的本地数据库读取与 Antigravity 原生日志解析代码移植改造而成。

## 设计原则

1. **绝不对 Google 服务器或 Google 服务做任何操作**：不调 Google API、不跑 `agy /usage`、不读系统钥匙串、不碰任何凭据文件、前端零外部请求。
2. **只装在己方几台正常使用 AI 额度的机器上**：把己方所有授权机器的真实 Antigravity 用量集中汇总到极简面板，对齐 **5 小时 / 7 天** 双窗口与 **Gemini / 3P** 分桶，自动将 48+ 种 Orchestrator / Worker / Effort 模型变体粗略归并并按统一价格档位计价，搭配**纯本地人工额度快照对账**核查外部偷用。
3. **冷热分层自动合并**：默认最近 7 天（`--detail-days 7`）保留逐条明细，7 天前的老历史自动按日合并进 `daily_rollups`，单机数万条历史压缩至百余行，极省带宽与数据库写入。

## 目录结构

- `collector/` — 零第三方依赖采集端（Python 3.9+ 标准库，支持 macOS / Linux / Windows）
- `worker/` — **Cloudflare Workers + D1（托管 SQLite）免费全栈版**（推荐，0 服务器成本，自带每天自动冷归档 Cron）
- `server/` — Docker / FastAPI + SQLite 自建服务器版（与 `worker/` 共用同一套前端和 API 协议）

---

## 一、服务端部署

### 方式 A：Cloudflare Workers + D1 免费托管（推荐）

免费档每天 10 万次请求 + 5GB SQLite + 500 万读 / 10 万写，直接前后端一体上线：

```bash
cd worker
chmod +x deploy.sh
TRACETOGETHER_INGEST_TOKEN="换成一个强密码" ./deploy.sh
```

脚本会自动完成：安装依赖 → 登录 Cloudflare → 创建 D1 数据库 → 初始化 `schema.sql` → 设置密钥 → `wrangler deploy` 上线。

### 方式 B：自建 Linux / Docker 部署

```bash
export TRACETOGETHER_INGEST_TOKEN="换成一个强密码"
# 可选：公网暴露面板时设置管理员查看口令
export TRACETOGETHER_ADMIN_TOKEN="面板查看口令"

docker compose up -d --build
```

---

## 二、己方机器接入采集端（支持 Windows / macOS / Linux，独立于 Antigravity 之外运行）

客户端完全使用 Python 3.9+ 标准库编写（零第三方依赖），作为**操作系统原生后台任务**运行（macOS `launchd` / Windows 任务计划程序无黑框静默运行 / Linux `systemd`），绝不塞入 Antigravity 内部作为 Skill 或插件。

### 1. 一键生成分发给组员的免配置客户端压缩包 (`TraceTogether-Client.zip`)

管理员在本地运行打包脚本，将面板地址与上报密钥预置进独立客户端压缩包（`dist/` 已在 `.gitignore` 中忽略，不会泄露密钥）：

```bash
python3 scripts/build_client_zip.py \
  --server "https://tracetogether.<你的子域>.workers.dev" \
  --token "你的上报密钥" \
  --account "family-ultra"
```

生成的 `dist/TraceTogether-Client.zip` 发给家庭组队友后，支持两种极简安装方式：
- **人工双击图形向导**：Mac 双击 `双击安装-Mac.command`，Windows 解压后双击 `双击安装-Windows.bat`，在自动弹出的本地配置页填入**昵称**与**加入家庭组的 Google 邮箱**，点击按钮即自动完成首次同步与开机自启注册。
- **丢给外部 AI 一键安装**：将压缩包交给 Claude Code / Codex / Cursor 等任意外部 AI 工具，让其按包内 `INSTALL_FOR_AI.md` 执行 `python3 agent.py --install --member "昵称" --email "邮箱"` 即可静默装好。

### 2. 命令行手动试跑或单次同步

```bash
# 本地试跑（查看 7 天热明细 + 7 天前冷汇总压缩效果，不上传）
python3 collector/agent.py --dry-run

# 打开本地浏览器图形配置向导
python3 collector/agent.py --gui

# 命令行一键注册系统级后台服务并完成首次同步
python3 collector/agent.py \
  --install \
  --server "https://tracetogether.<你的子域>.workers.dev" \
  --token "换成一个强密码" \
  --member "我自己" \
  --email "me@gmail.com" \
  --account "family-ultra"
```
