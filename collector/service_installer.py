#!/usr/bin/env python3
"""Cross-platform OS background service installer for TraceTogether.

Runs completely OUTSIDE Antigravity as a native OS background job:
- macOS: ~/Library/LaunchAgents/com.tracetogether.collector.plist (launchd)
- Windows: Windows Task Scheduler ('TraceTogetherCollector') via windowless VBScript + pythonw.exe
- Linux: ~/.config/systemd/user/tracetogether-collector.service (with crontab fallback)

Copies collector scripts into ~/.tracetogether/bin so deleting the downloaded ZIP
folder afterwards never breaks background synchronization.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Tuple

from ccsw_reader import get_real_home_dir

LAUNCHD_LABEL = "com.tracetogether.collector"
WINDOWS_TASK_NAME = "TraceTogetherCollector"
SYSTEMD_UNIT_NAME = "tracetogether-collector.service"


def app_home_dir() -> Path:
    return get_real_home_dir() / ".tracetogether"


def bin_dir() -> Path:
    return app_home_dir() / "bin"


def config_file_path() -> Path:
    return app_home_dir() / "config.json"


def state_file_path() -> Path:
    return app_home_dir() / "state.json"


def stage_runtime_files(src_dir: Path) -> Path:
    target = bin_dir()
    target.mkdir(parents=True, exist_ok=True)
    for name in ("agent.py", "ccsw_reader.py", "service_installer.py", "setup_gui.py", "defaults.json"):
        src = src_dir / name
        if src.is_file():
            shutil.copy2(src, target / name)
    return target


def write_user_config(
    server: str,
    token: str,
    member: str,
    email: str,
    account: str = "family-ultra",
    detail_days: int = 7,
    since: str = "",
) -> Path:
    cfg_path = config_file_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    existing: Dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            existing = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    existing.update(
        {
            "server": server.strip().rstrip("/"),
            "token": token.strip(),
            "member": member.strip(),
            "email": email.strip(),
            "account": account.strip() or "family-ultra",
            "source": existing.get("source", "auto"),
            "apps": existing.get("apps", "agy"),
            "detail_days": int(detail_days),
            "since": since.strip() or str(existing.get("since", "")).strip(),
        }
    )
    tmp = cfg_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, cfg_path)
    return cfg_path


def _resolve_python_for_background() -> str:
    exe = Path(sys.executable).resolve()
    if os.name == "nt":
        # Prefer pythonw.exe on Windows so background sync never flashes a console window
        pw = exe.with_name("pythonw.exe")
        if pw.is_file():
            return str(pw)
    return str(exe)


def _install_macos(staged_bin: Path, cfg_path: Path, interval_sec: int) -> Tuple[bool, str]:
    agents_dir = get_real_home_dir() / "Library" / "LaunchAgents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    plist_path = agents_dir / f"{LAUNCHD_LABEL}.plist"
    py_bin = _resolve_python_for_background()
    log_out = str(app_home_dir() / "collector.log")
    log_err = str(app_home_dir() / "collector.err.log")

    plist_data = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [
            py_bin,
            str(staged_bin / "agent.py"),
            "--config",
            str(cfg_path),
            "--once",
        ],
        "RunAtLoad": True,
        "StartInterval": max(60, int(interval_sec)),
        "StandardOutPath": log_out,
        "StandardErrorPath": log_err,
        "ProcessType": "Background",
    }
    with plist_path.open("wb") as fp:
        plistlib.dump(plist_data, fp)

    uid = os.getuid()
    subprocess.run(
        ["launchctl", "bootout", f"gui/{uid}", str(plist_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    res = subprocess.run(
        ["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        # Fallback for older macOS versions
        subprocess.run(["launchctl", "unload", str(plist_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        res2 = subprocess.run(["launchctl", "load", str(plist_path)], capture_output=True, text=True)
        if res2.returncode != 0:
            return False, f"launchctl failed: {res2.stderr.strip() or res.stderr.strip()}"
    return True, f"macOS LaunchAgent 已启用 ({plist_path})"


def _install_windows(staged_bin: Path, cfg_path: Path, interval_sec: int) -> Tuple[bool, str]:
    py_bin = _resolve_python_for_background()
    agent_py = staged_bin / "agent.py"
    log_path = app_home_dir() / "collector.log"

    # VBScript wrapper guarantees 100% windowless execution (window style 0) even if python.exe is used
    vbs_path = staged_bin / "run_hidden.vbs"
    cmd_str = f'""{py_bin}"" ""{agent_py}"" --config ""{cfg_path}"" --once >> ""{log_path}"" 2>&1'
    vbs_code = (
        'Set WshShell = CreateObject("WScript.Shell")\r\n'
        f'WshShell.Run "cmd.exe /c {cmd_str}", 0, False\r\n'
    )
    vbs_path.write_text(vbs_code, encoding="utf-8")

    minutes = max(1, round(interval_sec / 60))
    tr_arg = f'wscript.exe //B //NoLogo "{vbs_path}"'
    res = subprocess.run(
        [
            "schtasks",
            "/Create",
            "/F",
            "/SC",
            "MINUTE",
            "/MO",
            str(minutes),
            "/TN",
            WINDOWS_TASK_NAME,
            "/TR",
            tr_arg,
        ],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return False, f"Windows 计划任务注册失败: {res.stderr.strip() or res.stdout.strip()}"
    return True, f"Windows 后台计划任务已启用 ({WINDOWS_TASK_NAME}, 每 {minutes} 分钟静默同步)"


def _install_linux(staged_bin: Path, cfg_path: Path, interval_sec: int) -> Tuple[bool, str]:
    py_bin = _resolve_python_for_background()
    unit_dir = get_real_home_dir() / ".config" / "systemd" / "user"
    if shutil.which("systemctl"):
        unit_dir.mkdir(parents=True, exist_ok=True)
        unit_path = unit_dir / SYSTEMD_UNIT_NAME
        unit_text = (
            "[Unit]\n"
            "Description=TraceTogether Usage Collector\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f'ExecStart="{py_bin}" "{staged_bin / "agent.py"}" --config "{cfg_path}" --interval {max(60, int(interval_sec))}\n'
            "Restart=always\n"
            "RestartSec=20\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )
        unit_path.write_text(unit_text, encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
        res = subprocess.run(
            ["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT_NAME],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return True, f"Linux systemd 用户服务已启用 ({unit_path})"

    # Crontab fallback
    if shutil.which("crontab"):
        minutes = max(1, round(interval_sec / 60))
        marker = "# tracetogether-collector"
        line = f'*/{minutes} * * * * "{py_bin}" "{staged_bin / "agent.py"}" --config "{cfg_path}" --once >> "{app_home_dir() / "collector.log"}" 2>&1 {marker}'
        cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
        existing_lines = [
            ln for ln in (cur.stdout.splitlines() if cur.returncode == 0 else []) if marker not in ln
        ]
        existing_lines.append(line)
        proc = subprocess.run(
            ["crontab", "-"],
            input="\n".join(existing_lines) + "\n",
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            return True, f"Linux crontab 定时任务已启用 (每 {minutes} 分钟)"

    return False, "未找到 systemctl 或 crontab，无法自动注册 Linux 后台服务"


def install_background_service(
    src_dir: Path,
    server: str,
    token: str,
    member: str,
    email: str,
    account: str = "family-ultra",
    detail_days: int = 7,
    since: str = "",
    interval_sec: int = 120,
) -> Tuple[bool, str, Path]:
    staged = stage_runtime_files(src_dir)
    cfg_path = write_user_config(
        server=server,
        token=token,
        member=member,
        email=email,
        account=account,
        detail_days=detail_days,
        since=since,
    )
    if sys.platform == "darwin":
        ok, msg = _install_macos(staged, cfg_path, interval_sec)
    elif os.name == "nt":
        ok, msg = _install_windows(staged, cfg_path, interval_sec)
    else:
        ok, msg = _install_linux(staged, cfg_path, interval_sec)
    return ok, msg, cfg_path


def uninstall_background_service() -> Tuple[bool, str]:
    if sys.platform == "darwin":
        plist_path = get_real_home_dir() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        uid = os.getuid()
        if plist_path.is_file():
            subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist_path)], capture_output=True)
            subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True)
            plist_path.unlink(missing_ok=True)
        return True, "已移除 macOS LaunchAgent 后台任务"
    if os.name == "nt":
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", WINDOWS_TASK_NAME], capture_output=True)
        return True, "已移除 Windows 后台计划任务"
    unit_path = get_real_home_dir() / ".config" / "systemd" / "user" / SYSTEMD_UNIT_NAME
    if shutil.which("systemctl") and unit_path.is_file():
        subprocess.run(["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT_NAME], capture_output=True)
        unit_path.unlink(missing_ok=True)
    if shutil.which("crontab"):
        cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
        if cur.returncode == 0 and "tracetogether-collector" in cur.stdout:
            kept = [ln for ln in cur.stdout.splitlines() if "tracetogether-collector" not in ln]
            subprocess.run(["crontab", "-"], input="\n".join(kept) + "\n", capture_output=True, text=True)
    return True, "已移除 Linux 后台定时任务"
