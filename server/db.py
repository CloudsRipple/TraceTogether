"""SQLite storage and reconciliation analytics for TraceTogether server.

Designed strictly for local-only authorized machines:
- Aggregates all authorized machines' CC Switch DB / local Antigravity usage.
- Zero calls to Google servers or Google services.
- Provides 5h / 7d / custom-range totals split by Gemini vs 3P (Claude/GPT),
  machine sync freshness checks, and manual quota-checkpoint reconciliation
  to detect unexplained quota drops caused by non-AI (Flow-only) family members.
"""

from __future__ import annotations

import os
import re
import sqlite3
import statistics
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from model_catalog import estimate_cost_usd, list_catalog_tiers, resolve_model_spec

DEFAULT_DB_PATH = Path(os.environ.get("TRACETOGETHER_DB", "data/tracetogether.db"))
SAFE_MACHINE_ID_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")

VALID_BUCKETS = ("gemini_5h", "gemini_weekly", "third_party_5h", "third_party_weekly")

BUCKET_TO_MODEL_GROUP = {
    "gemini_5h": "gemini",
    "gemini_weekly": "gemini",
    "third_party_5h": "claude_gpt_3p",
    "third_party_weekly": "claude_gpt_3p",
}


def classify_model_group(model: str) -> str:
    return resolve_model_spec(model).model_group


def slugify_member_id(name: str) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() or ch in ("-", "_") else "-" for ch in name.strip())
    cleaned = "-".join(part for part in cleaned.split("-") if part)
    return cleaned or f"member-{int(time.time())}"


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS members (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    account_label TEXT NOT NULL DEFAULT 'default',
    notes TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS machines (
    machine_id TEXT PRIMARY KEY,
    member_id TEXT NOT NULL,
    hostname TEXT NOT NULL DEFAULT '',
    os_platform TEXT NOT NULL DEFAULT '',
    account_label TEXT NOT NULL DEFAULT 'default',
    source_mode TEXT NOT NULL DEFAULT '',
    agent_version TEXT NOT NULL DEFAULT '',
    last_seen_at INTEGER NOT NULL,
    last_sync_logs INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (member_id) REFERENCES members(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_machines_member ON machines(member_id);
CREATE INDEX IF NOT EXISTS idx_machines_account ON machines(account_label);

CREATE TABLE IF NOT EXISTS request_logs (
    machine_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    account_label TEXT NOT NULL DEFAULT 'default',
    app_type TEXT NOT NULL DEFAULT 'agy',
    provider_id TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT 'unknown',
    request_model TEXT,
    canonical_model TEXT NOT NULL DEFAULT 'unknown',
    display_model TEXT NOT NULL DEFAULT 'Unknown',
    price_tier TEXT NOT NULL DEFAULT '未匹配',
    model_group TEXT NOT NULL DEFAULT 'other',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    real_total_tokens INTEGER NOT NULL DEFAULT 0,
    total_cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    first_token_ms INTEGER,
    status_code INTEGER NOT NULL DEFAULT 200,
    session_id TEXT,
    created_at INTEGER NOT NULL,
    data_source TEXT NOT NULL DEFAULT 'agy_session',
    ingested_at INTEGER NOT NULL,
    PRIMARY KEY (machine_id, request_id)
);

CREATE INDEX IF NOT EXISTS idx_logs_created ON request_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_app_created ON request_logs(app_type, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_app_acct_created ON request_logs(app_type, account_label, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_member_created ON request_logs(member_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_account_group ON request_logs(account_label, model_group, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_reconcile ON request_logs(app_type, model_group, account_label, created_at);
CREATE INDEX IF NOT EXISTS idx_logs_canonical ON request_logs(canonical_model, created_at DESC);

CREATE TABLE IF NOT EXISTS daily_rollups (
    machine_id TEXT NOT NULL,
    date TEXT NOT NULL,
    app_type TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    model TEXT NOT NULL,
    request_model TEXT NOT NULL DEFAULT '',
    pricing_model TEXT NOT NULL DEFAULT '',
    member_id TEXT NOT NULL,
    account_label TEXT NOT NULL DEFAULT 'default',
    canonical_model TEXT NOT NULL DEFAULT 'unknown',
    display_model TEXT NOT NULL DEFAULT 'Unknown',
    price_tier TEXT NOT NULL DEFAULT '未匹配',
    model_group TEXT NOT NULL DEFAULT 'other',
    request_count INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    real_total_tokens INTEGER NOT NULL DEFAULT 0,
    total_cost_usd REAL NOT NULL DEFAULT 0.0,
    avg_latency_ms INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (machine_id, date, app_type, provider_id, model, request_model, pricing_model)
);

CREATE INDEX IF NOT EXISTS idx_rollups_member_date ON daily_rollups(member_id, date);
CREATE INDEX IF NOT EXISTS idx_rollups_app_date ON daily_rollups(app_type, date);

CREATE TABLE IF NOT EXISTS quota_checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_label TEXT NOT NULL DEFAULT 'default',
    bucket TEXT NOT NULL CHECK (bucket IN ('gemini_5h', 'gemini_weekly', 'third_party_5h', 'third_party_weekly')),
    remaining_pct REAL NOT NULL CHECK (remaining_pct >= 0.0 AND remaining_pct <= 100.0),
    observed_at INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_checkpoints_acct_bucket_time
    ON quota_checkpoints(account_label, bucket, observed_at ASC);
"""


class TraceDB:
    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()
        self._init_schema()

    @contextmanager
    def connect(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        if write:
            self._write_lock.acquire()
        conn = sqlite3.connect(str(self.db_path), timeout=20.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -32000;")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE;")
            yield conn
            if write:
                conn.execute("COMMIT;")
        except Exception:
            if write and conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
            if write:
                self._write_lock.release()

    def _init_schema(self) -> None:
        with self._write_lock:
            conn = sqlite3.connect(str(self.db_path), timeout=20.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.executescript(SCHEMA_SQL)
                for table in ("request_logs", "daily_rollups"):
                    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                    for col, ddl in (
                        ("canonical_model", "TEXT NOT NULL DEFAULT 'unknown'"),
                        ("display_model", "TEXT NOT NULL DEFAULT 'Unknown'"),
                        ("price_tier", "TEXT NOT NULL DEFAULT '未匹配'"),
                    ):
                        if col not in cols:
                            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                conn.commit()
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Member & Machine Management
    # ------------------------------------------------------------------

    def ensure_member(
        self,
        conn: sqlite3.Connection,
        member_name: str,
        account_label: str = "default",
        member_email: str = "",
    ) -> str:
        name = member_name.strip() or "unknown"
        acct = account_label.strip() or "default"
        email = member_email.strip()[:160]
        existing = conn.execute(
            "SELECT id, account_label, notes FROM members WHERE lower(display_name) = lower(?) OR id = ?",
            (name, slugify_member_id(name)),
        ).fetchone()
        now = int(time.time())
        if existing:
            mid = str(existing["id"])
            new_acct = (
                acct
                if (acct != "default" and existing["account_label"] in ("", "default"))
                else existing["account_label"]
            )
            new_notes = email if email else existing["notes"]
            if new_acct != existing["account_label"] or new_notes != existing["notes"]:
                conn.execute(
                    "UPDATE members SET account_label = ?, notes = ?, updated_at = ? WHERE id = ?",
                    (new_acct, new_notes, now, mid),
                )
            return mid
        mid = slugify_member_id(name)
        conn.execute(
            """
            INSERT INTO members (id, display_name, account_label, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (mid, name, acct, email, now, now),
        )
        return mid

    def create_or_update_member(
        self,
        display_name: str,
        account_label: str = "default",
        notes: str = "",
        member_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = int(time.time())
        mid = member_id or slugify_member_id(display_name)
        acct = account_label.strip() or "default"
        with self.connect(write=True) as conn:
            existing = conn.execute("SELECT id FROM members WHERE id = ?", (mid,)).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE members
                    SET display_name = ?, account_label = ?, notes = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (display_name.strip(), acct, notes.strip(), now, mid),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO members (id, display_name, account_label, notes, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (mid, display_name.strip(), acct, notes.strip(), now, now),
                )
            row = conn.execute("SELECT * FROM members WHERE id = ?", (mid,)).fetchone()
            return dict(row)

    def patch_member(
        self,
        member_id: str,
        display_name: Optional[str] = None,
        account_label: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self.connect(write=True) as conn:
            row = conn.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
            if not row:
                return None
            new_name = display_name.strip() if display_name is not None else row["display_name"]
            new_acct = (
                (account_label.strip() or "default")
                if account_label is not None
                else row["account_label"]
            )
            new_notes = notes.strip() if notes is not None else row["notes"]
            conn.execute(
                """
                UPDATE members
                SET display_name = ?, account_label = ?, notes = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_name, new_acct, new_notes, int(time.time()), member_id),
            )
            updated = conn.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
            return dict(updated)

    def reassign_machine(
        self,
        machine_id: str,
        target_member_id: Optional[str] = None,
        account_label: Optional[str] = None,
    ) -> bool:
        with self.connect(write=True) as conn:
            mac = conn.execute(
                "SELECT machine_id, member_id, account_label FROM machines WHERE machine_id = ?",
                (machine_id,),
            ).fetchone()
            if not mac:
                return False
            new_member = target_member_id or mac["member_id"]
            if target_member_id:
                m = conn.execute("SELECT id FROM members WHERE id = ?", (target_member_id,)).fetchone()
                if not m:
                    return False
            new_acct = (
                (account_label.strip() or "default")
                if account_label is not None
                else mac["account_label"]
            )
            conn.execute(
                "UPDATE machines SET member_id = ?, account_label = ? WHERE machine_id = ?",
                (new_member, new_acct, machine_id),
            )
            conn.execute(
                "UPDATE request_logs SET member_id = ?, account_label = ? WHERE machine_id = ?",
                (new_member, new_acct, machine_id),
            )
            conn.execute(
                "UPDATE daily_rollups SET member_id = ?, account_label = ? WHERE machine_id = ?",
                (new_member, new_acct, machine_id),
            )
            return True

    def delete_member(self, member_id: str) -> bool:
        with self.connect(write=True) as conn:
            cur = conn.execute("DELETE FROM members WHERE id = ?", (member_id,))
            conn.execute("DELETE FROM request_logs WHERE member_id = ?", (member_id,))
            conn.execute("DELETE FROM daily_rollups WHERE member_id = ?", (member_id,))
            return cur.rowcount > 0

    def list_members(self) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            members = [
                dict(r)
                for r in conn.execute("SELECT * FROM members ORDER BY display_name ASC").fetchall()
            ]
            machines = [
                dict(r)
                for r in conn.execute("SELECT * FROM machines ORDER BY last_seen_at DESC").fetchall()
            ]
            by_member: Dict[str, List[Dict[str, Any]]] = {}
            for mac in machines:
                by_member.setdefault(mac["member_id"], []).append(mac)
            for m in members:
                m["machines"] = by_member.get(m["id"], [])
            return members

    # ------------------------------------------------------------------
    # Manual Quota Checkpoints (Zero Google API calls — user-entered observations)
    # ------------------------------------------------------------------

    def add_checkpoint(
        self,
        bucket: str,
        remaining_pct: float,
        account_label: str = "default",
        observed_at: Optional[int] = None,
        note: str = "",
    ) -> Dict[str, Any]:
        if bucket not in VALID_BUCKETS:
            raise ValueError(f"bucket must be one of {VALID_BUCKETS}")
        if not (0.0 <= remaining_pct <= 100.0):
            raise ValueError("remaining_pct must be between 0 and 100")
        now = int(time.time())
        obs = int(observed_at) if observed_at else now
        acct = account_label.strip() or "default"
        with self.connect(write=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO quota_checkpoints (account_label, bucket, remaining_pct, observed_at, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (acct, bucket, round(float(remaining_pct), 2), obs, note.strip(), now),
            )
            row = conn.execute(
                "SELECT * FROM quota_checkpoints WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    def delete_checkpoint(self, checkpoint_id: int) -> bool:
        with self.connect(write=True) as conn:
            cur = conn.execute("DELETE FROM quota_checkpoints WHERE id = ?", (checkpoint_id,))
            return cur.rowcount > 0

    def get_reconciliation(self, account_label: Optional[str] = None) -> Dict[str, Any]:
        """Compare consecutive manual quota checkpoints against authorized machines' local usage."""
        with self.connect() as conn:
            if account_label and account_label != "all":
                cps = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT * FROM quota_checkpoints
                        WHERE account_label = ?
                        ORDER BY account_label ASC, bucket ASC, observed_at ASC, id ASC
                        """,
                        (account_label,),
                    ).fetchall()
                ]
            else:
                cps = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT * FROM quota_checkpoints
                        ORDER BY account_label ASC, bucket ASC, observed_at ASC, id ASC
                        """
                    ).fetchall()
                ]

            grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
            for cp in cps:
                grouped.setdefault((cp["account_label"], cp["bucket"]), []).append(cp)

            intervals: List[Dict[str, Any]] = []
            cost_ratios_by_bucket: Dict[str, List[float]] = {}
            token_ratios_by_bucket: Dict[str, List[float]] = {}

            for (acct, bucket), items in grouped.items():
                mgroup = BUCKET_TO_MODEL_GROUP[bucket]
                for prev, curr in zip(items, items[1:]):
                    t1 = int(prev["observed_at"])
                    t2 = int(curr["observed_at"])
                    if t2 <= t1:
                        continue
                    dropped_pct = round(float(prev["remaining_pct"]) - float(curr["remaining_pct"]), 2)
                    is_reset = dropped_pct < 0

                    # Aggregate authorized machines' local agy usage in [t1, t2] for this model group
                    acct_clause = "" if acct == "all" else "AND l.account_label = ?"
                    q_params: List[Any] = [t1, t2, mgroup] + ([] if acct == "all" else [acct])
                    agg = conn.execute(
                        f"""
                        SELECT
                            COUNT(*) AS req_count,
                            COALESCE(SUM(l.real_total_tokens), 0) AS real_tokens,
                            COALESCE(SUM(l.input_tokens), 0) AS input_tokens,
                            COALESCE(SUM(l.output_tokens), 0) AS output_tokens,
                            COALESCE(SUM(l.cache_read_tokens), 0) AS cache_read_tokens,
                            COALESCE(SUM(l.total_cost_usd), 0.0) AS cost_usd
                        FROM request_logs l
                        WHERE l.app_type = 'agy'
                          AND l.created_at >= ? AND l.created_at <= ?
                          AND l.model_group = ?
                          {acct_clause}
                        """,
                        q_params,
                    ).fetchone()

                    by_member = [
                        dict(r)
                        for r in conn.execute(
                            f"""
                            SELECT
                                m.display_name,
                                COUNT(*) AS req_count,
                                COALESCE(SUM(l.real_total_tokens), 0) AS real_tokens,
                                ROUND(COALESCE(SUM(l.total_cost_usd), 0.0), 4) AS cost_usd
                            FROM request_logs l
                            JOIN members m ON m.id = l.member_id
                            WHERE l.app_type = 'agy'
                              AND l.created_at >= ? AND l.created_at <= ?
                              AND l.model_group = ?
                              {acct_clause}
                            GROUP BY l.member_id
                            ORDER BY cost_usd DESC, real_tokens DESC
                            """,
                            q_params,
                        ).fetchall()
                    ]

                    mac_rows = conn.execute(
                        "SELECT machine_id, last_seen_at FROM machines WHERE account_label = ?",
                        (acct,),
                    ).fetchall()
                    total_machines = len(mac_rows)
                    stale_machines = [
                        r["machine_id"] for r in mac_rows if int(r["last_seen_at"]) < t2
                    ]

                    our_reqs = int(agg["req_count"])
                    our_tokens = int(agg["real_tokens"])
                    our_cost = round(float(agg["cost_usd"]), 4)
                    tokens_per_pct: Optional[float] = None
                    cost_per_pct: Optional[float] = None
                    if dropped_pct > 0 and our_reqs > 0:
                        tokens_per_pct = round(our_tokens / dropped_pct, 1)
                        token_ratios_by_bucket.setdefault(bucket, []).append(tokens_per_pct)
                        if our_cost > 0:
                            cost_per_pct = round(our_cost / dropped_pct, 4)
                            cost_ratios_by_bucket.setdefault(bucket, []).append(cost_per_pct)

                    intervals.append(
                        {
                            "account_label": acct,
                            "bucket": bucket,
                            "model_group": mgroup,
                            "from_id": prev["id"],
                            "to_id": curr["id"],
                            "from_ts": t1,
                            "to_ts": t2,
                            "from_remaining_pct": prev["remaining_pct"],
                            "to_remaining_pct": curr["remaining_pct"],
                            "dropped_pct": dropped_pct,
                            "is_reset": is_reset,
                            "note": curr["note"],
                            "our_requests": our_reqs,
                            "our_real_tokens": our_tokens,
                            "our_cost_usd": our_cost,
                            "our_by_member": by_member,
                            "tokens_per_pct": tokens_per_pct,
                            "cost_per_pct": cost_per_pct,
                            "total_machines": total_machines,
                            "stale_machines": stale_machines,
                        }
                    )

            # Second pass: prefer price-weighted cost_per_pct ($ / 1%) baseline over raw tokens
            cost_medians = {
                b: statistics.median(vals)
                for b, vals in cost_ratios_by_bucket.items()
                if len(vals) >= 2
            }
            token_medians = {
                b: statistics.median(vals)
                for b, vals in token_ratios_by_bucket.items()
                if len(vals) >= 2
            }
            for iv in intervals:
                if iv["is_reset"]:
                    iv["verdict"] = "reset"
                    iv["verdict_label"] = "额度已重置"
                elif iv["dropped_pct"] == 0:
                    iv["verdict"] = "no_change"
                    iv["verdict_label"] = "额度无变化"
                elif iv["our_requests"] == 0 and iv["dropped_pct"] >= 1.0:
                    if iv["stale_machines"]:
                        iv["verdict"] = "pending_sync"
                        iv["verdict_label"] = (
                            f"待确认：己方记录为 0，但有 {len(iv['stale_machines'])} 台授权机器尚未同步到此时间"
                        )
                    else:
                        iv["verdict"] = "suspected_unauthorized"
                        iv["verdict_label"] = (
                            f"高度疑似外部偷用：额度掉了 {iv['dropped_pct']}%，同期己方全部授权机器用量为 0"
                        )
                else:
                    c_med = cost_medians.get(iv["bucket"])
                    cpp = iv["cost_per_pct"]
                    t_med = token_medians.get(iv["bucket"])
                    tpp = iv["tokens_per_pct"]
                    if c_med and cpp is not None and iv["dropped_pct"] >= 5.0 and cpp < c_med * 0.35:
                        iv["verdict"] = "low_ratio_warning"
                        iv["verdict_label"] = (
                            f"价格加权消耗偏低：本次 ${cpp:.3f}/% 远低于历史中位 ${c_med:.3f}/%，疑混入外部用量"
                        )
                    elif (not c_med) and t_med and tpp is not None and iv["dropped_pct"] >= 5.0 and tpp < t_med * 0.35:
                        iv["verdict"] = "low_ratio_warning"
                        iv["verdict_label"] = (
                            "消耗比例异常偏低：单位掉额对应的己方 Token 远低于历史中位数，可能混入外部消耗"
                        )
                    else:
                        iv["verdict"] = "normal"
                        iv["verdict_label"] = "与己方授权机器消耗吻合"

            intervals.sort(key=lambda x: x["to_ts"], reverse=True)
            cps_desc = list(reversed(cps))
            return {
                "checkpoints": cps_desc,
                "intervals": intervals,
                "suspected_count": sum(
                    1
                    for iv in intervals
                    if iv["verdict"] in ("suspected_unauthorized", "low_ratio_warning")
                ),
                "bucket_medians_cost_per_pct": {k: round(v, 4) for k, v in cost_medians.items()},
                "bucket_medians_tokens_per_pct": {k: round(v, 1) for k, v in token_medians.items()},
            }

    # ------------------------------------------------------------------
    # Ingestion
    # ------------------------------------------------------------------

    def ingest_sync(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        now = int(time.time())
        machine_id = str(payload.get("machine_id", "")).strip()
        member_name = str(payload.get("member_name", "")).strip() or machine_id
        member_email = str(payload.get("member_email", "")).strip()[:160]
        account_label = str(payload.get("account_label", "")).strip() or "default"
        hostname = str(payload.get("hostname", "")).strip()
        os_platform = str(payload.get("os_platform", "")).strip()
        source_mode = str(payload.get("source_mode", "")).strip()
        agent_version = str(payload.get("agent_version", "")).strip()
        request_logs = payload.get("request_logs") or []
        daily_rollups = payload.get("daily_rollups") or []

        if not machine_id:
            raise ValueError("machine_id is required")
        if not SAFE_MACHINE_ID_RE.match(machine_id):
            raise ValueError("machine_id contains invalid characters")

        with self.connect(write=True) as conn:
            existing_machine = conn.execute(
                "SELECT member_id, account_label FROM machines WHERE machine_id = ?", (machine_id,)
            ).fetchone()
            if existing_machine:
                member_id = str(existing_machine["member_id"])
                if account_label == "default" and existing_machine["account_label"]:
                    account_label = str(existing_machine["account_label"])
                if member_email:
                    conn.execute(
                        "UPDATE members SET notes = ?, display_name = CASE WHEN ? != '' AND ? != ? THEN ? ELSE display_name END, updated_at = ? WHERE id = ?",
                        (member_email, member_name, member_name, machine_id, member_name, now, member_id),
                    )
            else:
                member_id = self.ensure_member(conn, member_name, account_label, member_email)

            conn.execute(
                """
                INSERT INTO machines (
                    machine_id, member_id, hostname, os_platform, account_label,
                    source_mode, agent_version, last_seen_at, last_sync_logs
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(machine_id) DO UPDATE SET
                    hostname = excluded.hostname,
                    os_platform = excluded.os_platform,
                    account_label = CASE WHEN excluded.account_label != 'default' THEN excluded.account_label ELSE machines.account_label END,
                    source_mode = excluded.source_mode,
                    agent_version = excluded.agent_version,
                    last_seen_at = excluded.last_seen_at,
                    last_sync_logs = excluded.last_sync_logs
                """,
                (
                    machine_id,
                    member_id,
                    hostname,
                    os_platform,
                    account_label,
                    source_mode,
                    agent_version,
                    now,
                    len(request_logs),
                ),
            )

            log_rows = []
            for r in request_logs:
                req_id = str(r.get("request_id", "")).strip()
                if not req_id:
                    continue
                inp = max(0, int(r.get("input_tokens") or 0))
                out = max(0, int(r.get("output_tokens") or 0))
                cr = max(0, int(r.get("cache_read_tokens") or 0))
                cc = max(0, int(r.get("cache_creation_tokens") or 0))
                real_total = inp + out + cr + cc
                model = str(r.get("model") or "unknown")
                req_model = r.get("request_model")
                spec = resolve_model_spec(model, req_model)
                unified_cost = (
                    estimate_cost_usd(spec, inp, out, cr, cc)
                    if spec.input_per_m > 0
                    else float(r.get("total_cost_usd") or 0.0)
                )
                log_rows.append(
                    (
                        machine_id,
                        req_id,
                        member_id,
                        account_label,
                        str(r.get("app_type") or "agy"),
                        str(r.get("provider_id") or ""),
                        model,
                        req_model,
                        spec.canonical_model,
                        spec.display_name,
                        spec.price_tier,
                        spec.model_group,
                        inp,
                        out,
                        cr,
                        cc,
                        real_total,
                        unified_cost,
                        max(0, int(r.get("latency_ms") or 0)),
                        r.get("first_token_ms"),
                        int(r.get("status_code") or 200),
                        r.get("session_id"),
                        int(r.get("created_at") or now),
                        str(r.get("data_source") or "agy_session"),
                        now,
                    )
                )

            if log_rows:
                conn.executemany(
                    """
                    INSERT INTO request_logs (
                        machine_id, request_id, member_id, account_label, app_type, provider_id,
                        model, request_model, canonical_model, display_model, price_tier, model_group,
                        input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                        real_total_tokens, total_cost_usd, latency_ms, first_token_ms, status_code,
                        session_id, created_at, data_source, ingested_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(machine_id, request_id) DO UPDATE SET
                        member_id = excluded.member_id,
                        account_label = excluded.account_label,
                        model = CASE WHEN excluded.model != 'unknown' THEN excluded.model ELSE request_logs.model END,
                        request_model = COALESCE(excluded.request_model, request_logs.request_model),
                        canonical_model = CASE WHEN excluded.canonical_model != 'unknown' THEN excluded.canonical_model ELSE request_logs.canonical_model END,
                        display_model = CASE WHEN excluded.canonical_model != 'unknown' THEN excluded.display_model ELSE request_logs.display_model END,
                        price_tier = CASE WHEN excluded.canonical_model != 'unknown' THEN excluded.price_tier ELSE request_logs.price_tier END,
                        model_group = CASE WHEN excluded.canonical_model != 'unknown' THEN excluded.model_group ELSE request_logs.model_group END,
                        input_tokens = excluded.input_tokens,
                        output_tokens = excluded.output_tokens,
                        cache_read_tokens = excluded.cache_read_tokens,
                        cache_creation_tokens = excluded.cache_creation_tokens,
                        real_total_tokens = excluded.real_total_tokens,
                        total_cost_usd = CASE WHEN excluded.total_cost_usd > 0 THEN excluded.total_cost_usd ELSE request_logs.total_cost_usd END,
                        latency_ms = CASE WHEN excluded.latency_ms > 0 THEN excluded.latency_ms ELSE request_logs.latency_ms END,
                        first_token_ms = COALESCE(excluded.first_token_ms, request_logs.first_token_ms),
                        ingested_at = excluded.ingested_at
                    """,
                    log_rows,
                )

            rollup_rows = []
            for r in daily_rollups:
                date_str = str(r.get("date", "")).strip()
                if not date_str:
                    continue
                inp = max(0, int(r.get("input_tokens") or 0))
                out = max(0, int(r.get("output_tokens") or 0))
                cr = max(0, int(r.get("cache_read_tokens") or 0))
                cc = max(0, int(r.get("cache_creation_tokens") or 0))
                real_total = inp + out + cr + cc
                model = str(r.get("model") or "unknown")
                req_model = str(r.get("request_model") or "")
                spec = resolve_model_spec(model, req_model)
                unified_cost = (
                    estimate_cost_usd(spec, inp, out, cr, cc)
                    if spec.input_per_m > 0
                    else float(r.get("total_cost_usd") or 0.0)
                )
                rollup_rows.append(
                    (
                        machine_id,
                        date_str,
                        str(r.get("app_type") or "agy"),
                        str(r.get("provider_id") or ""),
                        model,
                        req_model,
                        str(r.get("pricing_model") or ""),
                        member_id,
                        account_label,
                        spec.canonical_model,
                        spec.display_name,
                        spec.price_tier,
                        spec.model_group,
                        max(0, int(r.get("request_count") or 0)),
                        max(0, int(r.get("success_count") or 0)),
                        inp,
                        out,
                        cr,
                        cc,
                        real_total,
                        unified_cost,
                        max(0, int(r.get("avg_latency_ms") or 0)),
                        now,
                    )
                )

            if rollup_rows:
                conn.executemany(
                    """
                    INSERT INTO daily_rollups (
                        machine_id, date, app_type, provider_id, model, request_model, pricing_model,
                        member_id, account_label, canonical_model, display_model, price_tier, model_group,
                        request_count, success_count, input_tokens, output_tokens, cache_read_tokens,
                        cache_creation_tokens, real_total_tokens, total_cost_usd, avg_latency_ms, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(machine_id, date, app_type, provider_id, model, request_model, pricing_model)
                    DO UPDATE SET
                        member_id = excluded.member_id,
                        account_label = excluded.account_label,
                        canonical_model = excluded.canonical_model,
                        display_model = excluded.display_model,
                        price_tier = excluded.price_tier,
                        model_group = excluded.model_group,
                        request_count = excluded.request_count,
                        success_count = excluded.success_count,
                        input_tokens = excluded.input_tokens,
                        output_tokens = excluded.output_tokens,
                        cache_read_tokens = excluded.cache_read_tokens,
                        cache_creation_tokens = excluded.cache_creation_tokens,
                        real_total_tokens = excluded.real_total_tokens,
                        total_cost_usd = excluded.total_cost_usd,
                        avg_latency_ms = excluded.avg_latency_ms,
                        updated_at = excluded.updated_at
                    """,
                    rollup_rows,
                )

        return {
            "member_id": member_id,
            "machine_id": machine_id,
            "account_label": account_label,
            "logs_upserted": len(log_rows),
            "rollups_upserted": len(rollup_rows),
        }

    def rollup_and_prune_old_logs(self, retain_days: int = 14) -> int:
        """Archive detail rows strictly older than local midnight (today - retain_days)
        into `daily_rollups`, then prune them so SQLite stays compact forever.
        """
        if retain_days <= 0:
            return 0
        now_local = datetime.now().astimezone()
        cutoff_day = (now_local - timedelta(days=retain_days - 1)).date()
        cutoff_ts = int(
            datetime(cutoff_day.year, cutoff_day.month, cutoff_day.day, tzinfo=now_local.tzinfo).timestamp()
        )
        now = int(time.time())
        with self.connect(write=True) as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM request_logs WHERE created_at < ?", (cutoff_ts,)
            ).fetchone()[0]
            if not cnt:
                return 0
            conn.execute(
                """
                INSERT INTO daily_rollups (
                    machine_id, date, app_type, provider_id, model, request_model, pricing_model,
                    member_id, account_label, canonical_model, display_model, price_tier, model_group,
                    request_count, success_count, input_tokens, output_tokens, cache_read_tokens,
                    cache_creation_tokens, real_total_tokens, total_cost_usd, avg_latency_ms, updated_at
                )
                SELECT
                    l.machine_id,
                    date(l.created_at, 'unixepoch', 'localtime') AS d,
                    l.app_type,
                    l.provider_id,
                    l.model,
                    COALESCE(l.request_model, ''),
                    '',
                    l.member_id,
                    l.account_label,
                    l.canonical_model,
                    l.display_model,
                    l.price_tier,
                    l.model_group,
                    COUNT(*),
                    SUM(CASE WHEN l.status_code >= 200 AND l.status_code < 300 THEN 1 ELSE 0 END),
                    SUM(l.input_tokens),
                    SUM(l.output_tokens),
                    SUM(l.cache_read_tokens),
                    SUM(l.cache_creation_tokens),
                    SUM(l.real_total_tokens),
                    SUM(l.total_cost_usd),
                    CAST(AVG(l.latency_ms) AS INTEGER),
                    ?
                FROM request_logs l
                WHERE l.created_at < ?
                GROUP BY l.machine_id, d, l.app_type, l.provider_id, l.model, COALESCE(l.request_model, '')
                ON CONFLICT(machine_id, date, app_type, provider_id, model, request_model, pricing_model)
                DO UPDATE SET
                    request_count = daily_rollups.request_count + excluded.request_count,
                    success_count = daily_rollups.success_count + excluded.success_count,
                    input_tokens = daily_rollups.input_tokens + excluded.input_tokens,
                    output_tokens = daily_rollups.output_tokens + excluded.output_tokens,
                    cache_read_tokens = daily_rollups.cache_read_tokens + excluded.cache_read_tokens,
                    cache_creation_tokens = daily_rollups.cache_creation_tokens + excluded.cache_creation_tokens,
                    real_total_tokens = daily_rollups.real_total_tokens + excluded.real_total_tokens,
                    total_cost_usd = daily_rollups.total_cost_usd + excluded.total_cost_usd,
                    updated_at = excluded.updated_at
                """,
                (now, cutoff_ts),
            )
            cur = conn.execute("DELETE FROM request_logs WHERE created_at < ?", (cutoff_ts,))
            return int(cur.rowcount or 0)

    # ------------------------------------------------------------------
    # Analytics & Dual-Window Queries
    # ------------------------------------------------------------------

    @staticmethod
    def _range_bounds(
        range_key: str,
        start_ts: Optional[int] = None,
        end_ts: Optional[int] = None,
    ) -> Tuple[int, int, Optional[str]]:
        now = int(time.time())
        if start_ts is not None or end_ts is not None:
            s = int(start_ts or 0)
            e = int(end_ts or now)
            return s, e, None
        if range_key == "5h":
            return now - 5 * 3600, now, None
        if range_key == "24h":
            return now - 24 * 3600, now, None
        if range_key == "7d":
            return now - 7 * 86400, now, None
        if range_key == "30d":
            s = now - 30 * 86400
            return s, now, datetime.fromtimestamp(s).strftime("%Y-%m-%d")
        return 0, now, "1970-01-01"

    def _non_overlapping_rollup_cte(
        self, app_type: str, account_label: str, start_date: Optional[str]
    ) -> Tuple[str, List[Any]]:
        if start_date is None:
            return (
                "SELECT NULL AS member_id, NULL AS machine_id, NULL AS model, "
                "NULL AS canonical_model, NULL AS display_model, NULL AS price_tier, NULL AS model_group, "
                "0 AS request_count, 0 AS input_tokens, 0 AS output_tokens, 0 AS cache_read_tokens, "
                "0 AS cache_creation_tokens, 0 AS real_total_tokens, 0.0 AS total_cost_usd, '' AS date WHERE 1=0",
                [],
            )
        r_clauses = ["r.date >= ?"]
        d_clauses = ["1=1"]
        d_params: List[Any] = []
        r_params: List[Any] = [start_date]
        if app_type != "all":
            d_clauses.append("d.app_type = ?")
            d_params.append(app_type)
            r_clauses.append("r.app_type = ?")
            r_params.append(app_type)
        if account_label != "all":
            d_clauses.append("d.account_label = ?")
            d_params.append(account_label)
            r_clauses.append("r.account_label = ?")
            r_params.append(account_label)

        sql = f"""
            SELECT
                r.member_id, r.machine_id, r.model,
                r.canonical_model, r.display_model, r.price_tier, r.model_group,
                r.request_count, r.input_tokens, r.output_tokens,
                r.cache_read_tokens, r.cache_creation_tokens,
                r.real_total_tokens, r.total_cost_usd, r.date
            FROM daily_rollups r
            LEFT JOIN (
                SELECT d.machine_id, d.app_type,
                       MIN(date(d.created_at, 'unixepoch', 'localtime')) AS min_detail_date
                FROM request_logs d
                WHERE {' AND '.join(d_clauses)}
                GROUP BY d.machine_id, d.app_type
            ) b ON b.machine_id = r.machine_id AND b.app_type = r.app_type
            WHERE {' AND '.join(r_clauses)}
              AND (b.min_detail_date IS NULL OR r.date < b.min_detail_date)
        """
        return sql, d_params + r_params

    def _window_snapshot(
        self, conn: sqlite3.Connection, hours: int, app_type: str, account_label: str
    ) -> Dict[str, Any]:
        since = int(time.time()) - hours * 3600
        clauses = ["created_at >= ?"]
        params: List[Any] = [since]
        if app_type != "all":
            clauses.append("app_type = ?")
            params.append(app_type)
        if account_label != "all":
            clauses.append("account_label = ?")
            params.append(account_label)
        row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_requests,
                COALESCE(SUM(real_total_tokens), 0) AS real_total_tokens,
                COALESCE(SUM(total_cost_usd), 0.0) AS total_cost_usd,
                COALESCE(SUM(CASE WHEN model_group = 'gemini' THEN 1 ELSE 0 END), 0) AS gemini_requests,
                COALESCE(SUM(CASE WHEN model_group = 'gemini' THEN real_total_tokens ELSE 0 END), 0) AS gemini_tokens,
                COALESCE(SUM(CASE WHEN model_group = 'claude_gpt_3p' THEN 1 ELSE 0 END), 0) AS third_party_requests,
                COALESCE(SUM(CASE WHEN model_group = 'claude_gpt_3p' THEN real_total_tokens ELSE 0 END), 0) AS third_party_tokens,
                MAX(created_at) AS last_active_at
            FROM request_logs
            WHERE {' AND '.join(clauses)}
            """,
            params,
        ).fetchone()
        return {
            "hours": hours,
            "total_requests": int(row["total_requests"]),
            "real_total_tokens": int(row["real_total_tokens"]),
            "total_cost_usd": round(float(row["total_cost_usd"]), 4),
            "gemini_requests": int(row["gemini_requests"]),
            "gemini_tokens": int(row["gemini_tokens"]),
            "third_party_requests": int(row["third_party_requests"]),
            "third_party_tokens": int(row["third_party_tokens"]),
            "last_active_at": row["last_active_at"],
        }

    def get_overview(
        self,
        range_key: str = "5h",
        app_type: str = "agy",
        account_label: str = "all",
        start_ts: Optional[int] = None,
        end_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        s_ts, e_ts, start_date = self._range_bounds(range_key, start_ts, end_ts)
        rollup_sql, rollup_params = self._non_overlapping_rollup_cte(
            app_type, account_label, start_date
        )
        detail_clauses = ["created_at >= ?", "created_at <= ?"]
        detail_params: List[Any] = [s_ts, e_ts]
        if app_type != "all":
            detail_clauses.append("app_type = ?")
            detail_params.append(app_type)
        if account_label != "all":
            detail_clauses.append("account_label = ?")
            detail_params.append(account_label)
        detail_where = " AND ".join(detail_clauses)

        with self.connect() as conn:
            window_5h = self._window_snapshot(conn, 5, app_type, account_label)
            window_7d = self._window_snapshot(conn, 7 * 24, app_type, account_label)

            member_where = (
                ""
                if account_label == "all"
                else "WHERE m.account_label = ? OR EXISTS (SELECT 1 FROM machines mc WHERE mc.member_id = m.id AND mc.account_label = ?) OR EXISTS (SELECT 1 FROM combined c2 WHERE c2.member_id = m.id)"
            )
            member_extra_params = [] if account_label == "all" else [account_label, account_label]

            member_sql = f"""
                WITH combined AS (
                    SELECT
                        member_id, machine_id, model, model_group,
                        1 AS request_count,
                        input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                        real_total_tokens, total_cost_usd, created_at
                    FROM request_logs
                    WHERE {detail_where}
                    UNION ALL
                    SELECT
                        member_id, machine_id, model, model_group,
                        request_count,
                        input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                        real_total_tokens, total_cost_usd,
                        CAST(strftime('%s', date) AS INTEGER) AS created_at
                    FROM ({rollup_sql})
                )
                SELECT
                    m.id AS member_id,
                    m.display_name,
                    m.account_label,
                    m.notes,
                    COALESCE(SUM(c.request_count), 0) AS total_requests,
                    COALESCE(SUM(c.input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(c.output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(c.cache_read_tokens), 0) AS cache_read_tokens,
                    COALESCE(SUM(c.cache_creation_tokens), 0) AS cache_creation_tokens,
                    COALESCE(SUM(c.real_total_tokens), 0) AS real_total_tokens,
                    COALESCE(SUM(c.total_cost_usd), 0.0) AS total_cost_usd,
                    COALESCE(SUM(CASE WHEN c.model_group = 'gemini' THEN c.real_total_tokens ELSE 0 END), 0) AS gemini_tokens,
                    COALESCE(SUM(CASE WHEN c.model_group = 'claude_gpt_3p' THEN c.real_total_tokens ELSE 0 END), 0) AS third_party_tokens,
                    MAX(c.created_at) AS last_active_at
                FROM members m
                LEFT JOIN combined c ON c.member_id = m.id
                {member_where}
                GROUP BY m.id
                ORDER BY real_total_tokens DESC, m.display_name ASC
            """
            member_rows = [
                dict(r)
                for r in conn.execute(
                    member_sql, detail_params + rollup_params + member_extra_params
                ).fetchall()
            ]

            grand_tokens = sum(r["real_total_tokens"] for r in member_rows)
            grand_requests = sum(r["total_requests"] for r in member_rows)
            grand_cost = sum(r["total_cost_usd"] for r in member_rows)
            grand_gemini = sum(r["gemini_tokens"] for r in member_rows)
            grand_3p = sum(r["third_party_tokens"] for r in member_rows)

            for r in member_rows:
                r["share_pct"] = (
                    round((r["real_total_tokens"] / grand_tokens) * 100.0, 2)
                    if grand_tokens > 0
                    else 0.0
                )

            model_sql = f"""
                WITH combined AS (
                    SELECT model, canonical_model, display_model, price_tier, model_group,
                           1 AS request_count, real_total_tokens, total_cost_usd
                    FROM request_logs
                    WHERE {detail_where}
                    UNION ALL
                    SELECT model, canonical_model, display_model, price_tier, model_group,
                           request_count, real_total_tokens, total_cost_usd
                    FROM ({rollup_sql})
                )
                SELECT
                    canonical_model AS model,
                    display_model,
                    price_tier,
                    model_group,
                    SUM(request_count) AS request_count,
                    SUM(real_total_tokens) AS real_total_tokens,
                    ROUND(SUM(total_cost_usd), 4) AS total_cost_usd,
                    GROUP_CONCAT(DISTINCT model) AS raw_variants
                FROM combined
                GROUP BY canonical_model, display_model, price_tier, model_group
                ORDER BY total_cost_usd DESC, real_total_tokens DESC
                LIMIT 20
            """
            models = [
                dict(r)
                for r in conn.execute(model_sql, detail_params + rollup_params).fetchall()
            ]

            tier_sql = f"""
                WITH combined AS (
                    SELECT price_tier, model_group, 1 AS request_count, real_total_tokens, total_cost_usd
                    FROM request_logs
                    WHERE {detail_where}
                    UNION ALL
                    SELECT price_tier, model_group, request_count, real_total_tokens, total_cost_usd
                    FROM ({rollup_sql})
                )
                SELECT
                    price_tier,
                    model_group,
                    SUM(request_count) AS request_count,
                    SUM(real_total_tokens) AS real_total_tokens,
                    ROUND(SUM(total_cost_usd), 4) AS total_cost_usd
                FROM combined
                GROUP BY price_tier, model_group
                ORDER BY total_cost_usd DESC, real_total_tokens DESC
            """
            price_tiers = [
                dict(r)
                for r in conn.execute(tier_sql, detail_params + rollup_params).fetchall()
            ]

            mac_where = "" if account_label == "all" else "WHERE mc.account_label = ?"
            mac_params = [] if account_label == "all" else [account_label]
            machines = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT mc.*, mb.display_name AS member_name, mb.notes AS member_email
                    FROM machines mc
                    JOIN members mb ON mb.id = mc.member_id
                    {mac_where}
                    ORDER BY mc.last_seen_at DESC
                    """,
                    mac_params,
                ).fetchall()
            ]
            now = int(time.time())
            stale_threshold = 600  # 10 minutes
            fresh_count = 0
            for mac in machines:
                age = max(0, now - int(mac["last_seen_at"] or 0))
                mac["sync_age_seconds"] = age
                mac["is_fresh"] = age <= stale_threshold
                if mac["is_fresh"]:
                    fresh_count += 1

            apps_available = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT app_type FROM request_logs UNION SELECT DISTINCT app_type FROM daily_rollups ORDER BY 1"
                ).fetchall()
            ]
            accounts_available = [
                r[0]
                for r in conn.execute(
                    """
                    SELECT DISTINCT account_label FROM machines WHERE account_label != ''
                    UNION SELECT DISTINCT account_label FROM members WHERE account_label != ''
                    UNION SELECT DISTINCT account_label FROM quota_checkpoints WHERE account_label != ''
                    ORDER BY 1
                    """
                ).fetchall()
            ]

            return {
                "range": range_key,
                "start_ts": s_ts,
                "end_ts": e_ts,
                "app_type": app_type,
                "account_label": account_label,
                "apps_available": apps_available or ["agy"],
                "accounts_available": accounts_available or ["default"],
                "windows": {
                    "5h": window_5h,
                    "7d": window_7d,
                },
                "fleet_health": {
                    "total_machines": len(machines),
                    "fresh_machines": fresh_count,
                    "stale_machines": len(machines) - fresh_count,
                    "all_fresh": len(machines) > 0 and fresh_count == len(machines),
                },
                "summary": {
                    "total_requests": grand_requests,
                    "real_total_tokens": grand_tokens,
                    "total_cost_usd": round(grand_cost, 4),
                    "gemini_tokens": grand_gemini,
                    "third_party_tokens": grand_3p,
                    "member_count": len(member_rows),
                    "machine_count": len(machines),
                },
                "members": member_rows,
                "models": models,
                "price_tiers": price_tiers,
                "machines": machines,
            }

    def get_trends(
        self,
        range_key: str = "24h",
        app_type: str = "agy",
        account_label: str = "all",
        granularity: Optional[str] = None,
        start_ts: Optional[int] = None,
        end_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        s_ts, e_ts, start_date = self._range_bounds(range_key, start_ts, end_ts)
        span = max(0, e_ts - s_ts)
        gran = granularity or ("hour" if (range_key in ("5h", "24h") or (start_ts and span <= 4 * 86400)) else "day")

        clauses = ["l.created_at >= ?", "l.created_at <= ?"]
        params: List[Any] = [s_ts, e_ts]
        if app_type != "all":
            clauses.append("l.app_type = ?")
            params.append(app_type)
        if account_label != "all":
            clauses.append("l.account_label = ?")
            params.append(account_label)
        where_sql = " AND ".join(clauses)

        with self.connect() as conn:
            if gran == "hour":
                sql = f"""
                    SELECT
                        strftime('%Y-%m-%d %H:00', l.created_at, 'unixepoch', 'localtime') AS bucket,
                        l.member_id,
                        m.display_name,
                        COUNT(*) AS request_count,
                        SUM(l.real_total_tokens) AS real_total_tokens,
                        SUM(l.total_cost_usd) AS total_cost_usd
                    FROM request_logs l
                    JOIN members m ON m.id = l.member_id
                    WHERE {where_sql}
                    GROUP BY bucket, l.member_id
                    ORDER BY bucket ASC
                """
                rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
            else:
                rollup_sql, rollup_params = self._non_overlapping_rollup_cte(
                    app_type, account_label, start_date
                )
                sql = f"""
                    WITH combined AS (
                        SELECT
                            date(l.created_at, 'unixepoch', 'localtime') AS bucket,
                            l.member_id,
                            1 AS request_count,
                            l.real_total_tokens,
                            l.total_cost_usd
                        FROM request_logs l
                        WHERE {where_sql}
                        UNION ALL
                        SELECT
                            date AS bucket,
                            member_id,
                            request_count,
                            real_total_tokens,
                            total_cost_usd
                        FROM ({rollup_sql})
                    )
                    SELECT
                        c.bucket,
                        c.member_id,
                        m.display_name,
                        SUM(c.request_count) AS request_count,
                        SUM(c.real_total_tokens) AS real_total_tokens,
                        SUM(c.total_cost_usd) AS total_cost_usd
                    FROM combined c
                    JOIN members m ON m.id = c.member_id
                    GROUP BY c.bucket, c.member_id
                    ORDER BY c.bucket ASC
                """
                rows = [dict(r) for r in conn.execute(sql, params + rollup_params).fetchall()]

        buckets = sorted({r["bucket"] for r in rows})
        series_map: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            mid = r["member_id"]
            if mid not in series_map:
                series_map[mid] = {
                    "member_id": mid,
                    "display_name": r["display_name"],
                    "by_bucket": {},
                }
            series_map[mid]["by_bucket"][r["bucket"]] = {
                "requests": r["request_count"],
                "tokens": r["real_total_tokens"],
                "cost": round(r["total_cost_usd"], 4),
            }

        series = []
        for s in series_map.values():
            by_b = s.pop("by_bucket")
            s["tokens"] = [by_b.get(b, {}).get("tokens", 0) for b in buckets]
            s["requests"] = [by_b.get(b, {}).get("requests", 0) for b in buckets]
            s["total_tokens"] = sum(s["tokens"])
            series.append(s)
        series.sort(key=lambda x: x["total_tokens"], reverse=True)

        return {"range": range_key, "granularity": gran, "buckets": buckets, "series": series}

    def get_logs(
        self,
        range_key: str = "5h",
        app_type: str = "agy",
        account_label: str = "all",
        member_id: Optional[str] = None,
        machine_id: Optional[str] = None,
        model: Optional[str] = None,
        model_group: Optional[str] = None,
        start_ts: Optional[int] = None,
        end_ts: Optional[int] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        s_ts, e_ts, _ = self._range_bounds(range_key, start_ts, end_ts)
        clauses = ["l.created_at >= ?", "l.created_at <= ?"]
        params: List[Any] = [s_ts, e_ts]
        if app_type != "all":
            clauses.append("l.app_type = ?")
            params.append(app_type)
        if account_label != "all":
            clauses.append("l.account_label = ?")
            params.append(account_label)
        if member_id:
            clauses.append("l.member_id = ?")
            params.append(member_id)
        if machine_id:
            clauses.append("l.machine_id = ?")
            params.append(machine_id)
        if model:
            clauses.append("(l.model LIKE ? OR l.canonical_model LIKE ? OR l.display_model LIKE ?)")
            params.extend([f"%{model}%", f"%{model}%", f"%{model}%"])
        if model_group and model_group != "all":
            clauses.append("l.model_group = ?")
            params.append(model_group)

        where_sql = " AND ".join(clauses)
        offset = max(0, (page - 1) * page_size)

        with self.connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM request_logs l WHERE {where_sql}",
                params,
            ).fetchone()[0]

            items = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT
                        l.request_id, l.machine_id, l.member_id,
                        m.display_name AS member_name,
                        l.account_label, l.app_type, l.model,
                        l.canonical_model, l.display_model, l.price_tier, l.model_group,
                        l.input_tokens, l.output_tokens, l.cache_read_tokens,
                        l.cache_creation_tokens, l.real_total_tokens,
                        l.total_cost_usd, l.latency_ms, l.first_token_ms,
                        l.session_id, l.created_at, l.data_source
                    FROM request_logs l
                    JOIN members m ON m.id = l.member_id
                    WHERE {where_sql}
                    ORDER BY l.created_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    params + [page_size, offset],
                ).fetchall()
            ]
        return {"total": total, "page": page, "page_size": page_size, "items": items}
