#!/usr/bin/env python3
"""Build a standalone, cross-platform TraceTogether-Client.zip package.

Supports both:
- Double-click GUI setup on macOS (`双击安装-Mac.command`) & Windows (`双击安装-Windows.bat`)
- Zero-touch external AI installation via `INSTALL_FOR_AI.md` + `agent.py --install`

Pre-populates `defaults.json` inside the built ZIP when `--server` / `--token` are supplied,
without dirtying `collector/defaults.json` in git!
"""

from __future__ import annotations

import argparse
import json
import stat
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COLLECTOR_DIR = ROOT / "collector"
DEFAULT_OUT = ROOT / "dist" / "TraceTogether-Client.zip"

BUNDLE_FILES = (
    ("agent.py", True, False),
    ("ccsw_reader.py", False, False),
    ("service_installer.py", False, False),
    ("setup_gui.py", True, False),
    ("双击安装-Mac.command", True, False),
    ("双击安装-Windows.bat", False, True),  # enforce CRLF for Windows cmd.exe
    ("INSTALL_FOR_AI.md", False, False),
    ("README-安装说明.txt", False, True),
)


def _make_zip_info(arcname: str, executable: bool = False) -> zipfile.ZipInfo:
    now_tuple = time.localtime()[:6]
    zi = zipfile.ZipInfo(filename=arcname, date_time=now_tuple)
    zi.compress_type = zipfile.ZIP_DEFLATED
    mode = (
        stat.S_IFREG | 0o755
        if executable
        else stat.S_IFREG | 0o644
    )
    zi.external_attr = mode << 16
    zi.create_system = 3  # Unix permissions compatible with macOS Finder & Windows Explorer
    return zi


def build_client_zip(
    out_path: Path = DEFAULT_OUT,
    server: str = "",
    token: str = "",
    account: str = "family-ultra",
    detail_days: int = 7,
    since: str = "2026-11-29T12:00:00+08:00",
) -> Path:
    out_path = out_path.resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    defaults_payload = {
        "server": server.strip().rstrip("/"),
        "token": token.strip(),
        "account": account.strip() or "family-ultra",
        "detail_days": int(detail_days),
        "since": since.strip(),
        "source": "auto",
        "apps": "agy",
    }

    prefix = "TraceTogether-Client"
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for fname, is_exec, use_crlf in BUNDLE_FILES:
            src = COLLECTOR_DIR / fname
            if not src.is_file():
                raise FileNotFoundError(f"Missing required collector file: {src}")
            text = src.read_text(encoding="utf-8")
            normalized = text.replace("\r\n", "\n")
            if use_crlf:
                normalized = normalized.replace("\n", "\r\n")
            zi = _make_zip_info(f"{prefix}/{fname}", executable=is_exec)
            zf.writestr(zi, normalized.encode("utf-8"))

        zi_def = _make_zip_info(f"{prefix}/defaults.json", executable=False)
        zf.writestr(
            zi_def,
            (json.dumps(defaults_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )

    return out_path


def main() -> int:
    p = argparse.ArgumentParser(description="Build standalone TraceTogether-Client.zip")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output zip path")
    p.add_argument("--server", type=str, default="", help="Pre-fill server URL inside ZIP defaults.json")
    p.add_argument("--token", type=str, default="", help="Pre-fill ingest token inside ZIP defaults.json")
    p.add_argument("--account", type=str, default="family-ultra", help="Default family pool label")
    p.add_argument("--detail-days", type=int, default=7, help="Default hot detail retention days")
    p.add_argument(
        "--since",
        type=str,
        default="2026-11-29T12:00:00+08:00",
        help="Earliest timestamp to upload (ISO-8601 or unix epoch seconds)",
    )
    args = p.parse_args()

    built = build_client_zip(
        out_path=args.out,
        server=args.server,
        token=args.token,
        account=args.account,
        detail_days=args.detail_days,
        since=args.since,
    )
    print(f"[build_client_zip] Built {built} ({built.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
