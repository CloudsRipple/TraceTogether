#!/usr/bin/env python3
"""TraceTogether Collector Agent — syncs local CC Switch DB & Antigravity usage to server.

Zero third-party dependencies (Python 3.9+ stdlib only).
Works on macOS, Linux, and Windows.
Strictly read-only local files; never calls Google servers/services or reads credential files.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import json
import os
import platform
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence

from ccsw_reader import (
    DailyRollupRecord,
    UsageLogRecord,
    collect_agy_native_incremental,
    compute_local_midnight_cutoff,
    default_cc_switch_db_path,
    get_real_home_dir,
    get_sqlite_file_sig,
    parse_since_timestamp,
    read_cc_switch_db,
)

AGENT_VERSION = "0.3.0"
DEFAULT_CONFIG_PATH = get_real_home_dir() / ".tracetogether" / "config.json"
DEFAULT_STATE_PATH = get_real_home_dir() / ".tracetogether" / "state.json"
SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._:@-]+")


def load_json_file(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_bundled_defaults(src_dir: Optional[Path] = None) -> Dict[str, Any]:
    base = src_dir or Path(__file__).resolve().parent
    return load_json_file(base / "defaults.json")


def save_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


@contextlib.contextmanager
def single_instance_lock(state_path: Path) -> Iterator[bool]:
    """Prevent overlapping cron/launchd collector instances from racing state.json."""
    lock_path = state_path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = None
    try:
        import fcntl  # Unix only

        fh = lock_path.open("w", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            fh = None
            yield False
            return
        fh.write(str(os.getpid()))
        fh.flush()
        yield True
    except ImportError:
        # Windows fallback: proceed without fcntl
        yield True
    finally:
        if fh is not None:
            try:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            fh.close()


def sanitize_machine_id(raw: str) -> str:
    cleaned = SAFE_ID_RE.sub("-", raw.strip().lower()).strip("-")
    return cleaned[:120] or f"machine-{uuid.uuid4().hex[:8]}"


def resolve_stable_machine_id(explicit: str, state: Dict[str, Any]) -> str:
    """Guarantee a stable machine_id across macOS DHCP/Wi-Fi hostname changes.

    Changing machine_id would cause the server to treat the same host as a new device
    and duplicate historical logs. Once generated, the ID is pinned in state.json.
    """
    if explicit.strip():
        return sanitize_machine_id(explicit)
    saved = str(state.get("machine_id", "")).strip()
    if saved:
        return sanitize_machine_id(saved)
    host = socket.gethostname().split(".")[0].strip() or "host"
    user = os.environ.get("USER") or os.environ.get("USERNAME") or "user"
    suffix = uuid.uuid4().hex[:6]
    return sanitize_machine_id(f"{host}-{user}-{suffix}")


def deterministic_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _build_ssl_context() -> ssl.SSLContext:
    """Build a verified TLS context that works out-of-the-box on python.org macOS builds."""
    if sys.platform == "darwin" and not os.environ.get("SSL_CERT_FILE"):
        mac_ca = Path("/etc/ssl/cert.pem")
        if mac_ca.is_file():
            return ssl.create_default_context(cafile=str(mac_ca))
    return ssl.create_default_context()


def post_sync_batch(
    server_url: str,
    token: str,
    payload: Dict[str, Any],
    timeout: int = 30,
    max_retries: int = 3,
) -> Dict[str, Any]:
    url = server_url.rstrip("/") + "/api/ingest/sync"
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    compressed = gzip.compress(raw, compresslevel=6)
    ssl_ctx = _build_ssl_context() if url.lower().startswith("https://") else None

    last_err: Optional[Exception] = None
    for attempt in range(max_retries):
        req = urllib.request.Request(
            url,
            data=compressed,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
                "X-Ingest-Token": token,
                "User-Agent": f"TraceTogether-Collector/{AGENT_VERSION}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            # Don't retry 4xx client/auth errors
            if 400 <= e.code < 500:
                raise
            last_err = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e

        if attempt + 1 < max_retries:
            time.sleep(1.5 * (2**attempt))

    assert last_err is not None
    raise last_err


def run_sync_once(
    server_url: str,
    token: str,
    member_name: str,
    machine_id: str,
    account_label: str,
    source_mode: str,
    apps: Optional[Sequence[str]],
    db_path: Path,
    state_path: Path,
    member_email: str = "",
    detail_days: int = 7,
    min_created_at: int = 0,
    batch_size: int = 1000,
    dry_run: bool = False,
) -> Dict[str, Any]:
    state = load_json_file(state_path)
    effective_machine = resolve_stable_machine_id(machine_id, state)
    since_ts = int(state.get("db_last_created_at", 0))
    since_rowid = int(state.get("db_last_rowid", 0))
    rollups_synced_hash = str(state.get("rollups_hash", ""))
    prev_rollup_cutoff = int(state.get("rollup_cutoff_ts", -1))
    prev_db_sig = str(state.get("db_file_sig", ""))
    native_cursors: Dict[str, Any] = dict(state.get("native_cursors", {}))
    cutoff_ts = compute_local_midnight_cutoff(detail_days)
    min_ts = max(0, int(min_created_at or 0))

    # Cold history (min_ts <= ts < cutoff_ts) is immutable within the same local calendar day.
    # If cutoff_ts <= min_ts, there is no cold history at all -> 0 cold DB scans!
    need_cold_rollups = (cutoff_ts > min_ts) and (
        (not rollups_synced_hash) or (prev_rollup_cutoff != cutoff_ts)
    )

    logs_by_id: Dict[str, UsageLogRecord] = {}
    rollups: List[DailyRollupRecord] = []
    new_db_ts = since_ts
    new_db_rowid = since_rowid
    cur_db_sig = prev_db_sig
    used_sources: List[str] = []

    use_db = source_mode in ("auto", "db", "both")
    use_native = source_mode in ("native", "both", "auto")
    db_loaded = False

    if use_db and db_path.is_file():
        cur_db_sig = get_sqlite_file_sig(db_path)
        if cur_db_sig == prev_db_sig and not need_cold_rollups and since_rowid > 0:
            # Zero-open fast path: cc-switch.db + wal haven't changed by a single byte!
            db_loaded = True
            used_sources.append("cc-switch.db(cached)")
        else:
            db_logs, db_rollups, new_db_ts, new_db_rowid = read_cc_switch_db(
                db_path=db_path,
                app_types=apps,
                since_created_at=since_ts,
                since_rowid=since_rowid,
                include_rollups=need_cold_rollups,
                detail_days=detail_days,
                min_created_at=min_ts,
            )
            for rec in db_logs:
                if min_ts > 0 and rec.created_at < min_ts:
                    continue
                logs_by_id[rec.request_id] = rec
            rollups = db_rollups
            used_sources.append("cc-switch.db")
            db_loaded = True

    if use_native and (not apps or "agy" in apps):
        # Skip transcripts untouched since max(min_ts, cutoff_ts if db_loaded) at stat()!
        native_min_mtime = max(cutoff_ts if db_loaded and cutoff_ts > 0 else 0, min_ts)
        native_logs, new_native_cursors = collect_agy_native_incremental(
            native_cursors, min_mtime_ts=native_min_mtime
        )
        cold_native_buckets: Dict[Any, DailyRollupRecord] = {}
        for rec in native_logs:
            if min_ts > 0 and rec.created_at < min_ts:
                continue
            if cutoff_ts > 0 and rec.created_at < cutoff_ts:
                # Only fold cold native history when cc-switch.db is absent (otherwise DB already rolled it up)
                if not db_loaded:
                    d_str = time.strftime("%Y-%m-%d", time.localtime(rec.created_at))
                    key = (d_str, rec.app_type, rec.provider_id, rec.model, rec.request_model or "", "")
                    cur = cold_native_buckets.get(key)
                    if cur is None:
                        cold_native_buckets[key] = DailyRollupRecord(
                            date=d_str,
                            app_type=rec.app_type,
                            provider_id=rec.provider_id,
                            model=rec.model,
                            request_model=rec.request_model or "",
                            pricing_model="",
                            request_count=1,
                            success_count=1,
                            input_tokens=rec.input_tokens,
                            output_tokens=rec.output_tokens,
                            cache_read_tokens=rec.cache_read_tokens,
                            cache_creation_tokens=rec.cache_creation_tokens,
                            total_cost_usd=rec.total_cost_usd,
                            avg_latency_ms=rec.latency_ms,
                        )
                    else:
                        cur.request_count += 1
                        cur.success_count += 1
                        cur.input_tokens += rec.input_tokens
                        cur.output_tokens += rec.output_tokens
                        cur.cache_read_tokens += rec.cache_read_tokens
                        cur.cache_creation_tokens += rec.cache_creation_tokens
                        cur.total_cost_usd = round(cur.total_cost_usd + rec.total_cost_usd, 8)
                continue
            if rec.request_id not in logs_by_id:
                logs_by_id[rec.request_id] = rec
        if cold_native_buckets:
            rollups.extend(cold_native_buckets.values())
        used_sources.append("agy_native")
    else:
        new_native_cursors = native_cursors

    effective_account = account_label.strip() or "default"

    all_logs = sorted(logs_by_id.values(), key=lambda r: (r.created_at, r.request_id))
    if need_cold_rollups:
        rollups_payload = [r.to_dict() for r in rollups]
        new_rollups_hash = deterministic_hash(rollups_payload)
        send_rollups = rollups_payload if new_rollups_hash != rollups_synced_hash else []
    else:
        new_rollups_hash = rollups_synced_hash
        send_rollups = []

    if dry_run:
        return {
            "dry_run": True,
            "machine_id": effective_machine,
            "member_name": member_name,
            "member_email": member_email.strip(),
            "sources": used_sources,
            "logs_ready": len(all_logs),
            "rollups_ready": len(send_rollups),
            "account_label": effective_account,
        }

    # Zero-I/O & zero-network fast exit when completely idle and heartbeat is still fresh (<5 min)
    now_ts = int(time.time())
    last_sync_at = int(state.get("last_sync_at", 0))
    if (
        not all_logs
        and not send_rollups
        and cur_db_sig == prev_db_sig
        and new_native_cursors == native_cursors
        and last_sync_at > 0
        and (now_ts - last_sync_at) < 300
    ):
        return {
            "machine_id": effective_machine,
            "sources": used_sources,
            "logs_sent": 0,
            "logs_upserted": 0,
            "rollups_sent": 0,
            "rollups_upserted": 0,
            "skipped_idle": True,
            "account_label": effective_account,
        }

    # Pin machine_id in state immediately before uploading
    state["machine_id"] = effective_machine

    total_accepted_logs = 0
    total_accepted_rollups = 0
    effective_batch = max(1, min(batch_size, 5000))
    chunks: List[List[UsageLogRecord]] = [
        all_logs[i : i + effective_batch] for i in range(0, len(all_logs), effective_batch)
    ] or [[]]

    for idx, chunk in enumerate(chunks):
        payload = {
            "member_name": member_name,
            "member_email": member_email.strip(),
            "machine_id": effective_machine,
            "hostname": socket.gethostname(),
            "os_platform": f"{platform.system()} {platform.release()}",
            "account_label": effective_account,
            "source_mode": "+".join(used_sources) or source_mode,
            "agent_version": AGENT_VERSION,
            "request_logs": [r.to_dict() for r in chunk],
            "daily_rollups": send_rollups if idx == 0 else [],
        }
        res = post_sync_batch(server_url, token, payload)
        total_accepted_logs += int(res.get("logs_upserted", 0))
        total_accepted_rollups += int(res.get("rollups_upserted", 0))

        # Incremental checkpointing: if a large initial upload drops mid-way,
        # completed chunks don't get re-uploaded from scratch on next run.
        if idx == 0 and send_rollups:
            state["rollups_hash"] = new_rollups_hash
        if chunk:
            chunk_max_ts = max(r.created_at for r in chunk)
            if chunk_max_ts > int(state.get("db_last_created_at", 0)):
                state["db_last_created_at"] = chunk_max_ts
        if len(chunks) > 1 and (idx + 1) % 5 == 0:
            state["last_sync_at"] = int(time.time())
            save_json_atomic(state_path, state)

    state["db_last_created_at"] = max(new_db_ts, int(state.get("db_last_created_at", 0)))
    state["db_last_rowid"] = new_db_rowid
    state["db_file_sig"] = cur_db_sig
    state["rollups_hash"] = new_rollups_hash
    state["rollup_cutoff_ts"] = cutoff_ts
    state["native_cursors"] = new_native_cursors
    state["last_sync_at"] = int(time.time())
    save_json_atomic(state_path, state)

    return {
        "machine_id": effective_machine,
        "sources": used_sources,
        "logs_sent": len(all_logs),
        "logs_upserted": total_accepted_logs,
        "rollups_sent": len(send_rollups),
        "rollups_upserted": total_accepted_rollups,
        "account_label": effective_account,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="TraceTogether Collector — sync local CC Switch DB & Antigravity usage to server"
    )
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="JSON config file path")
    p.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH, help="Local sync cursor state file")
    p.add_argument("--server", type=str, default="", help="Server base URL (e.g. https://xxx.workers.dev)")
    p.add_argument("--token", type=str, default="", help="Ingest auth token")
    p.add_argument("--member", type=str, default="", help="Authorized member display name / nickname")
    p.add_argument("--email", type=str, default="", help="Family-group Google email for display")
    p.add_argument("--machine", type=str, default="", help="Unique stable machine ID (auto-persisted if omitted)")
    p.add_argument("--account", type=str, default="", help="Family group / shared quota pool label (default: family-ultra)")
    p.add_argument(
        "--source",
        choices=("auto", "db", "native", "both"),
        default="",
        help="auto (db + native gap-fill), db (cc-switch.db only), native (local transcripts only), both",
    )
    p.add_argument(
        "--apps",
        type=str,
        default="",
        help="Comma-separated app_types to sync (default: agy; use 'all' for all apps in cc-switch.db)",
    )
    p.add_argument("--db-path", type=Path, default=None, help="Override path to cc-switch.db")
    p.add_argument(
        "--detail-days",
        type=int,
        default=None,
        help="Keep per-request detail logs for the last N days; older history auto-merges into daily rollups (default: 7; 0 = send all raw rows)",
    )
    p.add_argument(
        "--since",
        type=str,
        default="",
        help="Earliest timestamp to upload (ISO-8601 or unix epoch seconds, e.g. 2026-11-29T12:00:00+08:00). Older records are never uploaded.",
    )
    p.add_argument("--batch-size", type=int, default=1000, help="Max logs per HTTP request (1-5000)")
    p.add_argument("--interval", type=int, default=120, help="Polling interval in seconds (daemon/service mode)")
    p.add_argument("--once", action="store_true", help="Run once and exit")
    p.add_argument("--gui", action="store_true", help="Launch local browser Setup Wizard GUI")
    p.add_argument(
        "--install",
        action="store_true",
        help="Install silent OS background sync service (outside Antigravity) and run initial sync",
    )
    p.add_argument("--uninstall", action="store_true", help="Remove OS background sync service")
    p.add_argument("--reset-cursor", action="store_true", help="Reset sync cursors (preserves machine_id)")
    p.add_argument("--dry-run", action="store_true", help="Read local data without uploading")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    if args.gui:
        from setup_gui import run_setup_gui

        return run_setup_gui()

    if args.uninstall:
        from service_installer import uninstall_background_service

        ok, msg = uninstall_background_service()
        print(f"[collector] {msg}")
        return 0 if ok else 1

    src_dir = Path(__file__).resolve().parent
    defaults = load_bundled_defaults(src_dir)
    cfg = load_json_file(args.config)

    server = (
        args.server
        or os.environ.get("TRACETOGETHER_URL")
        or cfg.get("server")
        or defaults.get("server", "")
    )
    token = (
        args.token
        or os.environ.get("TRACETOGETHER_TOKEN")
        or cfg.get("token")
        or defaults.get("token", "")
    )
    member = (
        args.member
        or os.environ.get("TRACETOGETHER_MEMBER")
        or cfg.get("member")
        or defaults.get("member", "")
    )
    email = (
        args.email
        or os.environ.get("TRACETOGETHER_EMAIL")
        or cfg.get("email")
        or defaults.get("email", "")
    )
    machine = args.machine or os.environ.get("TRACETOGETHER_MACHINE") or cfg.get("machine", "")
    account = (
        args.account
        or os.environ.get("TRACETOGETHER_ACCOUNT")
        or cfg.get("account")
        or defaults.get("account")
        or "family-ultra"
    )
    source = (
        args.source
        or os.environ.get("TRACETOGETHER_SOURCE")
        or cfg.get("source")
        or defaults.get("source")
        or "auto"
    )
    detail_days = (
        args.detail_days
        if args.detail_days is not None
        else int(
            os.environ.get("TRACETOGETHER_DETAIL_DAYS")
            or cfg.get("detail_days")
            or defaults.get("detail_days")
            or 7
        )
    )
    since_raw = (
        args.since
        or os.environ.get("TRACETOGETHER_SINCE")
        or cfg.get("since")
        or defaults.get("since", "")
    )
    min_created_at = parse_since_timestamp(since_raw)
    apps_raw = (
        args.apps
        or os.environ.get("TRACETOGETHER_APPS")
        or cfg.get("apps")
        or defaults.get("apps")
        or "agy"
    )
    db_path = (
        args.db_path
        or (Path(cfg["db_path"]).expanduser() if cfg.get("db_path") else default_cc_switch_db_path())
    )
    state_path = args.state

    if args.reset_cursor and state_path.is_file():
        old_state = load_json_file(state_path)
        preserved = {"machine_id": old_state["machine_id"]} if old_state.get("machine_id") else {}
        save_json_atomic(state_path, preserved)
        print(f"[collector] Reset sync cursors (preserved machine_id): {state_path}")

    apps: Optional[List[str]]
    if str(apps_raw).strip().lower() == "all":
        apps = None
    else:
        apps = [a.strip() for a in str(apps_raw).split(",") if a.strip()] or ["agy"]

    if args.install:
        from service_installer import install_background_service, state_file_path

        if not server or not token:
            print(
                "Error: --server and --token are required (either via flags or pre-filled in defaults.json).",
                file=sys.stderr,
            )
            return 2
        if not member:
            print("Error: --member <你的称呼> is required for --install.", file=sys.stderr)
            return 2
        if not email or "@" not in email:
            print("Error: --email <加入家庭组的Google邮箱> is required for --install.", file=sys.stderr)
            return 2

        try:
            sync_summary = run_sync_once(
                server_url=server,
                token=token,
                member_name=member,
                member_email=email,
                machine_id=machine,
                account_label=account,
                source_mode=source,
                apps=apps,
                db_path=db_path,
                state_path=state_file_path(),
                detail_days=detail_days,
                min_created_at=min_created_at,
                batch_size=args.batch_size,
            )
            ok, svc_msg, saved_cfg = install_background_service(
                src_dir=src_dir,
                server=server,
                token=token,
                member=member,
                email=email,
                account=account,
                detail_days=detail_days,
                since=str(since_raw or ""),
                interval_sec=args.interval,
            )
            if not ok:
                print(f"[collector] Background service registration failed: {svc_msg}", file=sys.stderr)
                return 1
            print(
                json.dumps(
                    {
                        "installed": True,
                        "service": svc_msg,
                        "config_path": str(saved_cfg),
                        "initial_sync": sync_summary,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        except Exception as exc:
            print(f"[collector] Install failed: {exc}", file=sys.stderr)
            return 1

    if not args.dry_run and not server:
        print("Error: --server (or TRACETOGETHER_URL / config.json / defaults.json) is required.", file=sys.stderr)
        return 2
    if not member:
        member = os.environ.get("USER") or os.environ.get("USERNAME") or socket.gethostname()

    print(
        f"[collector] member={member} email={email or '-'} source={source} "
        f"apps={apps or 'ALL'} db={db_path}"
    )

    while True:
        with single_instance_lock(state_path) as acquired:
            if not acquired:
                print("[collector] Another sync instance is already running, skipping cycle.")
                if args.once or args.dry_run:
                    return 0
                time.sleep(max(10, args.interval))
                continue
            try:
                summary = run_sync_once(
                    server_url=server,
                    token=token,
                    member_name=member,
                    member_email=email,
                    machine_id=machine,
                    account_label=account,
                    source_mode=source,
                    apps=apps,
                    db_path=db_path,
                    state_path=state_path,
                    detail_days=detail_days,
                    min_created_at=min_created_at,
                    batch_size=args.batch_size,
                    dry_run=args.dry_run,
                )
                print(f"[collector] OK: {json.dumps(summary, ensure_ascii=False)}")
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="ignore")[:300]
                print(f"[collector] HTTP {e.code}: {body}", file=sys.stderr)
                if args.once:
                    return 1
            except Exception as e:
                print(f"[collector] ERROR: {e}", file=sys.stderr)
                if args.once:
                    return 1

        if args.once or args.dry_run:
            return 0
        time.sleep(max(10, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
