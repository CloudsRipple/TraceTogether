#!/usr/bin/env python3
"""TraceTogether collector core — ported from CC Switch (farion1231/cc-switch).

Zero third-party dependencies (Python 3.9+ stdlib only).
Supports two complementary, strictly read-only sources:
1. CC Switch SQLite database (`~/.cc-switch/cc-switch.db`):
   - `proxy_request_logs` (detail rows, incremental by created_at/request_id)
   - `usage_daily_rollups` (historical daily aggregates after 30-day pruning)
   - Matches CC Switch's `sql_helpers.rs` fresh_input normalization semantics.
2. Direct Antigravity native logs (ported from `session_usage_agy.rs`,
   `session_usage_agy/native_models.rs`, and `session_manager/providers/agy.rs`):
   - Scans `~/.gemini/antigravity{,-cli,-ide,-acp}/brain/<id>/.system_generated/logs/transcript_full.jsonl`
   - Decodes companion `conversations/<id>.db` protobuf (`steps.metadata` & `gen_metadata.data`)
     for exact Orchestrator/subagent model resolution and first-token/latency timing.
   - Emits the exact same canonical `request_id = "agy:<session_id>:<step_index>"` as CC Switch,
     making DB + native collection 100% idempotent and deduplicated.

Never reads or transmits any OAuth credentials, API keys, or conversation message contents.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote

# Matches CC Switch `src-tauri/src/services/sql_helpers.rs`
CACHE_INCLUSIVE_APP_TYPES = ("codex", "gemini", "grokbuild")
INPUT_TOKEN_SEMANTICS_LEGACY = 0
INPUT_TOKEN_SEMANTICS_TOTAL = 1
INPUT_TOKEN_SEMANTICS_FRESH = 2

ORCHESTRATOR_MODEL_MAP = {
    "gemini-pro-orchestrator": "gemini-4-carbon",
    "gemini-pro-orchestrator-argon": "gemini-4-argon",
    "gemini-pro-orchestrator-g1-pro": "gemini-4-argon",
    "gemini-pro-orchestrator-neon": "gemini-4-neon",
    "gemini-flash-worker-agy": "gemini-4-hydrogen",
}

ORCHESTRATOR_MODE_MAP = {
    "orchestrator-carbon": "carbon",
    "gemini-pro-orchestrator": "carbon",
    "orchestrator-argon": "argon",
    "gemini-pro-orchestrator-argon": "argon",
    "gemini-pro-orchestrator-g1-pro": "argon",
    "orchestrator-neon": "neon",
    "gemini-pro-orchestrator-neon": "neon",
}

VALID_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


@dataclass
class UsageLogRecord:
    request_id: str
    app_type: str
    provider_id: str
    model: str
    request_model: Optional[str]
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    total_cost_usd: float
    latency_ms: int
    first_token_ms: Optional[int]
    status_code: int
    session_id: Optional[str]
    created_at: int
    data_source: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DailyRollupRecord:
    date: str
    app_type: str
    provider_id: str
    model: str
    request_model: str
    pricing_model: str
    request_count: int
    success_count: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    total_cost_usd: float
    avg_latency_ms: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def get_real_home_dir() -> Path:
    """Resolve the real OS user profile directory across Windows, macOS, and Linux.

    Matches CC Switch `src-tauri/src/config.rs::get_home_dir`: on Windows, Git Bash /
    MSYS may inject a custom `HOME` that differs from `C:\\Users\\<User>`, so prefer
    `USERPROFILE` on Windows before `Path.home()`.
    """
    override = os.environ.get("CC_SWITCH_TEST_HOME", "").strip()
    if override:
        return Path(override)
    if os.name == "nt":
        up = os.environ.get("USERPROFILE", "").strip()
        if up:
            return Path(up)
    return Path.home()


def default_cc_switch_dir(home: Optional[Path] = None) -> Path:
    base = home or get_real_home_dir()
    return base / ".cc-switch"


def default_cc_switch_db_path(home: Optional[Path] = None) -> Path:
    return default_cc_switch_dir(home) / "cc-switch.db"


def get_sqlite_file_sig(db_path: Path) -> str:
    """Return a cheap stat-only signature of db + wal without opening SQLite."""
    parts: List[str] = []
    for p in (db_path, Path(str(db_path) + "-wal")):
        try:
            st = p.stat()
            parts.append(f"{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append("0:0")
    return "|".join(parts)


def _open_sqlite_readonly(path: Path, busy_timeout_ms: int = 3000) -> sqlite3.Connection:
    # Path.as_uri() produces valid RFC 8089 `file:///C:/Users/...` on Windows
    # and `file:///Users/...` on macOS/Linux so read-only WAL opens work everywhere.
    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=busy_timeout_ms / 1000.0)
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)};")
    conn.row_factory = sqlite3.Row
    return conn


def _fresh_input_sql(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    app_list = ", ".join(f"'{a}'" for a in CACHE_INCLUSIVE_APP_TYPES)
    return (
        f"CASE "
        f"WHEN {prefix}input_token_semantics = {INPUT_TOKEN_SEMANTICS_FRESH} THEN {prefix}input_tokens "
        f"WHEN {prefix}app_type IN ({app_list}) "
        f"  AND {prefix}input_token_semantics = {INPUT_TOKEN_SEMANTICS_TOTAL} "
        f"  AND {prefix}input_tokens >= ({prefix}cache_read_tokens + {prefix}cache_creation_tokens) "
        f"  THEN ({prefix}input_tokens - {prefix}cache_read_tokens - {prefix}cache_creation_tokens) "
        f"WHEN {prefix}app_type IN ({app_list}) "
        f"  AND {prefix}input_token_semantics = {INPUT_TOKEN_SEMANTICS_LEGACY} "
        f"  AND {prefix}input_tokens >= {prefix}cache_read_tokens "
        f"  THEN ({prefix}input_tokens - {prefix}cache_read_tokens) "
        f"ELSE {prefix}input_tokens END"
    )


def _safe_float(val: Any) -> float:
    try:
        return float(val) if val is not None else 0.0
    except (ValueError, TypeError):
        return 0.0


def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {r["name"] for r in rows}


def parse_since_timestamp(value: Any) -> int:
    """Parse an ISO-8601 datetime string or unix timestamp into epoch seconds (0 = disabled)."""
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        num = int(value)
        return max(0, num // 1000 if num > 10_000_000_000 else num)
    text = str(value).strip()
    if not text or text == "0":
        return 0
    if text.isdigit():
        num = int(text)
        return max(0, num // 1000 if num > 10_000_000_000 else num)
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return max(0, int(dt.timestamp()))
    except ValueError:
        return 0


def compute_local_midnight_cutoff(detail_days: int) -> int:
    """Return unix timestamp of local midnight after (today - detail_days).

    Matches CC Switch `usage_rollup.rs::compute_local_midnight_cutoff` so every
    rolled-up day is a complete local day with zero overlap against detail rows.
    If `detail_days <= 0`, returns 0 (keep all detail rows).
    """
    if detail_days <= 0:
        return 0
    now_local = datetime.now().astimezone()
    cutoff_day = (now_local - timedelta(days=detail_days - 1)).date()
    midnight = datetime(
        cutoff_day.year,
        cutoff_day.month,
        cutoff_day.day,
        0,
        0,
        0,
        tzinfo=now_local.tzinfo,
    )
    return int(midnight.timestamp())


def read_cc_switch_db(
    db_path: Path,
    app_types: Optional[Sequence[str]] = ("agy",),
    since_created_at: int = 0,
    since_rowid: int = 0,
    lookback_seconds: int = 300,
    include_rollups: bool = True,
    detail_days: int = 7,
    min_created_at: int = 0,
    limit: Optional[int] = None,
) -> Tuple[List[UsageLogRecord], List[DailyRollupRecord], int, int]:
    """Read usage logs and daily rollups from ~/.cc-switch/cc-switch.db (read-only).

    Hot/Cold Tiered Strategy:
    - Hot rows (`created_at >= max(local_midnight(today - detail_days), min_created_at)`):
      returned as incremental per-request `UsageLogRecord`s using both `since_rowid` and
      `since_created_at - lookback_seconds`.
    - Cold rows (`min_created_at <= created_at < cutoff`): aggregated directly in SQLite by
      local date & model and merged with `usage_daily_rollups`, cutting 70k+ old detail rows
      down to ~150 compact daily rollup rows with zero double-counting.
    - Anything strictly older than `min_created_at` is completely ignored.
    """
    if not db_path.is_file():
        return [], [], since_created_at, since_rowid

    cutoff_ts = compute_local_midnight_cutoff(detail_days)
    hot_floor = max(cutoff_ts, int(min_created_at or 0))
    min_ts = max(0, int(min_created_at or 0))
    conn = _open_sqlite_readonly(db_path)
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        logs: List[UsageLogRecord] = []
        rollup_map: Dict[Tuple[str, str, str, str, str, str], DailyRollupRecord] = {}
        max_ts = since_created_at
        max_rowid = since_rowid

        def _merge_rollup(rec: DailyRollupRecord) -> None:
            key = (
                rec.date,
                rec.app_type,
                rec.provider_id,
                rec.model,
                rec.request_model,
                rec.pricing_model,
            )
            cur = rollup_map.get(key)
            if cur is None:
                rollup_map[key] = rec
            else:
                total_req = cur.request_count + rec.request_count
                weighted_lat = (
                    (cur.avg_latency_ms * cur.request_count + rec.avg_latency_ms * rec.request_count)
                    // total_req
                    if total_req > 0
                    else 0
                )
                cur.request_count = total_req
                cur.success_count += rec.success_count
                cur.input_tokens += rec.input_tokens
                cur.output_tokens += rec.output_tokens
                cur.cache_read_tokens += rec.cache_read_tokens
                cur.cache_creation_tokens += rec.cache_creation_tokens
                cur.total_cost_usd = round(cur.total_cost_usd + rec.total_cost_usd, 8)
                cur.avg_latency_ms = weighted_lat

        if "proxy_request_logs" in tables:
            cols = _table_columns(conn, "proxy_request_logs")
            has_semantics = "input_token_semantics" in cols
            fresh_expr = _fresh_input_sql("l") if has_semantics else "l.input_tokens"
            data_source_expr = (
                "COALESCE(l.data_source, 'proxy')" if "data_source" in cols else "'proxy'"
            )
            request_model_expr = "l.request_model" if "request_model" in cols else "NULL"
            pricing_model_expr = "COALESCE(l.pricing_model, '')" if "pricing_model" in cols else "''"

            cur_meta_row = conn.execute(
                "SELECT COALESCE(MAX(rowid), 0), COALESCE(MAX(created_at), 0) FROM proxy_request_logs"
            ).fetchone()
            cur_max_rowid = int(cur_meta_row[0] or 0) if cur_meta_row else 0
            cur_max_ts = int(cur_meta_row[1] or 0) if cur_meta_row else 0
            effective_since_rowid = since_rowid if cur_max_rowid >= since_rowid else 0

            select_cols = f"""
                SELECT
                    l.rowid AS _rowid,
                    l.request_id,
                    l.app_type,
                    l.provider_id,
                    l.model,
                    {request_model_expr} AS request_model,
                    {fresh_expr} AS input_tokens,
                    l.output_tokens,
                    l.cache_read_tokens,
                    l.cache_creation_tokens,
                    l.total_cost_usd,
                    l.latency_ms,
                    l.first_token_ms,
                    l.status_code,
                    l.session_id,
                    l.created_at,
                    {data_source_expr} AS data_source
                FROM proxy_request_logs l
            """
            limit_clause = f" LIMIT {int(limit)}" if limit else ""
            seen_req_ids = set()

            def _consume_query(q_sql: str, q_params: Sequence[Any]) -> None:
                nonlocal max_ts, max_rowid
                for row in conn.execute(q_sql, q_params):
                    req_id = str(row["request_id"])
                    ts = int(row["created_at"] or 0)
                    rid = int(row["_rowid"] or 0)
                    if ts > max_ts:
                        max_ts = ts
                    if rid > max_rowid:
                        max_rowid = rid
                    if req_id in seen_req_ids:
                        continue
                    seen_req_ids.add(req_id)
                    logs.append(
                        UsageLogRecord(
                            request_id=req_id,
                            app_type=str(row["app_type"]),
                            provider_id=str(row["provider_id"] or ""),
                            model=str(row["model"] or "unknown"),
                            request_model=row["request_model"],
                            input_tokens=max(0, int(row["input_tokens"] or 0)),
                            output_tokens=max(0, int(row["output_tokens"] or 0)),
                            cache_read_tokens=max(0, int(row["cache_read_tokens"] or 0)),
                            cache_creation_tokens=max(0, int(row["cache_creation_tokens"] or 0)),
                            total_cost_usd=_safe_float(row["total_cost_usd"]),
                            latency_ms=max(0, int(row["latency_ms"] or 0)),
                            first_token_ms=(
                                int(row["first_token_ms"])
                                if row["first_token_ms"] is not None
                                else None
                            ),
                            status_code=int(row["status_code"] or 200),
                            session_id=row["session_id"],
                            created_at=ts,
                            data_source=str(row["data_source"] or "proxy"),
                        )
                    )

            # 1) Hot detail rows (>= hot_floor) without index-defeating OR:
            if effective_since_rowid > 0 and since_created_at > 0 and not limit:
                # 1a) O(delta) INTEGER PRIMARY KEY seek for newly inserted rows (unary + prevents secondary index hijack)
                if cur_max_rowid > effective_since_rowid:
                    pk_where = ["l.rowid > ?"]
                    pk_params: List[Any] = [effective_since_rowid]
                    if hot_floor > 0:
                        pk_where.append("+l.created_at >= ?")
                        pk_params.append(hot_floor)
                    if app_types:
                        placeholders = ", ".join("?" for _ in app_types)
                        pk_where.append(f"+l.app_type IN ({placeholders})")
                        pk_params.extend(app_types)
                    _consume_query(
                        f"{select_cols} WHERE {' AND '.join(pk_where)} ORDER BY l.rowid ASC",
                        pk_params,
                    )

                # 1b) Narrow idx_request_logs_app_created_at seek ONLY for the tiny lookback tail (e.g. last 180s)
                lb_floor = max(hot_floor, since_created_at - lookback_seconds)
                if cur_max_ts >= lb_floor and lookback_seconds > 0:
                    lb_where = ["l.created_at >= ?"]
                    lb_params: List[Any] = [lb_floor]
                    if app_types:
                        placeholders = ", ".join("?" for _ in app_types)
                        lb_where.insert(0, f"l.app_type IN ({placeholders})")
                        lb_params = list(app_types) + lb_params
                    _consume_query(
                        f"{select_cols} WHERE {' AND '.join(lb_where)} ORDER BY l.created_at ASC",
                        lb_params,
                    )
            else:
                # Initial sync (since_rowid == 0): single range scan over hot rows via idx_request_logs_app_created_at
                init_where: List[str] = []
                init_params: List[Any] = []
                if app_types:
                    placeholders = ", ".join("?" for _ in app_types)
                    init_where.append(f"l.app_type IN ({placeholders})")
                    init_params.extend(app_types)
                if hot_floor > 0:
                    init_where.append("l.created_at >= ?")
                    init_params.append(hot_floor)
                where_sql = f"WHERE {' AND '.join(init_where)}" if init_where else ""
                _consume_query(
                    f"{select_cols} {where_sql} ORDER BY l.created_at ASC, l.rowid ASC{limit_clause}",
                    init_params,
                )
            logs.sort(key=lambda r: (r.created_at, r.request_id))

            # 2) Cold detail rows (min_ts <= created_at < cutoff_ts) -> folded directly into daily_rollups
            if include_rollups and cutoff_ts > 0 and cutoff_ts > min_ts:
                cold_where = ["l.created_at < ?"]
                cold_params: List[Any] = [cutoff_ts]
                if min_ts > 0:
                    cold_where.append("l.created_at >= ?")
                    cold_params.append(min_ts)
                if app_types:
                    placeholders = ", ".join("?" for _ in app_types)
                    cold_where.append(f"l.app_type IN ({placeholders})")
                    cold_params.extend(app_types)
                cold_sql = f"""
                    SELECT
                        date(l.created_at, 'unixepoch', 'localtime') AS d,
                        l.app_type,
                        COALESCE(l.provider_id, '') AS provider_id,
                        COALESCE(l.model, 'unknown') AS model,
                        COALESCE({request_model_expr}, '') AS request_model,
                        {pricing_model_expr} AS pricing_model,
                        COUNT(*) AS request_count,
                        SUM(CASE WHEN l.status_code >= 200 AND l.status_code < 300 THEN 1 ELSE 0 END) AS success_count,
                        COALESCE(SUM({fresh_expr}), 0) AS input_tokens,
                        COALESCE(SUM(l.output_tokens), 0) AS output_tokens,
                        COALESCE(SUM(l.cache_read_tokens), 0) AS cache_read_tokens,
                        COALESCE(SUM(l.cache_creation_tokens), 0) AS cache_creation_tokens,
                        COALESCE(SUM(CAST(l.total_cost_usd AS REAL)), 0.0) AS total_cost_usd,
                        CAST(COALESCE(AVG(l.latency_ms), 0) AS INTEGER) AS avg_latency_ms
                    FROM proxy_request_logs l
                    WHERE {' AND '.join(cold_where)}
                    GROUP BY d, l.app_type, provider_id, model, request_model, pricing_model
                """
                for row in conn.execute(cold_sql, cold_params):
                    if not row["d"]:
                        continue
                    _merge_rollup(
                        DailyRollupRecord(
                            date=str(row["d"]),
                            app_type=str(row["app_type"]),
                            provider_id=str(row["provider_id"] or ""),
                            model=str(row["model"] or "unknown"),
                            request_model=str(row["request_model"] or ""),
                            pricing_model=str(row["pricing_model"] or ""),
                            request_count=max(0, int(row["request_count"] or 0)),
                            success_count=max(0, int(row["success_count"] or 0)),
                            input_tokens=max(0, int(row["input_tokens"] or 0)),
                            output_tokens=max(0, int(row["output_tokens"] or 0)),
                            cache_read_tokens=max(0, int(row["cache_read_tokens"] or 0)),
                            cache_creation_tokens=max(0, int(row["cache_creation_tokens"] or 0)),
                            total_cost_usd=_safe_float(row["total_cost_usd"]),
                            avg_latency_ms=max(0, int(row["avg_latency_ms"] or 0)),
                        )
                    )

        if include_rollups and "usage_daily_rollups" in tables and (cutoff_ts == 0 or cutoff_ts > min_ts):
            rcols = _table_columns(conn, "usage_daily_rollups")
            has_sem = "input_token_semantics" in rcols
            fresh_expr = _fresh_input_sql("r") if has_sem else "r.input_tokens"
            req_model_expr = "COALESCE(r.request_model, '')" if "request_model" in rcols else "''"
            prc_model_expr = "COALESCE(r.pricing_model, '')" if "pricing_model" in rcols else "''"
            r_where = []
            r_params: List[Any] = []
            if app_types:
                placeholders = ", ".join("?" for _ in app_types)
                r_where.append(f"r.app_type IN ({placeholders})")
                r_params.extend(app_types)
            if min_ts > 0:
                min_date_str = datetime.fromtimestamp(min_ts).astimezone().strftime("%Y-%m-%d")
                r_where.append("r.date >= ?")
                r_params.append(min_date_str)
            where_sql = f"WHERE {' AND '.join(r_where)}" if r_where else ""
            rsql = f"""
                SELECT
                    r.date,
                    r.app_type,
                    r.provider_id,
                    r.model,
                    {req_model_expr} AS request_model,
                    {prc_model_expr} AS pricing_model,
                    r.request_count,
                    r.success_count,
                    {fresh_expr} AS input_tokens,
                    r.output_tokens,
                    r.cache_read_tokens,
                    r.cache_creation_tokens,
                    r.total_cost_usd,
                    r.avg_latency_ms
                FROM usage_daily_rollups r
                {where_sql}
                ORDER BY r.date ASC
            """
            for row in conn.execute(rsql, r_params):
                _merge_rollup(
                    DailyRollupRecord(
                        date=str(row["date"]),
                        app_type=str(row["app_type"]),
                        provider_id=str(row["provider_id"] or ""),
                        model=str(row["model"] or "unknown"),
                        request_model=str(row["request_model"] or ""),
                        pricing_model=str(row["pricing_model"] or ""),
                        request_count=max(0, int(row["request_count"] or 0)),
                        success_count=max(0, int(row["success_count"] or 0)),
                        input_tokens=max(0, int(row["input_tokens"] or 0)),
                        output_tokens=max(0, int(row["output_tokens"] or 0)),
                        cache_read_tokens=max(0, int(row["cache_read_tokens"] or 0)),
                        cache_creation_tokens=max(0, int(row["cache_creation_tokens"] or 0)),
                        total_cost_usd=_safe_float(row["total_cost_usd"]),
                        avg_latency_ms=max(0, int(row["avg_latency_ms"] or 0)),
                    )
                )

        rollups = sorted(rollup_map.values(), key=lambda r: (r.date, r.app_type, r.model))
        return logs, rollups, max_ts, max_rowid
    finally:
        conn.close()


# ==============================================================================
# Direct Antigravity Native Collector (ported from CC Switch Rust implementation)
# ==============================================================================


def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    result = 0
    shift = 0
    length = len(buf)
    while pos < length:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 64:
            raise ValueError("varint overflow")
    raise ValueError("truncated varint")


def _iter_protobuf_fields(buf: bytes) -> Iterable[Tuple[int, int, Any]]:
    """Minimal zero-dependency protobuf wire-format decoder."""
    pos = 0
    length = len(buf)
    while pos < length:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:  # varint
            val, pos = _read_varint(buf, pos)
            yield field_num, wire_type, val
        elif wire_type == 1:  # 64-bit
            if pos + 8 > length:
                break
            yield field_num, wire_type, buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:  # length-delimited
            size, pos = _read_varint(buf, pos)
            if pos + size > length:
                break
            yield field_num, wire_type, buf[pos : pos + size]
            pos += size
        elif wire_type == 5:  # 32-bit
            if pos + 4 > length:
                break
            yield field_num, wire_type, buf[pos : pos + 4]
            pos += 4
        else:
            break


def _decode_signed_varint(val: int) -> int:
    # Protobuf int64/int32 uses two's complement 64-bit encoding on the wire
    if val >= (1 << 63):
        val -= 1 << 64
    return val


def _decode_duration_ms(buf: bytes) -> Optional[int]:
    seconds = 0
    nanos = 0
    try:
        for fnum, wtype, val in _iter_protobuf_fields(buf):
            if wtype == 0 and fnum == 1:
                seconds = _decode_signed_varint(val)
            elif wtype == 0 and fnum == 2:
                nanos = _decode_signed_varint(val)
    except ValueError:
        return None
    ms = seconds * 1000 + nanos // 1_000_000
    return ms if ms >= 0 else None


def _decode_step_generation_index(metadata_bytes: bytes) -> Optional[int]:
    """StepMetadata.tag20 (GenerationReference) -> tag3 (index, default 0)."""
    try:
        for fnum, wtype, val in _iter_protobuf_fields(metadata_bytes):
            if fnum == 20 and wtype == 2:
                gen_idx = 0
                for sfnum, swtype, sval in _iter_protobuf_fields(val):
                    if sfnum == 3 and swtype == 0:
                        gen_idx = int(sval)
                return gen_idx
    except ValueError:
        return None
    return None


def _decode_generation_info(data_bytes: bytes) -> Tuple[Optional[str], Optional[Tuple[int, int]]]:
    """GenerationMetadata.tag1 (ResponseMetadata):
    - tag 19: base model string
    - tag 21: tiered model_id string
    - tag 11: first_token Duration
    - tag 12: streaming Duration
    """
    base_model: Optional[str] = None
    tiered_model: Optional[str] = None
    first_token_ms: Optional[int] = None
    streaming_ms: Optional[int] = None
    try:
        for fnum, wtype, val in _iter_protobuf_fields(data_bytes):
            if fnum == 1 and wtype == 2:
                for sfnum, swtype, sval in _iter_protobuf_fields(val):
                    if sfnum == 19 and swtype == 2:
                        base_model = sval.decode("utf-8", errors="ignore").strip()
                    elif sfnum == 21 and swtype == 2:
                        tiered_model = sval.decode("utf-8", errors="ignore").strip()
                    elif sfnum == 11 and swtype == 2:
                        first_token_ms = _decode_duration_ms(sval)
                    elif sfnum == 12 and swtype == 2:
                        streaming_ms = _decode_duration_ms(sval)
    except ValueError:
        pass

    orch_model = ORCHESTRATOR_MODEL_MAP.get(base_model or "")
    if tiered_model:
        tid = model_id_of(tiered_model)
        if orch_model and (
            is_orchestrator(tid) or tid in ("gemini-flash", "gemini-flash-worker-agy")
        ):
            tiered_model = None

    chosen_model: Optional[str] = None
    for candidate in (tiered_model, orch_model, base_model):
        if candidate and candidate.strip() and candidate.strip().lower() != "unknown":
            chosen_model = candidate.strip()
            break

    timing: Optional[Tuple[int, int]] = None
    if first_token_ms is not None and streaming_ms is not None:
        latency_ms = first_token_ms + streaming_ms
        if latency_ms > 0:
            timing = (latency_ms, first_token_ms)
    return chosen_model, timing


def model_id_of(display: str) -> str:
    if " " not in display:
        return display
    normalized = (
        display.lower()
        .replace(" (", "-")
        .replace("(", "")
        .replace(")", "")
    )
    return "-".join(normalized.split())


def is_orchestrator(model: str) -> bool:
    return model_id_of(model.strip()).lower() in ORCHESTRATOR_MODE_MAP


def is_orchestrator_worker(model: str) -> bool:
    return model_id_of(model.strip()).lower() == "gemini-flash-worker-agy"


def is_unresolved_worker_target(model: str) -> bool:
    mid = model_id_of(model.strip()).lower()
    return (
        not mid
        or mid == "unknown"
        or is_orchestrator(mid)
        or is_orchestrator_worker(mid)
        or mid == "gemini-flash"
    )


def model_from_settings_change(content: str) -> Optional[str]:
    idx = content.find("Model Selection")
    if idx < 0:
        return None
    rest = content[idx:]
    to_idx = rest.find(" to ")
    if to_idx < 0:
        return None
    tail = rest[to_idx + 4 :]
    end = len(tail)
    for sep in (". ", "\n", "`"):
        pos = tail.find(sep)
        if pos >= 0 and pos < end:
            end = pos
    model = tail[:end].strip().strip(".").strip()
    if not model or model.lower() == "none":
        return None
    return model


def _parse_timestamp_to_seconds(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        num = int(value)
        return num // 1000 if num > 10_000_000_000 else num
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        if text.isdigit():
            num = int(text)
            return num // 1000 if num > 10_000_000_000 else num
        try:
            iso = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            return 0
    return 0


def agy_session_roots(home: Optional[Path] = None) -> List[Path]:
    """Ported from `session_manager/providers/agy.rs::session_sources_for`."""
    base = home or get_real_home_dir()
    gemini = base / ".gemini"
    roots: List[Path] = [
        gemini / "antigravity-cli" / "brain",
        gemini / "antigravity" / "brain",
        gemini / "antigravity-ide" / "brain",
        gemini / "antigravity-acp" / "brain",
    ]
    key_profiles = base / ".cc-switch" / "agy"
    if key_profiles.is_dir():
        for child in sorted(key_profiles.iterdir()):
            if child.is_dir():
                roots.append(child / "antigravity-cli" / "brain")

    t3_homes: List[Path] = []
    env_t3 = os.environ.get("T3CODE_HOME", "").strip()
    if env_t3:
        t3_homes.append(Path(env_t3))
    t3_homes.append(base / ".t3")
    seen_t3 = set()
    for t3_home in t3_homes:
        try:
            key = str(t3_home.resolve())
        except OSError:
            key = str(t3_home)
        if key in seen_t3 or not t3_home.is_dir():
            continue
        seen_t3.add(key)
        for state_dir in ("userdata", "dev"):
            inst_root = t3_home / state_dir / "providers" / "antigravity"
            if inst_root.is_dir():
                for inst in sorted(inst_root.iterdir()):
                    if inst.is_dir():
                        roots.append(inst / "antigravity-acp" / "brain")
    return [r for r in roots if r.is_dir()]


def discover_agy_transcripts(home: Optional[Path] = None) -> List[Tuple[str, Path]]:
    seen_ids = set()
    found: List[Tuple[str, Path]] = []
    for root in agy_session_roots(home):
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            sid = entry.name
            if not VALID_SESSION_ID_RE.match(sid) or sid in seen_ids:
                continue
            logs_dir = entry / ".system_generated" / "logs"
            # Prefer compact transcript.jsonl (identical token/model fields, ~2x-10x smaller I/O than transcript_full.jsonl)
            transcript = logs_dir / "transcript.jsonl"
            if not transcript.is_file():
                transcript = logs_dir / "transcript_full.jsonl"
            if transcript.is_file():
                seen_ids.add(sid)
                found.append((sid, transcript))
    return found


def _native_conversation_db(transcript: Path) -> Optional[Path]:
    # brain/<id>/.system_generated/logs/transcript_full.jsonl -> conversations/<id>.db
    try:
        session_dir = transcript.parent.parent.parent
        brain_dir = session_dir.parent
        if brain_dir.name != "brain":
            return None
        agy_root = brain_dir.parent
        db_path = agy_root / "conversations" / f"{session_dir.name}.db"
        return db_path if db_path.is_file() else None
    except Exception:
        return None


def _read_native_generations(
    db_path: Path, steps: Sequence[int]
) -> Dict[int, Tuple[Optional[str], Optional[Tuple[int, int]]]]:
    if not steps or not db_path.is_file():
        return {}
    result: Dict[int, Tuple[Optional[str], Optional[Tuple[int, int]]]] = {}
    try:
        conn = _open_sqlite_readonly(db_path, busy_timeout_ms=100)
    except sqlite3.Error:
        return {}
    try:
        for step in steps:
            row = conn.execute(
                "SELECT metadata FROM steps WHERE idx = ? AND step_type = 15",
                (int(step),),
            ).fetchone()
            if not row or not row[0]:
                continue
            gen_idx = _decode_step_generation_index(bytes(row[0]))
            if gen_idx is None:
                continue
            grow = conn.execute(
                "SELECT data FROM gen_metadata WHERE idx = ?",
                (int(gen_idx),),
            ).fetchone()
            if not grow or not grow[0]:
                continue
            model, timing = _decode_generation_info(bytes(grow[0]))
            if model is not None or timing is not None:
                result[step] = (model, timing)
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return result


def _parse_agy_transcript_range(
    session_id: str,
    transcript_path: Path,
    start_offset: int = 0,
    initial_model: Optional[str] = None,
    min_step_exclusive: int = -1,
) -> Tuple[List[UsageLogRecord], int, Optional[str], int]:
    """Parse Antigravity transcript (either full or tail slice) with minimal disk I/O.

    When `start_offset > 0`, seeks near the previous EOF (with a 64 KB overlap window to
    catch in-place RUNNING->DONE status transitions at the tail) and queries the companion
    `conversations/<id>.db` ONLY for newly completed step indices (`> min_step_exclusive`).
    """
    steps_map: Dict[int, Dict[str, Any]] = {}
    seek_pos = max(0, start_offset - 65536) if start_offset > 0 else 0
    end_offset = 0
    try:
        with transcript_path.open("rb") as fb:
            fb.seek(0, os.SEEK_END)
            end_offset = fb.tell()
            if end_offset < start_offset:
                # File was truncated or rewritten (e.g. compact): fall back to full read
                seek_pos = 0
                min_step_exclusive = -1
            fb.seek(seek_pos)
            if seek_pos > 0:
                # Discard partial line if we landed mid-UTF8/JSON line
                fb.readline()
            for raw_line in fb:
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                idx = obj.get("step_index")
                if isinstance(idx, int):
                    steps_map[idx] = obj
    except OSError:
        return [], 0, initial_model, min_step_exclusive

    ordered_indices = sorted(steps_map.keys())
    current_model: Optional[str] = initial_model
    model_by_step: Dict[int, str] = {}
    for idx in ordered_indices:
        row = steps_map[idx]
        rtype = row.get("type")
        if rtype == "USER_INPUT":
            content = row.get("content")
            if isinstance(content, str):
                picked = model_from_settings_change(content)
                if picked:
                    current_model = picked
        elif rtype == "PLANNER_RESPONSE" and current_model:
            model_by_step.setdefault(idx, current_model)

    done_steps: List[int] = []
    max_done_step = min_step_exclusive
    for idx in ordered_indices:
        row = steps_map[idx]
        if row.get("type") == "PLANNER_RESPONSE" and row.get("status") == "DONE":
            if idx > max_done_step:
                max_done_step = idx
            if idx > min_step_exclusive:
                done_steps.append(idx)

    native_info: Dict[int, Tuple[Optional[str], Optional[Tuple[int, int]]]] = {}
    native_db = _native_conversation_db(transcript_path)
    if native_db and done_steps:
        native_info = _read_native_generations(native_db, done_steps)

    records: List[UsageLogRecord] = []
    for idx in done_steps:
        row = steps_map[idx]
        inp = max(0, int(row.get("input_tokens") or 0))
        out = max(0, int(row.get("output_tokens") or 0))
        cache_r = max(0, int(row.get("cache_read_tokens") or 0))
        cache_w = max(0, int(row.get("cache_write_tokens") or 0))
        if inp == 0 and out == 0 and cache_r == 0 and cache_w == 0:
            continue

        raw_model = row.get("model")
        explicit = (
            raw_model.strip()
            if isinstance(raw_model, str)
            and raw_model.strip()
            and raw_model.strip().lower() != "unknown"
            else None
        )
        nat_model, nat_timing = native_info.get(idx, (None, None))
        display = explicit or model_by_step.get(idx) or nat_model or "unknown"

        native_worker = (
            nat_model if (nat_model and not is_unresolved_worker_target(nat_model)) else None
        )
        if is_orchestrator(display):
            actual = nat_model or display
        elif is_orchestrator_worker(display):
            actual = native_worker or "gemini-4-hydrogen"
        else:
            actual = display

        model = model_id_of(actual)
        latency_ms = nat_timing[0] if nat_timing else 0
        first_token_ms = nat_timing[1] if nat_timing else None
        created_at = _parse_timestamp_to_seconds(row.get("created_at"))

        records.append(
            UsageLogRecord(
                request_id=f"agy:{session_id}:{idx}",
                app_type="agy",
                provider_id="_agy_session",
                model=model,
                request_model=display,
                input_tokens=inp,
                output_tokens=out,
                cache_read_tokens=cache_r,
                cache_creation_tokens=cache_w,
                total_cost_usd=0.0,
                latency_ms=latency_ms,
                first_token_ms=first_token_ms,
                status_code=200,
                session_id=session_id,
                created_at=created_at,
                data_source="agy_native",
            )
        )
    return records, end_offset, current_model, max_done_step


def parse_agy_transcript(session_id: str, transcript_path: Path) -> List[UsageLogRecord]:
    """Parse one Antigravity transcript + companion native DB from byte 0."""
    recs, _, _, _ = _parse_agy_transcript_range(session_id, transcript_path)
    return recs


def collect_agy_native_incremental(
    file_cursors: Dict[str, Any],
    home: Optional[Path] = None,
    min_mtime_ts: int = 0,
) -> Tuple[List[UsageLogRecord], Dict[str, Any]]:
    """Incrementally scan Antigravity transcripts with zero redundant disk reads:

    1. Fingerprints ONLY `transcript.jsonl` `(mtime_ns, size)` — NEVER `conversations/<id>.db-wal`
       (Antigravity touches `.db-wal` on all 600+ historical DBs at startup, which caused
       CC Switch's multi-GB disk read storm).
    2. Skips cold transcripts older than `min_mtime_ts` at `stat()` without opening any file
       when `cc-switch.db` already covers historical sessions.
    3. Uses byte-offset tail seeking (`offset - 64KB`) on active growing sessions so a 30MB
       transcript only reads ~64KB + 1-2 SQLite point lookups per poll instead of 30MB + 500 queries.
    """
    updated_cursors: Dict[str, Any] = dict(file_cursors)
    all_records: List[UsageLogRecord] = []
    for session_id, transcript in discover_agy_transcripts(home):
        try:
            st = transcript.stat()
        except OSError:
            continue

        sig = f"{st.st_mtime_ns}:{st.st_size}"
        prev = updated_cursors.get(session_id) or updated_cursors.get(str(transcript))

        if isinstance(prev, dict) and prev.get("sig") == sig:
            updated_cursors[session_id] = prev
            continue
        if isinstance(prev, str) and prev.startswith(sig):
            updated_cursors[session_id] = {"sig": sig, "offset": st.st_size, "model": None, "max_step": -1}
            continue

        # Cold session never seen before, older than min_mtime_ts (already covered by cc-switch.db):
        # record its stat signature without reading the file or opening its 40MB conversation DB!
        if prev is None and min_mtime_ts > 0 and int(st.st_mtime) < min_mtime_ts:
            updated_cursors[session_id] = {
                "sig": sig,
                "offset": st.st_size,
                "model": None,
                "max_step": -1,
            }
            continue

        prev_offset = int(prev.get("offset", 0)) if isinstance(prev, dict) else 0
        prev_model = prev.get("model") if isinstance(prev, dict) else None
        prev_max_step = int(prev.get("max_step", -1)) if isinstance(prev, dict) else -1

        recs, end_off, cur_model, max_step = _parse_agy_transcript_range(
            session_id=session_id,
            transcript_path=transcript,
            start_offset=prev_offset,
            initial_model=prev_model,
            min_step_exclusive=prev_max_step,
        )
        all_records.extend(recs)
        updated_cursors.pop(str(transcript), None)
        updated_cursors[session_id] = {
            "sig": sig,
            "offset": end_off,
            "model": cur_model,
            "max_step": max_step,
        }
    return all_records, updated_cursors
