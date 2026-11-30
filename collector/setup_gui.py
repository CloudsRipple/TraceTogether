#!/usr/bin/env python3
"""Zero-dependency Cross-Platform Setup GUI for TraceTogether.

Starts a lightweight 127.0.0.1 local setup page and opens the user's system
browser (works reliably on Windows 10/11, macOS, and Linux without requiring
tkinter or Electron). Users simply enter their nickname and family-group email,
click one button, and the tool installs the silent OS background sync job and
runs the initial sync immediately.
"""

from __future__ import annotations

import json
import os
import platform
import socket
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict

from agent import load_bundled_defaults, load_json_file, run_sync_once
from ccsw_reader import default_cc_switch_db_path, discover_agy_transcripts, parse_since_timestamp
from service_installer import (
    config_file_path,
    install_background_service,
    state_file_path,
    uninstall_background_service,
)

SETUP_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>TraceTogether · 客户端初始设置</title>
  <style>
    :root {
      --bg: #f7f6f2;
      --surface: #ffffff;
      --subtle: #f1efe9;
      --border: #e5e2d9;
      --ink: #171715;
      --ink-2: #57544d;
      --muted: #8c887e;
      --ok: #0f766e;
      --ok-bg: rgba(15, 118, 110, 0.09);
      --danger: #dc2626;
      --danger-bg: rgba(220, 38, 38, 0.08);
      --sans: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Microsoft YaHei", "Segoe UI", sans-serif;
      --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      display: grid;
      place-items: center;
      background: var(--bg);
      color: var(--ink);
      font-family: var(--sans);
      padding: 24px 16px;
      -webkit-font-smoothing: antialiased;
    }
    .card {
      width: 460px;
      max-width: 100%;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 28px;
      box-shadow: 0 8px 30px rgba(23, 23, 21, 0.05);
    }
    .brand {
      display: flex; align-items: center; gap: 10px;
      margin-bottom: 18px;
    }
    .mark {
      width: 30px; height: 30px; border-radius: 8px;
      background: var(--ink); color: #fff;
      display: grid; place-items: center;
    }
    h1 { margin: 0; font-size: 18px; font-weight: 700; letter-spacing: -0.02em; }
    .sub { font-size: 13px; color: var(--muted); margin-bottom: 20px; line-height: 1.5; }
    .env-box {
      background: var(--subtle);
      border-radius: 10px;
      padding: 10px 12px;
      font-size: 12px;
      color: var(--ink-2);
      margin-bottom: 18px;
      font-family: var(--mono);
    }
    .field { margin-bottom: 14px; }
    .field label {
      display: block;
      font-size: 12.5px;
      font-weight: 600;
      margin-bottom: 5px;
      color: var(--ink-2);
    }
    input {
      width: 100%;
      padding: 9px 12px;
      border: 1px solid var(--border);
      border-radius: 9px;
      font-size: 14px;
      font-family: var(--sans);
      color: var(--ink);
      background: var(--surface);
    }
    input:focus { outline: none; border-color: var(--ink); }
    details {
      margin: 14px 0 18px;
      border-top: 1px solid var(--border);
      padding-top: 12px;
    }
    summary {
      cursor: pointer;
      font-size: 12px;
      color: var(--muted);
      font-weight: 600;
      user-select: none;
    }
    .btn {
      width: 100%;
      border: 1px solid var(--ink);
      background: var(--ink);
      color: #fff;
      padding: 11px 16px;
      border-radius: 10px;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
      transition: opacity .15s;
    }
    .btn:hover { opacity: .9; }
    .btn:disabled { opacity: .5; cursor: wait; }
    .btn-secondary {
      margin-top: 8px;
      background: transparent;
      border-color: var(--border);
      color: var(--muted);
      font-size: 12.5px;
      padding: 8px;
    }
    .btn-secondary:hover { color: var(--danger); border-color: rgba(220,38,38,.3); }
    .result {
      display: none;
      margin-top: 16px;
      padding: 12px 14px;
      border-radius: 10px;
      font-size: 13px;
      line-height: 1.55;
    }
    .result.ok { display: block; background: var(--ok-bg); color: var(--ok); }
    .result.err { display: block; background: var(--danger-bg); color: var(--danger); }
  </style>
</head>
<body>
  <div class="card">
    <div class="brand">
      <div class="mark">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12h4l3-8 4 16 3-8h4"/></svg>
      </div>
      <h1>TraceTogether 初始绑定</h1>
    </div>
    <div class="sub">
      独立运行于系统后台（非 Antigravity 插件），只读同步本机 Token 统计，不读取任何账号密码或对话内容。
    </div>

    <div class="env-box" id="envInfo">正在检测本机环境...</div>

    <div class="field">
      <label for="fMember">你的称呼 / 昵称</label>
      <input id="fMember" placeholder="例如：小明" autocomplete="off" />
    </div>

    <div class="field">
      <label for="fEmail">你加入家庭组的 Google 邮箱</label>
      <input id="fEmail" type="email" placeholder="例如：xiaoming@gmail.com" autocomplete="off" />
    </div>

    <details id="advDetails">
      <summary>高级连接参数（通常已预填，无需修改）</summary>
      <div style="margin-top:12px">
        <div class="field">
          <label for="fServer">面板服务器地址</label>
          <input id="fServer" placeholder="https://tracetogether.example.workers.dev" />
        </div>
        <div class="field">
          <label for="fToken">上报密钥 (Ingest Token)</label>
          <input id="fToken" type="password" placeholder="必填上报密钥" />
        </div>
        <div class="field" style="margin-bottom:0">
          <label for="fAccount">家庭组池标识</label>
          <input id="fAccount" placeholder="family-ultra" />
        </div>
      </div>
    </details>

    <button class="btn" id="btnInstall">保存并开启后台自动同步</button>
    <button class="btn btn-secondary" id="btnUninstall">卸载本机后台同步任务</button>

    <div class="result" id="resBox"></div>
  </div>

  <script>
    const $ = (id) => document.getElementById(id);
    const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

    async function init() {
      const r = await fetch("/api/local-info").then(x => x.json());
      $("envInfo").textContent =
        `系统: ${r.os} · CC Switch 库: ${r.has_db ? "已检测到" : "未安装(走原生日志)"} · 本地会话: ${r.transcript_count} 个`;
      $("fMember").value = r.member || "";
      $("fEmail").value = r.email || "";
      $("fServer").value = r.server || "";
      $("fToken").value = r.token || "";
      $("fAccount").value = r.account || "family-ultra";
      if (!r.server || !r.token) {
        $("advDetails").open = true;
      }
    }

    $("btnInstall").addEventListener("click", async () => {
      const member = $("fMember").value.trim();
      const email = $("fEmail").value.trim();
      const server = $("fServer").value.trim();
      const token = $("fToken").value.trim();
      const account = $("fAccount").value.trim() || "family-ultra";

      const box = $("resBox");
      if (!member) { box.className = "result err"; box.textContent = "请填写你的称呼"; return; }
      if (!email || !email.includes("@")) { box.className = "result err"; box.textContent = "请填写你加入家庭组的邮箱"; return; }
      if (!server || !token) {
        $("advDetails").open = true;
        box.className = "result err";
        box.textContent = "请展开高级参数填写服务器地址与上报密钥";
        return;
      }

      $("btnInstall").disabled = true;
      $("btnInstall").textContent = "正在同步首次数据并注册后台服务...";
      box.className = "result";

      try {
        const res = await fetch("/api/install", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ member, email, server, token, account }),
        });
        const data = await res.json();
        if (!res.ok || !data.ok) throw new Error(data.error || "安装失败");
        box.className = "result ok";
        box.innerHTML =
          `<b>✓ 配置完成并已开启开机自启！</b><br/>` +
          `${esc(data.service_msg)}<br/>` +
          `首次同步：已上传 ${Number(data.sync.logs_upserted || 0)} 条近期明细 + ${Number(data.sync.rollups_upserted || 0)} 条历史日汇总。<br/>` +
          `<span style="opacity:.8">现在可以直接关闭此页面（原安装包文件夹也可随意删除）。</span>`;
      } catch (e) {
        box.className = "result err";
        box.textContent = "错误：" + e.message;
      } finally {
        $("btnInstall").disabled = false;
        $("btnInstall").textContent = "保存并开启后台自动同步";
      }
    });

    $("btnUninstall").addEventListener("click", async () => {
      const r = await fetch("/api/uninstall", { method: "POST" }).then(x => x.json());
      const box = $("resBox");
      box.className = "result ok";
      box.textContent = r.message || "已卸载后台任务";
    });

    init();
  </script>
</body>
</html>
"""


def run_setup_gui() -> int:
    src_dir = Path(__file__).resolve().parent
    defaults = load_bundled_defaults(src_dir)

    def merged_info() -> Dict[str, Any]:
        saved = load_json_file(config_file_path())
        db_path = default_cc_switch_db_path()
        transcripts = discover_agy_transcripts()
        return {
            "os": f"{platform.system()} {platform.release()}",
            "hostname": socket.gethostname(),
            "has_db": db_path.is_file(),
            "transcript_count": len(transcripts),
            "member": saved.get("member") or defaults.get("member", ""),
            "email": saved.get("email") or defaults.get("email", ""),
            "server": saved.get("server") or defaults.get("server", ""),
            "token": saved.get("token") or defaults.get("token", ""),
            "account": saved.get("account") or defaults.get("account", "family-ultra"),
        }

    last_activity = [time.time()]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, obj: Dict[str, Any], code: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            last_activity[0] = time.time()
            if self.path == "/api/local-info":
                self._send_json(merged_info())
                return
            raw = SETUP_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            last_activity[0] = time.time()
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}

            if self.path == "/api/uninstall":
                ok, msg = uninstall_background_service()
                self._send_json({"ok": ok, "message": msg})
                return

            if self.path == "/api/install":
                try:
                    member = str(body.get("member", "")).strip()
                    email = str(body.get("email", "")).strip()
                    server = str(body.get("server", "")).strip()
                    token = str(body.get("token", "")).strip()
                    account = str(body.get("account", "")).strip() or "family-ultra"
                    if not member or not email or not server or not token:
                        self._send_json({"ok": False, "error": "必填字段不能为空"}, 400)
                        return

                    # 1. Run initial sync first so bad URL/token fails immediately with clear feedback
                    saved_cfg = load_json_file(config_file_path())
                    since_raw = str(saved_cfg.get("since") or defaults.get("since", "")).strip()
                    sync_res = run_sync_once(
                        server_url=server,
                        token=token,
                        member_name=member,
                        member_email=email,
                        machine_id="",
                        account_label=account,
                        source_mode="auto",
                        apps=["agy"],
                        db_path=default_cc_switch_db_path(),
                        state_path=state_file_path(),
                        detail_days=7,
                        min_created_at=parse_since_timestamp(since_raw),
                    )
                    # 2. Register OS background service
                    ok, svc_msg, _ = install_background_service(
                        src_dir=src_dir,
                        server=server,
                        token=token,
                        member=member,
                        email=email,
                        account=account,
                        since=since_raw,
                    )
                    if not ok:
                        self._send_json({"ok": False, "error": svc_msg}, 500)
                        return
                    self._send_json({"ok": True, "service_msg": svc_msg, "sync": sync_res})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 500)
                return

            self._send_json({"error": "not found"}, 404)

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    print(f"[TraceTogether Setup] 已启动本地配置向导: {url}")
    print("[TraceTogether Setup] 若浏览器未自动弹出，请手动复制上方链接打开。（闲置 15 分钟自动退出）")
    webbrowser.open(url)

    def watchdog() -> None:
        while True:
            time.sleep(15)
            if time.time() - last_activity[0] > 900:
                httpd.shutdown()
                break

    threading.Thread(target=watchdog, daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_setup_gui())
