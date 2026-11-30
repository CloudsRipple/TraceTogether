# TraceTogether — 己方多机 Antigravity 用量汇总与家庭组额度对账面板

基于 [CC Switch (`farion1231/cc-switch`)](https://github.com/farion1231/cc-switch) 的本地数据库读取与 Antigravity 原生日志解析代码移植改造而成。

## 设计原则（两条硬边界）

1. **绝不对 Google 服务器或 Google 服务做任何操作**：不调 Google API、不跑 `agy /usage`、不读系统钥匙串、也不碰 `agy_accounts.json` 等任何包含登录凭据的文件。
2. **只装在你们几个正常使用 AI 额度的机器上，纯本地只读**：把己方所有授权机器的真实 Antigravity 用量集中汇总到同一台服务器的面板上，精确对齐 **5 小时窗口 / 7 天周窗口** 与 **Gemini / 3P（Claude & GPT）分桶**，并支持**纯本地人工额度快照对账**，用来核查家庭组内说好只用 Flow 额度的人有没有偷偷消耗 Antigravity 额度。

## 目录结构

- `cc-switch/` — 上游 CC Switch 开源参考源码（原样保留）
- `collector/` — **零第三方依赖**跨平台采集端（仅需 Python 3.9+ 标准库，支持 macOS / Linux / Windows）
  - `ccsw_reader.py` — 只读读取 `~/.cc-switch/cc-switch.db`（`proxy_request_logs` + `usage_daily_rollups`，复刻 `sql_helpers.rs` 的 fresh-input 归一逻辑），同时内置移植自 CC Switch `session_usage_agy.rs` + `native_models.rs` 的纯本地 Antigravity 日志/Protobuf 读取器（不依赖 CC Switch 桌面端常驻，主键 `agy:<session>:<step>` 完全一致、自动去重）。
  - `agent.py` — 增量断点续传 + gzip 压缩上传，只传统计数字，不传任何凭据或对话正文。
- `server/` — 单体轻量 FastAPI + SQLite (WAL) + 单页 Web 面板（零前端构建、无外部 CDN 依赖）。

---

## 一、服务端部署（Linux / Docker）

```bash
export TRACETOGETHER_INGEST_TOKEN="换成一个强密码"
# 可选：若公网暴露面板，建议同时设置管理员口令
export TRACETOGETHER_ADMIN_TOKEN="面板查看口令"

docker compose up -d --build
```

或直接运行 Python：

```bash
cd server
pip install -r requirements.txt
TRACETOGETHER_INGEST_TOKEN="换成一个强密码" uvicorn app:app --host 0.0.0.0 --port 8787
```

访问 `http://<服务器IP>:8787`。

---

## 二、在己方几台正常使用 AI 的机器上接入采集端

只需拷贝 `collector/` 目录，无需 `pip install`：

```bash
# 1. 本地只读试跑（不上传）
python3 collector/agent.py --dry-run

# 2. 单次同步到服务器（同一家庭组/账号的机器填相同的 --account 标签即可）
python3 collector/agent.py \
  --server http://<服务器IP>:8787 \
  --token "换成一个强密码" \
  --member "我自己" \
  --account "family-group-1" \
  --source auto \
  --once
```

> `--source` 可选值：
> - `auto`（默认）：同时只读 `~/.cc-switch/cc-switch.db` 并用本地 Antigravity 日志补齐 CC Switch 未入库的最新记录，自动去重。
> - `db`：严格只读 `~/.cc-switch/cc-switch.db`。
> - `native`：仅读本机 Antigravity 日志（适合没装 CC Switch 的机器）。

配置后台自动同步：参考 `collector/config.example.json` 写好 `~/.tracetogether/config.json`，然后执行 `collector/install_launchd.sh`（macOS）或 `collector/install_systemd.sh`（Linux）。

---

## 三、怎么用面板核查「有没有人偷偷用 Antigravity 额度」

1. **先看顶部同步完整度**：确认你们自己的所有授权机器均为绿色在线（10 分钟内同步），排除自己某台休眠/离线设备漏报的干扰。
2. **直接对照 5 小时 / 7 天双窗口卡片**：
   - 当你在 Antigravity 界面里发现 Gemini 或 Claude/GPT (3P) 额度突然暴跌或触发限流时，直接看面板顶部的**最近 5 小时**与**最近 7 天**己方总消耗；也可以切到**自定义时段**精确框出掉额时间段。
3. **人工额度快照对账（留证）**：
   - 在「人工额度快照对账」里随手记下每次肉眼看到的剩余额度百分比（例如昨晚 23:00 剩余 `90%`，今早 09:00 剩余 `45%`）。
   - 服务端自动把两笔快照之间 `[T1 → T2]` 己方全部授权机器在对应模型桶（Gemini 或 3P）的真实请求数与 Token 拉出来对账：
     - **🚨 高度疑似外部偷用**：额度明显下降，且己方全部已同步机器同期请求数为 `0`；
     - **⚠️ 消耗比例异常偏低**：单位掉额（每 1%）对应的己方 Token 远低于你的历史中位数，说明区间内混入了未登记设备的外部消耗。
