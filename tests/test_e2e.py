"""End-to-end tests for TraceTogether collector + authorized-fleet reconciliation server."""

from __future__ import annotations

import gzip
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "collector"))
sys.path.insert(0, str(ROOT / "server"))

from fastapi.testclient import TestClient  # noqa: E402

import app as server_app  # noqa: E402
from ccsw_reader import (  # noqa: E402
    default_cc_switch_db_path,
    discover_agy_transcripts,
    parse_agy_transcript,
    read_cc_switch_db,
)
from db import TraceDB  # noqa: E402
from model_catalog import estimate_cost_usd, resolve_model_spec  # noqa: E402


def test_fuzzy_model_normalization_on_all_real_db_models() -> None:
    import sqlite3
    from urllib.parse import quote

    db_path = default_cc_switch_db_path()
    conn = sqlite3.connect(f"file:{quote(str(db_path.resolve()), safe='/:')}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            """
            SELECT model, COALESCE(request_model, '') AS rm, COUNT(*),
                   SUM(input_tokens), SUM(output_tokens), SUM(cache_read_tokens), SUM(cache_creation_tokens),
                   ROUND(SUM(CAST(total_cost_usd AS REAL)), 2)
            FROM proxy_request_logs
            WHERE app_type = 'agy'
            GROUP BY model, COALESCE(request_model, '')
            """
        ).fetchall()
    finally:
        conn.close()

    by_canonical = {}
    unmatched = []
    for raw_m, req_m, cnt, inp, out, cr, cc, old_cost in rows:
        spec = resolve_model_spec(raw_m, req_m)
        if spec.price_tier == "未匹配":
            unmatched.append((raw_m, req_m, cnt))
        new_cost = estimate_cost_usd(spec, inp or 0, out or 0, cr or 0, cc or 0)
        entry = by_canonical.setdefault(
            (spec.canonical_model, spec.display_name, spec.price_tier, spec.model_group),
            {"variants": set(), "reqs": 0, "tokens": 0, "old_cost": 0.0, "new_cost": 0.0},
        )
        entry["variants"].add(raw_m)
        entry["reqs"] += cnt
        entry["tokens"] += (inp or 0) + (out or 0) + (cr or 0) + (cc or 0)
        entry["old_cost"] += old_cost or 0.0
        entry["new_cost"] += new_cost

    assert not unmatched, f"Unmatched models found: {unmatched}"
    # Verify key fuzzy mappings explicitly
    assert resolve_model_spec("orchestrator-carbon", "Orchestrator (Carbon)").canonical_model == "gemini-4-carbon"
    assert resolve_model_spec("orchestrator-argon", "Orchestrator (Argon)").canonical_model == "gemini-4-argon"
    assert resolve_model_spec("gemini-pro-orchestrator-neon").canonical_model == "gemini-4-neon"
    assert resolve_model_spec("gemini-4-hydrogen-orchestrator", "Gemini 4 Hydrogen (Orchestrator)").canonical_model == "gemini-4-hydrogen"
    assert resolve_model_spec("gemini-flash-worker-agy").canonical_model == "gemini-4-hydrogen"
    assert resolve_model_spec("gemini-3.8-flash-tiered").canonical_model == "gemini-3.8-flash"
    assert resolve_model_spec("gemini-3.8-flash-n").canonical_model == "gemini-3.8-flash"
    assert resolve_model_spec("claude-opus-5.5-high").canonical_model == "claude-opus-5-5"
    assert resolve_model_spec("claude-opus-4.6-thinking").canonical_model == "claude-opus-4-6"

    print(f"[OK] All {len(rows)} raw model variants in real DB cleanly collapsed into {len(by_canonical)} canonical models (0 unmatched):")
    for (cm, disp, tier, grp), info in sorted(by_canonical.items(), key=lambda kv: kv[1]["new_cost"], reverse=True):
        print(
            f"  - {disp:<28} | {tier:<28} | {len(info['variants']):>2} variants | "
            f"{info['reqs']:>6} reqs | {info['tokens']/1e6:>7.1f}M tok | "
            f"CCSW=${info['old_cost']:>7.2f} -> Unified=${info['new_cost']:>7.2f}"
        )


def test_real_local_cc_switch_db_and_native_parser() -> None:
    db_path = default_cc_switch_db_path()
    assert db_path.is_file(), f"Expected local DB at {db_path}"

    logs, rollups, max_ts, max_rowid = read_cc_switch_db(
        db_path=db_path,
        app_types=("agy",),
        since_created_at=0,
        since_rowid=0,
        include_rollups=True,
        limit=200,
    )
    assert len(logs) == 200
    assert len(rollups) > 0
    assert max_ts > 0 and max_rowid > 0
    assert all(r.app_type == "agy" and r.request_id.startswith("agy:") for r in logs)

    transcripts = discover_agy_transcripts()
    assert len(transcripts) > 0
    parsed_total = 0
    resolved_models = set()
    for sid, path in transcripts[:5]:
        recs = parse_agy_transcript(sid, path)
        parsed_total += len(recs)
        for rec in recs:
            assert rec.request_id.startswith(f"agy:{sid}:")
            if rec.model != "unknown":
                resolved_models.add(rec.model)
    assert parsed_total > 0 and len(resolved_models) > 0
    print(
        f"[OK] Real DB sample={len(logs)}, rollups={len(rollups)}, "
        f"native_parsed={parsed_total}, resolved_models={sorted(resolved_models)[:5]}"
    )


def test_authorized_fleet_reconciliation_and_sneaky_drop_detection() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_db = Path(tmp) / "test.db"
        server_app.db = TraceDB(tmp_db)
        server_app.INGEST_TOKEN = "secret-test-token"
        server_app.ADMIN_TOKEN = ""

        client = TestClient(server_app.app)

        assert client.get("/api/health").status_code == 200
        assert "TraceTogether" in client.get("/").text
        assert client.post("/api/ingest/sync", json={"machine_id": "m1"}).status_code == 401

        now = int(time.time())

        # Two authorized machines under the same family group account ("family-ultra")
        # Machine A used Gemini 3 hours ago; neither machine touched 3P in the last 2 hours!
        payload_a = {
            "member_name": "我自己",
            "machine_id": "macbook-owner",
            "hostname": "Owners-MacBook",
            "os_platform": "Darwin 24.0",
            "account_label": "family-ultra",
            "source_mode": "cc-switch.db+agy_native",
            "agent_version": "0.1.0",
            "request_logs": [
                {
                    "request_id": "agy:sess-a:1",
                    "app_type": "agy",
                    "provider_id": "_agy_session",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 5000,
                    "output_tokens": 1200,
                    "cache_read_tokens": 40000,
                    "cache_creation_tokens": 0,
                    "total_cost_usd": 0.05,
                    "latency_ms": 3200,
                    "first_token_ms": 800,
                    "status_code": 200,
                    "session_id": "sess-a",
                    "created_at": now - 3 * 3600,
                    "data_source": "agy_session",
                }
            ],
            "daily_rollups": [
                {
                    "date": "2026-10-01",
                    "app_type": "agy",
                    "provider_id": "_agy_session",
                    "model": "gemini-3.8-flash-high",
                    "request_model": "",
                    "pricing_model": "",
                    "request_count": 10,
                    "success_count": 10,
                    "input_tokens": 10000,
                    "output_tokens": 2000,
                    "cache_read_tokens": 50000,
                    "cache_creation_tokens": 0,
                    "total_cost_usd": 0.12,
                    "avg_latency_ms": 1500,
                }
            ],
        }
        payload_b = {
            "member_name": "合租室友",
            "machine_id": "pc-roommate",
            "hostname": "ROOMMATE-PC",
            "os_platform": "Windows 11",
            "account_label": "family-ultra",
            "source_mode": "cc-switch.db",
            "agent_version": "0.1.0",
            "request_logs": [],
            "daily_rollups": [],
        }

        gz_a = gzip.compress(json.dumps(payload_a).encode("utf-8"))
        for _ in range(2):  # verify idempotency
            r = client.post(
                "/api/ingest/sync",
                content=gz_a,
                headers={
                    "X-Ingest-Token": "secret-test-token",
                    "Content-Encoding": "gzip",
                    "Content-Type": "application/json",
                },
            )
            assert r.status_code == 200
            assert r.json()["logs_upserted"] == 1

        r = client.post(
            "/api/ingest/sync",
            json=payload_b,
            headers={"X-Ingest-Token": "secret-test-token"},
        )
        assert r.status_code == 200

        # Check dual-window overview & fleet health
        ov = client.get("/api/dashboard/overview?range=5h&account_label=family-ultra").json()
        assert ov["fleet_health"]["all_fresh"] is True
        assert ov["fleet_health"]["total_machines"] == 2
        assert ov["windows"]["5h"]["gemini_requests"] == 1
        assert ov["windows"]["5h"]["gemini_tokens"] == 46200
        assert ov["windows"]["5h"]["third_party_requests"] == 0

        # Check range=all merges non-overlapping rollup cleanly
        ov_all = client.get("/api/dashboard/overview?range=all&account_label=family-ultra").json()
        assert ov_all["summary"]["total_requests"] == 11
        assert ov_all["summary"]["real_total_tokens"] == 46200 + 62000

        # Manual quota checkpoints (purely user-entered, zero Google calls):
        # Case 1: Gemini 5h dropped 100% -> 85% across [now-4h, now-2h] where Machine A DID use Gemini -> normal!
        assert client.post(
            "/api/checkpoints",
            json={
                "account_label": "family-ultra",
                "bucket": "gemini_5h",
                "remaining_pct": 100,
                "observed_at": now - 4 * 3600,
                "note": "开始前",
            },
        ).status_code == 200
        assert client.post(
            "/api/checkpoints",
            json={
                "account_label": "family-ultra",
                "bucket": "gemini_5h",
                "remaining_pct": 85,
                "observed_at": now - 2 * 3600,
                "note": "我自己用完后",
            },
        ).status_code == 200

        # Case 2: 3P 5h dropped 100% -> 55% across [now-2h, now-60s] where ZERO authorized machines used 3P -> SUSPECTED UNAUTHORIZED!
        assert client.post(
            "/api/checkpoints",
            json={
                "account_label": "family-ultra",
                "bucket": "third_party_5h",
                "remaining_pct": 100,
                "observed_at": now - 2 * 3600,
                "note": "两小时前满额",
            },
        ).status_code == 200
        assert client.post(
            "/api/checkpoints",
            json={
                "account_label": "family-ultra",
                "bucket": "third_party_5h",
                "remaining_pct": 55,
                "observed_at": now - 60,
                "note": "突然掉了45%",
            },
        ).status_code == 200

        recon = client.get("/api/reconciliation?account_label=family-ultra").json()
        assert recon["suspected_count"] == 1
        by_bucket = {iv["bucket"]: iv for iv in recon["intervals"]}
        assert by_bucket["gemini_5h"]["verdict"] == "normal"
        assert by_bucket["gemini_5h"]["our_requests"] == 1
        assert by_bucket["third_party_5h"]["verdict"] == "suspected_unauthorized"
        assert by_bucket["third_party_5h"]["dropped_pct"] == 45.0
        assert by_bucket["third_party_5h"]["our_requests"] == 0
        assert by_bucket["third_party_5h"]["stale_machines"] == []

        # Custom time range query
        custom_logs = client.get(
            f"/api/dashboard/logs?start_ts={now - 4 * 3600}&end_ts={now - 2 * 3600}&model_group=gemini"
        ).json()
        assert custom_logs["total"] == 1

        print("[OK] Authorized-fleet dual windows, fleet freshness, and zero-usage quota-drop detection all passed!")


def test_concurrency_security_and_collector_stability() -> None:
    from concurrent.futures import ThreadPoolExecutor

    import agent as collector_agent

    # 1. Verify deterministic rollup hash and stable machine_id pinning
    h1 = collector_agent.deterministic_hash([{"a": 1, "b": 2}])
    h2 = collector_agent.deterministic_hash([{"b": 2, "a": 1}])
    assert h1 == h2 and len(h1) == 64

    st = {}
    mid1 = collector_agent.resolve_stable_machine_id("", st)
    st["machine_id"] = mid1
    mid2 = collector_agent.resolve_stable_machine_id("", st)
    assert mid1 == mid2

    with tempfile.TemporaryDirectory() as tmp:
        tmp_db = Path(tmp) / "stress.db"
        server_app.db = TraceDB(tmp_db)
        server_app.INGEST_TOKEN = "stress-token"
        server_app.ADMIN_TOKEN = ""
        client = TestClient(server_app.app)

        # 2. XSS / invalid machine_id rejected
        r = client.post(
            "/api/ingest/sync",
            json={"machine_id": "bad'machine<script>", "member_name": "evil"},
            headers={"X-Ingest-Token": "stress-token"},
        )
        assert r.status_code == 400

        # 3. Oversized batch (>5000 logs) rejected with 413
        r = client.post(
            "/api/ingest/sync",
            json={"machine_id": "m-big", "request_logs": [{"request_id": f"r{i}"} for i in range(5001)]},
            headers={"X-Ingest-Token": "stress-token"},
        )
        assert r.status_code == 413

        # 4. Concurrent multi-thread SQLite read/write stress test (8 workers, overlapping request_ids)
        now = int(time.time())

        def worker(idx: int) -> None:
            logs = [
                {
                    "request_id": f"agy:stress-sess:{j}",
                    "app_type": "agy",
                    "model": "gemini-4-hydrogen-orchestrator" if j % 2 == 0 else "orchestrator-argon",
                    "input_tokens": 1000,
                    "output_tokens": 200,
                    "cache_read_tokens": 5000,
                    "created_at": now - j * 10,
                }
                for j in range(50)
            ]
            # Deliberately send duplicate batches from 2 workers per machine to test race-free UPSERT
            machine = f"node-{idx % 4}"
            server_app.db.ingest_sync(
                {
                    "member_name": f"member-{idx % 2}",
                    "machine_id": machine,
                    "account_label": "stress-acct",
                    "request_logs": logs,
                    "daily_rollups": [],
                }
            )
            ov = server_app.db.get_overview(range_key="24h", account_label="stress-acct")
            assert ov["summary"]["total_requests"] >= 50

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))

        # 4 distinct machines * 50 unique request_ids = EXACTLY 200 rows (zero duplicates!)
        final_ov = server_app.db.get_overview(range_key="24h", account_label="stress-acct")
        assert final_ov["summary"]["total_requests"] == 200, f"Expected 200, got {final_ov['summary']['total_requests']}"
        assert final_ov["summary"]["machine_count"] == 4
        print("[OK] Concurrent 8-thread SQLite stress test (200 exact deduplicated rows), 413/400 guards, and stable collector IDs passed!")


def test_member_email_defaults_and_client_zip_packaging() -> None:
    import zipfile

    import agent as collector_agent

    sys.path.insert(0, str(ROOT / "scripts"))
    from build_client_zip import build_client_zip

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        tmp_db = tmp_path / "email_test.db"
        server_app.db = TraceDB(tmp_db)
        server_app.INGEST_TOKEN = "zip-test-token"
        server_app.ADMIN_TOKEN = ""
        client = TestClient(server_app.app)

        # 1. Test member_email persistence & update across syncs
        r1 = client.post(
            "/api/ingest/sync",
            json={
                "member_name": "小明",
                "member_email": "xiaoming@gmail.com",
                "machine_id": "win11-xiaoming",
                "hostname": "XIAOMING-PC",
                "os_platform": "Windows 11",
                "account_label": "family-ultra",
                "request_logs": [],
                "daily_rollups": [],
            },
            headers={"X-Ingest-Token": "zip-test-token"},
        )
        assert r1.status_code == 200

        ov = client.get("/api/dashboard/overview?range=7d&account_label=family-ultra").json()
        assert len(ov["members"]) == 1
        assert ov["members"][0]["display_name"] == "小明"
        assert ov["members"][0]["notes"] == "xiaoming@gmail.com"
        assert ov["machines"][0]["member_email"] == "xiaoming@gmail.com"

        # Re-running setup on the same machine_id with updated email/nickname updates cleanly
        r2 = client.post(
            "/api/ingest/sync",
            json={
                "member_name": "小明Pro",
                "member_email": "xm.ultra@gmail.com",
                "machine_id": "win11-xiaoming",
                "account_label": "family-ultra",
                "request_logs": [],
                "daily_rollups": [],
            },
            headers={"X-Ingest-Token": "zip-test-token"},
        )
        assert r2.status_code == 200
        ov2 = client.get("/api/dashboard/overview?range=7d&account_label=family-ultra").json()
        assert ov2["members"][0]["display_name"] == "小明Pro"
        assert ov2["members"][0]["notes"] == "xm.ultra@gmail.com"

        # 2. Test build_client_zip produces a valid, self-contained cross-platform archive
        zip_out = tmp_path / "TraceTogether-Client.zip"
        build_client_zip(
            out_path=zip_out,
            server="https://example.workers.dev/",
            token="preconfigured-secret",
            account="family-ultra",
            detail_days=7,
        )
        assert zip_out.is_file()

        extract_dir = tmp_path / "extracted"
        with zipfile.ZipFile(zip_out, "r") as zf:
            names = set(zf.namelist())
            expected = {
                "TraceTogether-Client/agent.py",
                "TraceTogether-Client/ccsw_reader.py",
                "TraceTogether-Client/service_installer.py",
                "TraceTogether-Client/setup_gui.py",
                "TraceTogether-Client/双击安装-Mac.command",
                "TraceTogether-Client/双击安装-Windows.bat",
                "TraceTogether-Client/INSTALL_FOR_AI.md",
                "TraceTogether-Client/README-安装说明.txt",
                "TraceTogether-Client/defaults.json",
            }
            assert expected.issubset(names), f"Missing files in zip: {expected - names}"

            # Check Mac launcher has executable permission bit preserved
            mac_info = zf.getinfo("TraceTogether-Client/双击安装-Mac.command")
            assert ((mac_info.external_attr >> 16) & 0o111) != 0

            # Check Windows .bat uses CRLF line endings
            win_raw = zf.read("TraceTogether-Client/双击安装-Windows.bat")
            assert b"\r\n" in win_raw and b"setup_gui.py" in win_raw

            zf.extractall(extract_dir)

        bundled = collector_agent.load_bundled_defaults(extract_dir / "TraceTogether-Client")
        assert bundled["server"] == "https://example.workers.dev"
        assert bundled["token"] == "preconfigured-secret"
        assert bundled["account"] == "family-ultra"

        # Ensure repo collector/defaults.json remained clean (no leaked token!)
        repo_defaults = collector_agent.load_bundled_defaults(ROOT / "collector")
        assert repo_defaults.get("token", "") == ""
        assert repo_defaults.get("server", "") == ""
        print("[OK] Member email display, re-binding, and cross-platform Client ZIP builder verified!")


if __name__ == "__main__":
    test_fuzzy_model_normalization_on_all_real_db_models()
    test_real_local_cc_switch_db_and_native_parser()
    test_authorized_fleet_reconciliation_and_sneaky_drop_detection()
    test_concurrency_security_and_collector_stability()
    test_member_email_defaults_and_client_zip_packaging()
    print("ALL E2E TESTS PASSED")
