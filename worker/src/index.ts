/**
 * TraceTogether Cloudflare Worker + D1 (SQLite) + Static Assets.
 *
 * Implements the exact same API contract as server/app.py so both the
 * minimalist dashboard UI and collector/agent.py work seamlessly without changes.
 */

import { CANONICAL_CATALOG, estimateCostUsd, resolveModelSpec } from "./model_catalog";
import { INDEX_HTML } from "./ui_html";

function getIndexHtml(): Promise<string> {
  return Promise.resolve(INDEX_HTML);
}

export interface Env {
  DB: D1Database;
  ASSETS?: Fetcher;
  TRACETOGETHER_INGEST_TOKEN?: string;
  TRACETOGETHER_ADMIN_TOKEN?: string;
  TZ_OFFSET_MINUTES?: string;
  RETAIN_DETAIL_DAYS?: string;
  MIN_RECORD_TS?: string;
}

const MAX_COMPRESSED_BYTES = 5 * 1024 * 1024;
const MAX_DECOMPRESSED_BYTES = 25 * 1024 * 1024;
const MAX_LOGS_PER_BATCH = 5000;
const MAX_ROLLUPS_PER_BATCH = 5000;
const SAFE_MACHINE_ID_RE = /^[A-Za-z0-9._:@-]{1,128}$/;

const BUCKET_TO_MODEL_GROUP: Record<string, string> = {
  gemini_5h: "gemini",
  gemini_weekly: "gemini",
  third_party_5h: "claude_gpt_3p",
  third_party_weekly: "claude_gpt_3p",
};

function jsonRes(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });
}

function constantTimeEq(a: string, b: string): boolean {
  const ea = new TextEncoder().encode(a);
  const eb = new TextEncoder().encode(b);
  if (ea.length !== eb.length) return false;
  let diff = 0;
  for (let i = 0; i < ea.length; i++) diff |= ea[i] ^ eb[i];
  return diff === 0;
}

function checkIngestAuth(req: Request, env: Env): Response | null {
  const expected = env.TRACETOGETHER_INGEST_TOKEN || "dev-ingest-token";
  if (!expected) return null;
  const got = req.headers.get("x-ingest-token") || "";
  if (!got || !constantTimeEq(got, expected)) {
    return jsonRes({ detail: "Invalid X-Ingest-Token" }, 401);
  }
  return null;
}

function checkAdminAuth(req: Request, env: Env): Response | null {
  const expected = env.TRACETOGETHER_ADMIN_TOKEN || "";
  if (!expected) return null;
  const got = req.headers.get("x-admin-token") || "";
  if (!got || !constantTimeEq(got, expected)) {
    return jsonRes({ detail: "Invalid X-Admin-Token" }, 401);
  }
  return null;
}

function slugifyMemberId(name: string): string {
  const cleaned = name
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9\u4e00-\u9fff_-]+/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-|-$/g, "");
  return cleaned || `member-${Math.floor(Date.now() / 1000)}`;
}

function tzOffsetSeconds(env: Env): number {
  const mins = Number(env.TZ_OFFSET_MINUTES ?? "480");
  return Number.isFinite(mins) ? Math.trunc(mins) * 60 : 480 * 60;
}

function dateExpr(col: string, offsetSec: number): string {
  const sign = offsetSec >= 0 ? "+" : "";
  return `date(${col} ${sign}${offsetSec}, 'unixepoch')`;
}

function hourExpr(col: string, offsetSec: number): string {
  const sign = offsetSec >= 0 ? "+" : "";
  return `strftime('%Y-%m-%d %H:00', ${col} ${sign}${offsetSec}, 'unixepoch')`;
}

function rangeBounds(
  rangeKey: string,
  offsetSec: number,
  startTsParam: string | null,
  endTsParam: string | null
): { sTs: number; eTs: number; startDate: string | null } {
  const now = Math.floor(Date.now() / 1000);
  if (startTsParam || endTsParam) {
    return {
      sTs: startTsParam ? Number(startTsParam) : 0,
      eTs: endTsParam ? Number(endTsParam) : now,
      startDate: null,
    };
  }
  if (rangeKey === "5h") return { sTs: now - 5 * 3600, eTs: now, startDate: null };
  if (rangeKey === "24h") return { sTs: now - 24 * 3600, eTs: now, startDate: null };
  if (rangeKey === "7d") return { sTs: now - 7 * 86400, eTs: now, startDate: null };
  if (rangeKey === "30d") {
    const s = now - 30 * 86400;
    const d = new Date((s + offsetSec) * 1000).toISOString().slice(0, 10);
    return { sTs: s, eTs: now, startDate: d };
  }
  return { sTs: 0, eTs: now, startDate: "1970-01-01" };
}

async function readBoundedBody(req: Request): Promise<{ ok: true; text: string } | { ok: false; res: Response }> {
  const raw = new Uint8Array(await req.arrayBuffer());
  if (raw.byteLength > MAX_COMPRESSED_BYTES) {
    return { ok: false, res: jsonRes({ detail: "Request payload too large" }, 413) };
  }
  const encoding = (req.headers.get("content-encoding") || "").toLowerCase();
  if (encoding === "gzip") {
    try {
      const ds = new DecompressionStream("gzip");
      const stream = new Blob([raw]).stream().pipeThrough(ds);
      const reader = stream.getReader();
      const chunks: Uint8Array[] = [];
      let total = 0;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        total += value.byteLength;
        if (total > MAX_DECOMPRESSED_BYTES) {
          await reader.cancel();
          return { ok: false, res: jsonRes({ detail: "Decompressed payload exceeds limit" }, 413) };
        }
        chunks.push(value);
      }
      const merged = new Uint8Array(total);
      let pos = 0;
      for (const c of chunks) {
        merged.set(c, pos);
        pos += c.byteLength;
      }
      return { ok: true, text: new TextDecoder().decode(merged) };
    } catch (err) {
      return { ok: false, res: jsonRes({ detail: `Invalid gzip payload: ${String(err)}` }, 400) };
    }
  }
  if (raw.byteLength > MAX_DECOMPRESSED_BYTES) {
    return { ok: false, res: jsonRes({ detail: "Request payload too large" }, 413) };
  }
  return { ok: true, text: new TextDecoder().decode(raw) };
}

async function ensureMember(
  db: D1Database,
  memberName: string,
  accountLabel: string,
  memberEmail = ""
): Promise<string> {
  const name = memberName.trim() || "unknown";
  const acct = accountLabel.trim() || "default";
  const email = memberEmail.trim().slice(0, 160);
  const slug = slugifyMemberId(name);
  const existing = await db
    .prepare("SELECT id, account_label, notes FROM members WHERE lower(display_name) = lower(?) OR id = ? LIMIT 1")
    .bind(name, slug)
    .first<{ id: string; account_label: string; notes: string }>();
  const now = Math.floor(Date.now() / 1000);
  if (existing) {
    const newAcct =
      acct !== "default" && (!existing.account_label || existing.account_label === "default")
        ? acct
        : existing.account_label;
    const newNotes = email || existing.notes || "";
    if (newAcct !== existing.account_label || newNotes !== (existing.notes || "")) {
      await db
        .prepare("UPDATE members SET account_label = ?, notes = ?, updated_at = ? WHERE id = ?")
        .bind(newAcct, newNotes, now, existing.id)
        .run();
    }
    return existing.id;
  }
  await db
    .prepare(
      "INSERT INTO members (id, display_name, account_label, notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)"
    )
    .bind(slug, name, acct, email, now, now)
    .run();
  return slug;
}

async function handleIngestSync(req: Request, env: Env): Promise<Response> {
  const authErr = checkIngestAuth(req, env);
  if (authErr) return authErr;

  const bodyRes = await readBoundedBody(req);
  if (!bodyRes.ok) return bodyRes.res;

  let payload: Record<string, unknown>;
  try {
    payload = JSON.parse(bodyRes.text);
  } catch (err) {
    return jsonRes({ detail: `Invalid JSON: ${String(err)}` }, 400);
  }
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return jsonRes({ detail: "Payload must be a JSON object" }, 400);
  }

  const machineId = String(payload.machine_id ?? "").trim();
  if (!machineId || !SAFE_MACHINE_ID_RE.test(machineId)) {
    return jsonRes({ detail: "Valid machine_id is required" }, 400);
  }

  const requestLogs = Array.isArray(payload.request_logs) ? payload.request_logs : [];
  const dailyRollups = Array.isArray(payload.daily_rollups) ? payload.daily_rollups : [];
  if (requestLogs.length > MAX_LOGS_PER_BATCH || dailyRollups.length > MAX_ROLLUPS_PER_BATCH) {
    return jsonRes({ detail: "Batch too large" }, 413);
  }

  const now = Math.floor(Date.now() / 1000);
  const memberName = String(payload.member_name ?? "").trim() || machineId;
  const memberEmail = String(payload.member_email ?? "").trim().slice(0, 160);
  let accountLabel = String(payload.account_label ?? "").trim() || "default";
  const hostname = String(payload.hostname ?? "").trim();
  const osPlatform = String(payload.os_platform ?? "").trim();
  const sourceMode = String(payload.source_mode ?? "").trim();
  const agentVersion = String(payload.agent_version ?? "").trim();

  const existingMachine = await env.DB.prepare(
    "SELECT member_id, account_label FROM machines WHERE machine_id = ?"
  )
    .bind(machineId)
    .first<{ member_id: string; account_label: string }>();

  let memberId: string;
  if (existingMachine) {
    memberId = existingMachine.member_id;
    if (accountLabel === "default" && existingMachine.account_label) {
      accountLabel = existingMachine.account_label;
    }
    if (memberEmail) {
      await env.DB.prepare(
        "UPDATE members SET notes = ?, display_name = CASE WHEN ? != '' AND ? != ? THEN ? ELSE display_name END, updated_at = ? WHERE id = ?"
      )
        .bind(memberEmail, memberName, memberName, machineId, memberName, now, memberId)
        .run();
    }
  } else {
    memberId = await ensureMember(env.DB, memberName, accountLabel, memberEmail);
  }

  const stmts: D1PreparedStatement[] = [];
  stmts.push(
    env.DB.prepare(
      `INSERT INTO machines (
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
        last_sync_logs = excluded.last_sync_logs`
    ).bind(
      machineId,
      memberId,
      hostname,
      osPlatform,
      accountLabel,
      sourceMode,
      agentVersion,
      now,
      requestLogs.length
    )
  );

  const logInsert = env.DB.prepare(
    `INSERT INTO request_logs (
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
      ingested_at = excluded.ingested_at`
  );

  const minRecordTs = Math.max(0, Number(env.MIN_RECORD_TS || "0") || 0);
  const minRollupDate =
    minRecordTs > 0
      ? new Date((minRecordTs + tzOffsetSeconds(env)) * 1000).toISOString().slice(0, 10)
      : "";

  let logsUpserted = 0;
  const touchedHours = new Set<number>();
  for (const r of requestLogs as Record<string, unknown>[]) {
    const reqId = String(r.request_id ?? "").trim();
    if (!reqId) continue;
    const createdAt = Number(r.created_at || now);
    if (minRecordTs > 0 && createdAt < minRecordTs) continue;
    touchedHours.add(Math.floor(createdAt / 3600) * 3600);
    const inp = Math.max(0, Number(r.input_tokens || 0));
    const out = Math.max(0, Number(r.output_tokens || 0));
    const cr = Math.max(0, Number(r.cache_read_tokens || 0));
    const cc = Math.max(0, Number(r.cache_creation_tokens || 0));
    const realTotal = inp + out + cr + cc;
    const model = String(r.model || "unknown");
    const reqModel = r.request_model != null ? String(r.request_model) : null;
    const spec = resolveModelSpec(model, reqModel);
    const cost =
      spec.input_per_m > 0
        ? estimateCostUsd(spec, inp, out, cr, cc)
        : Number(r.total_cost_usd || 0);
    stmts.push(
      logInsert.bind(
        machineId,
        reqId,
        memberId,
        accountLabel,
        String(r.app_type || "agy"),
        String(r.provider_id || ""),
        model,
        reqModel,
        spec.canonical_model,
        spec.display_name,
        spec.price_tier,
        spec.model_group,
        inp,
        out,
        cr,
        cc,
        realTotal,
        cost,
        Math.max(0, Number(r.latency_ms || 0)),
        r.first_token_ms != null ? Number(r.first_token_ms) : null,
        Number(r.status_code || 200),
        r.session_id != null ? String(r.session_id) : null,
        Number(r.created_at || now),
        String(r.data_source || "agy_session"),
        now
      )
    );
    logsUpserted++;
  }

  const rollupInsert = env.DB.prepare(
    `INSERT INTO daily_rollups (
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
      updated_at = excluded.updated_at`
  );

  let rollupsUpserted = 0;
  for (const r of dailyRollups as Record<string, unknown>[]) {
    const dateStr = String(r.date ?? "").trim();
    if (!dateStr) continue;
    if (minRollupDate && dateStr < minRollupDate) continue;
    const inp = Math.max(0, Number(r.input_tokens || 0));
    const out = Math.max(0, Number(r.output_tokens || 0));
    const cr = Math.max(0, Number(r.cache_read_tokens || 0));
    const cc = Math.max(0, Number(r.cache_creation_tokens || 0));
    const realTotal = inp + out + cr + cc;
    const model = String(r.model || "unknown");
    const reqModel = String(r.request_model || "");
    const spec = resolveModelSpec(model, reqModel);
    const cost =
      spec.input_per_m > 0
        ? estimateCostUsd(spec, inp, out, cr, cc)
        : Number(r.total_cost_usd || 0);
    stmts.push(
      rollupInsert.bind(
        machineId,
        dateStr,
        String(r.app_type || "agy"),
        String(r.provider_id || ""),
        model,
        reqModel,
        String(r.pricing_model || ""),
        memberId,
        accountLabel,
        spec.canonical_model,
        spec.display_name,
        spec.price_tier,
        spec.model_group,
        Math.max(0, Number(r.request_count || 0)),
        Math.max(0, Number(r.success_count || 0)),
        inp,
        out,
        cr,
        cc,
        realTotal,
        cost,
        Math.max(0, Number(r.avg_latency_ms || 0)),
        now
      )
    );
    rollupsUpserted++;
  }

  // Execute D1 batches in safe 200-statement chunks
  const CHUNK = 200;
  for (let i = 0; i < stmts.length; i += CHUNK) {
    await env.DB.batch(stmts.slice(i, i + CHUNK));
  }

  // Incrementally keep hourly_stats in sync for touched hour buckets
  if (touchedHours.size > 0) {
    await ensureHourlyStatsReady(env.DB);
    await refreshHourlyBuckets(env.DB, Array.from(touchedHours));
  }

  return jsonRes({
    member_id: memberId,
    machine_id: machineId,
    account_label: accountLabel,
    logs_upserted: logsUpserted,
    rollups_upserted: rollupsUpserted,
  });
}

function buildRollupCte(
  appType: string,
  accountLabel: string,
  startDate: string | null,
  offsetSec: number
): { sql: string; params: unknown[] } {
  if (!startDate) {
    return {
      sql: `SELECT NULL AS member_id, NULL AS machine_id, NULL AS model,
            NULL AS canonical_model, NULL AS display_model, NULL AS price_tier, NULL AS model_group,
            0 AS request_count, 0 AS input_tokens, 0 AS output_tokens, 0 AS cache_read_tokens,
            0 AS cache_creation_tokens, 0 AS real_total_tokens, 0.0 AS total_cost_usd, '' AS date WHERE 1=0`,
      params: [],
    };
  }
  const dClauses = ["1=1"];
  const rClauses = ["r.date >= ?"];
  const dParams: unknown[] = [];
  const rParams: unknown[] = [startDate];
  if (appType !== "all") {
    dClauses.push("d.app_type = ?");
    dParams.push(appType);
    rClauses.push("r.app_type = ?");
    rParams.push(appType);
  }
  if (accountLabel !== "all") {
    dClauses.push("d.account_label = ?");
    dParams.push(accountLabel);
    rClauses.push("r.account_label = ?");
    rParams.push(accountLabel);
  }
  return {
    sql: `SELECT
        r.member_id, r.machine_id, r.model,
        r.canonical_model, r.display_model, r.price_tier, r.model_group,
        r.request_count, r.input_tokens, r.output_tokens,
        r.cache_read_tokens, r.cache_creation_tokens,
        r.real_total_tokens, r.total_cost_usd, r.date
      FROM daily_rollups r
      LEFT JOIN (
        SELECT d.machine_id, d.app_type,
               MIN(${dateExpr("d.created_at", offsetSec)}) AS min_detail_date
        FROM request_logs d
        WHERE ${dClauses.join(" AND ")}
        GROUP BY d.machine_id, d.app_type
      ) b ON b.machine_id = r.machine_id AND b.app_type = r.app_type
      WHERE ${rClauses.join(" AND ")}
        AND (b.min_detail_date IS NULL OR r.date < b.min_detail_date)`,
    params: [...dParams, ...rParams],
  };
}

// 3-tier response cache (Isolate RAM -> Edge Cache -> D1 response_cache) + hourly_stats pre-aggregation
// Keeps D1 rowsRead < 2% of Cloudflare free tier (5M/day) even across multiple PoPs & open tabs.
const MEM_CACHE = new Map<string, { body: string; status: number; expiresAt: number }>();
let ROLLUP_EXISTENCE_CACHE: { hasRows: boolean; expiresAt: number } | null = null;
let AUX_TABLES_READY = false;
let HOURLY_STATS_READY = false;

async function ensureAuxTables(db: D1Database): Promise<void> {
  if (AUX_TABLES_READY) return;
  await db.batch([
    db.prepare(
      `CREATE TABLE IF NOT EXISTS hourly_stats (
        hour_ts INTEGER NOT NULL,
        app_type TEXT NOT NULL,
        account_label TEXT NOT NULL,
        member_id TEXT NOT NULL,
        canonical_model TEXT NOT NULL,
        display_model TEXT NOT NULL,
        price_tier TEXT NOT NULL,
        model_group TEXT NOT NULL,
        request_count INTEGER NOT NULL DEFAULT 0,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        cache_read_tokens INTEGER NOT NULL DEFAULT 0,
        cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
        real_total_tokens INTEGER NOT NULL DEFAULT 0,
        total_cost_usd REAL NOT NULL DEFAULT 0.0,
        last_active_at INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (hour_ts, app_type, account_label, member_id, canonical_model)
      )`
    ),
    db.prepare("CREATE INDEX IF NOT EXISTS idx_hourly_app_hour ON hourly_stats(app_type, hour_ts)"),
    db.prepare(
      `CREATE TABLE IF NOT EXISTS response_cache (
        cache_key TEXT PRIMARY KEY,
        payload TEXT NOT NULL,
        expires_at INTEGER NOT NULL
      )`
    ),
  ]);
  AUX_TABLES_READY = true;
}

async function rebuildAllHourlyStats(db: D1Database): Promise<void> {
  await ensureAuxTables(db);
  await db.batch([
    db.prepare("DELETE FROM hourly_stats"),
    db.prepare(
      `INSERT INTO hourly_stats (
        hour_ts, app_type, account_label, member_id, canonical_model,
        display_model, price_tier, model_group,
        request_count, input_tokens, output_tokens, cache_read_tokens,
        cache_creation_tokens, real_total_tokens, total_cost_usd, last_active_at
      )
      SELECT (created_at / 3600) * 3600 AS hour_ts,
             app_type, account_label, member_id, canonical_model,
             MAX(display_model), MAX(price_tier), MAX(model_group),
             COUNT(*),
             COALESCE(SUM(input_tokens), 0),
             COALESCE(SUM(output_tokens), 0),
             COALESCE(SUM(cache_read_tokens), 0),
             COALESCE(SUM(cache_creation_tokens), 0),
             COALESCE(SUM(real_total_tokens), 0),
             COALESCE(SUM(total_cost_usd), 0.0),
             MAX(created_at)
      FROM request_logs
      GROUP BY 1, 2, 3, 4, 5`
    ),
  ]);
  HOURLY_STATS_READY = true;
}

async function ensureHourlyStatsReady(db: D1Database): Promise<void> {
  if (HOURLY_STATS_READY) return;
  await ensureAuxTables(db);
  const hasH = await db.prepare("SELECT 1 AS ok FROM hourly_stats LIMIT 1").first<{ ok: number }>();
  if (hasH) {
    HOURLY_STATS_READY = true;
    return;
  }
  const hasLogs = await db.prepare("SELECT 1 AS ok FROM request_logs LIMIT 1").first<{ ok: number }>();
  if (hasLogs) {
    await rebuildAllHourlyStats(db);
  } else {
    HOURLY_STATS_READY = true;
  }
}

async function refreshHourlyBuckets(db: D1Database, hourBuckets: number[]): Promise<void> {
  if (!hourBuckets.length) return;
  const stmts: D1PreparedStatement[] = [];
  for (const h of hourBuckets) {
    stmts.push(db.prepare("DELETE FROM hourly_stats WHERE hour_ts = ?").bind(h));
    stmts.push(
      db
        .prepare(
          `INSERT INTO hourly_stats (
            hour_ts, app_type, account_label, member_id, canonical_model,
            display_model, price_tier, model_group,
            request_count, input_tokens, output_tokens, cache_read_tokens,
            cache_creation_tokens, real_total_tokens, total_cost_usd, last_active_at
          )
          SELECT ? AS hour_ts,
                 app_type, account_label, member_id, canonical_model,
                 MAX(display_model), MAX(price_tier), MAX(model_group),
                 COUNT(*),
                 COALESCE(SUM(input_tokens), 0),
                 COALESCE(SUM(output_tokens), 0),
                 COALESCE(SUM(cache_read_tokens), 0),
                 COALESCE(SUM(cache_creation_tokens), 0),
                 COALESCE(SUM(real_total_tokens), 0),
                 COALESCE(SUM(total_cost_usd), 0.0),
                 MAX(created_at)
          FROM request_logs
          WHERE created_at >= ? AND created_at < ?
          GROUP BY app_type, account_label, member_id, canonical_model`
        )
        .bind(h, h, h + 3600)
    );
  }
  const CHUNK = 50;
  for (let i = 0; i < stmts.length; i += CHUNK) {
    await db.batch(stmts.slice(i, i + CHUNK));
  }
}

async function clearResponseCache(db?: D1Database): Promise<void> {
  MEM_CACHE.clear();
  ROLLUP_EXISTENCE_CACHE = null;
  if (db) {
    try {
      await ensureAuxTables(db);
      await db.prepare("DELETE FROM response_cache").run();
    } catch {
      // Ignore cache clear failure
    }
  }
}

async function hasDailyRollups(db: D1Database): Promise<boolean> {
  const now = Date.now();
  if (ROLLUP_EXISTENCE_CACHE && ROLLUP_EXISTENCE_CACHE.expiresAt > now) {
    return ROLLUP_EXISTENCE_CACHE.hasRows;
  }
  const row = await db.prepare("SELECT 1 AS ok FROM daily_rollups LIMIT 1").first<{ ok: number }>();
  const hasRows = Boolean(row);
  ROLLUP_EXISTENCE_CACHE = { hasRows, expiresAt: now + 300_000 };
  return hasRows;
}

async function cachedJsonGet(
  request: Request,
  env: Env,
  ttlSec: number,
  compute: () => Promise<Response>
): Promise<Response> {
  const url = new URL(request.url);
  const bypass = url.searchParams.get("nocache") === "1" || Boolean(env.TRACETOGETHER_ADMIN_TOKEN);
  url.searchParams.delete("nocache");
  const cacheKey = url.pathname + url.search;
  const nowMs = Date.now();
  const nowSec = Math.floor(nowMs / 1000);
  const memTtlMs = Math.min(ttlSec, 120) * 1000;

  if (!bypass) {
    // Tier 1: Isolate RAM (0 D1 reads)
    const hit = MEM_CACHE.get(cacheKey);
    if (hit && hit.expiresAt > nowMs) {
      return new Response(hit.body, {
        status: hit.status,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": `public, max-age=${Math.min(120, ttlSec)}, s-maxage=${ttlSec}`,
          "X-TT-Cache": "HIT-MEM",
        },
      });
    }
    // Tier 2: Cloudflare Edge Cache (0 D1 reads)
    try {
      const edgeCache = (caches as unknown as { default?: Cache }).default;
      if (edgeCache) {
        const edgeHit = await edgeCache.match(new Request(url.toString(), { method: "GET" }));
        if (edgeHit) {
          const text = await edgeHit.text();
          MEM_CACHE.set(cacheKey, { body: text, status: edgeHit.status, expiresAt: nowMs + memTtlMs });
          return new Response(text, {
            status: edgeHit.status,
            headers: {
              "Content-Type": "application/json; charset=utf-8",
              "Cache-Control": `public, max-age=${Math.min(120, ttlSec)}, s-maxage=${ttlSec}`,
              "X-TT-Cache": "HIT-EDGE",
            },
          });
        }
      }
    } catch {
      // Ignore edge cache errors
    }
    // Tier 3: Global D1 response_cache (1 D1 rowRead across all Cloudflare PoPs!)
    try {
      await ensureAuxTables(env.DB);
      const row = await env.DB.prepare(
        "SELECT payload, expires_at FROM response_cache WHERE cache_key = ?"
      )
        .bind(cacheKey)
        .first<{ payload: string; expires_at: number }>();
      if (row && row.expires_at > nowSec) {
        MEM_CACHE.set(cacheKey, { body: row.payload, status: 200, expiresAt: nowMs + memTtlMs });
        return new Response(row.payload, {
          status: 200,
          headers: {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": `public, max-age=${Math.min(120, ttlSec)}, s-maxage=${ttlSec}`,
            "X-TT-Cache": "HIT-D1",
          },
        });
      }
    } catch {
      // Ignore D1 cache lookup errors
    }
  }

  const res = await compute();
  if (res.status === 200) {
    const body = await res.text();
    if (!bypass) {
      if (MEM_CACHE.size > 120) MEM_CACHE.clear();
      MEM_CACHE.set(cacheKey, { body, status: 200, expiresAt: nowMs + memTtlMs });
      try {
        const edgeCache = (caches as unknown as { default?: Cache }).default;
        if (edgeCache) {
          await edgeCache.put(
            new Request(url.toString(), { method: "GET" }),
            new Response(body, {
              status: 200,
              headers: {
                "Content-Type": "application/json; charset=utf-8",
                "Cache-Control": `public, max-age=${Math.min(120, ttlSec)}, s-maxage=${ttlSec}`,
              },
            })
          );
        }
      } catch {
        // Ignore edge cache put errors
      }
      try {
        await ensureAuxTables(env.DB);
        await env.DB.prepare(
          `INSERT INTO response_cache (cache_key, payload, expires_at)
           VALUES (?, ?, ?)
           ON CONFLICT(cache_key) DO UPDATE SET
             payload = excluded.payload,
             expires_at = excluded.expires_at`
        )
          .bind(cacheKey, body, nowSec + ttlSec)
          .run();
      } catch {
        // Ignore D1 cache write errors
      }
    }
    return new Response(body, {
      status: 200,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": bypass ? "no-store" : `public, max-age=${Math.min(120, ttlSec)}, s-maxage=${ttlSec}`,
        "X-TT-Cache": bypass ? "BYPASS" : "MISS",
      },
    });
  }
  return res;
}

async function windowSnapshots(
  db: D1Database,
  appType: string,
  accountLabel: string
): Promise<{ w5: Record<string, unknown>; w7: Record<string, unknown> }> {
  await ensureHourlyStatsReady(db);
  const now = Math.floor(Date.now() / 1000);
  const since5h = Math.floor((now - 5 * 3600) / 3600) * 3600;
  const since7d = Math.floor((now - 7 * 24 * 3600) / 3600) * 3600;
  const clauses = ["hour_ts >= ?"];
  const params: unknown[] = [since7d];
  if (appType !== "all") {
    clauses.push("app_type = ?");
    params.push(appType);
  }
  if (accountLabel !== "all") {
    clauses.push("account_label = ?");
    params.push(accountLabel);
  }
  const row = await db
    .prepare(
      `SELECT
        COALESCE(SUM(CASE WHEN hour_ts >= ? THEN request_count ELSE 0 END), 0) AS r5_total_requests,
        COALESCE(SUM(CASE WHEN hour_ts >= ? THEN real_total_tokens ELSE 0 END), 0) AS r5_real_total_tokens,
        COALESCE(SUM(CASE WHEN hour_ts >= ? THEN total_cost_usd ELSE 0.0 END), 0.0) AS r5_total_cost_usd,
        COALESCE(SUM(CASE WHEN hour_ts >= ? AND model_group = 'gemini' THEN request_count ELSE 0 END), 0) AS r5_gemini_requests,
        COALESCE(SUM(CASE WHEN hour_ts >= ? AND model_group = 'gemini' THEN real_total_tokens ELSE 0 END), 0) AS r5_gemini_tokens,
        COALESCE(SUM(CASE WHEN hour_ts >= ? AND model_group = 'claude_gpt_3p' THEN request_count ELSE 0 END), 0) AS r5_third_party_requests,
        COALESCE(SUM(CASE WHEN hour_ts >= ? AND model_group = 'claude_gpt_3p' THEN real_total_tokens ELSE 0 END), 0) AS r5_third_party_tokens,
        MAX(CASE WHEN hour_ts >= ? THEN last_active_at ELSE NULL END) AS r5_last_active_at,
        COALESCE(SUM(request_count), 0) AS r7_total_requests,
        COALESCE(SUM(real_total_tokens), 0) AS r7_real_total_tokens,
        COALESCE(SUM(total_cost_usd), 0.0) AS r7_total_cost_usd,
        COALESCE(SUM(CASE WHEN model_group = 'gemini' THEN request_count ELSE 0 END), 0) AS r7_gemini_requests,
        COALESCE(SUM(CASE WHEN model_group = 'gemini' THEN real_total_tokens ELSE 0 END), 0) AS r7_gemini_tokens,
        COALESCE(SUM(CASE WHEN model_group = 'claude_gpt_3p' THEN request_count ELSE 0 END), 0) AS r7_third_party_requests,
        COALESCE(SUM(CASE WHEN model_group = 'claude_gpt_3p' THEN real_total_tokens ELSE 0 END), 0) AS r7_third_party_tokens,
        MAX(last_active_at) AS r7_last_active_at
      FROM hourly_stats WHERE ${clauses.join(" AND ")}`
    )
    .bind(since5h, since5h, since5h, since5h, since5h, since5h, since5h, since5h, ...params)
    .first<Record<string, number | null>>();
  return {
    w5: {
      hours: 5,
      total_requests: Number(row?.r5_total_requests || 0),
      real_total_tokens: Number(row?.r5_real_total_tokens || 0),
      total_cost_usd: Math.round(Number(row?.r5_total_cost_usd || 0) * 10000) / 10000,
      gemini_requests: Number(row?.r5_gemini_requests || 0),
      gemini_tokens: Number(row?.r5_gemini_tokens || 0),
      third_party_requests: Number(row?.r5_third_party_requests || 0),
      third_party_tokens: Number(row?.r5_third_party_tokens || 0),
      last_active_at: row?.r5_last_active_at ?? null,
    },
    w7: {
      hours: 168,
      total_requests: Number(row?.r7_total_requests || 0),
      real_total_tokens: Number(row?.r7_real_total_tokens || 0),
      total_cost_usd: Math.round(Number(row?.r7_total_cost_usd || 0) * 10000) / 10000,
      gemini_requests: Number(row?.r7_gemini_requests || 0),
      gemini_tokens: Number(row?.r7_gemini_tokens || 0),
      third_party_requests: Number(row?.r7_third_party_requests || 0),
      third_party_tokens: Number(row?.r7_third_party_tokens || 0),
      last_active_at: row?.r7_last_active_at ?? null,
    },
  };
}

async function handleOverview(url: URL, env: Env): Promise<Response> {
  const offsetSec = tzOffsetSeconds(env);
  const rangeKey = url.searchParams.get("range") || "7d";
  const appType = url.searchParams.get("app_type") || "agy";
  const accountLabel = url.searchParams.get("account_label") || "all";
  const startParam = url.searchParams.get("start_ts");
  const endParam = url.searchParams.get("end_ts");
  const { sTs, eTs, startDate } = rangeBounds(rangeKey, offsetSec, startParam, endParam);
  const [hasRollups] = await Promise.all([hasDailyRollups(env.DB), ensureHourlyStatsReady(env.DB)]);
  const useHourly = !startParam && !endParam && !hasRollups;
  const rollup = hasRollups
    ? buildRollupCte(appType, accountLabel, startDate, offsetSec)
    : null;

  const sHour = sTs > 0 ? Math.floor(sTs / 3600) * 3600 : 0;
  const eHour = Math.floor(eTs / 3600) * 3600;
  const detailClauses = useHourly ? ["hour_ts >= ?", "hour_ts <= ?"] : ["created_at >= ?", "created_at <= ?"];
  const detailParams: unknown[] = useHourly ? [sHour, eHour] : [sTs, eTs];
  if (appType !== "all") {
    detailClauses.push("app_type = ?");
    detailParams.push(appType);
  }
  if (accountLabel !== "all") {
    detailClauses.push("account_label = ?");
    detailParams.push(accountLabel);
  }
  const detailWhere = detailClauses.join(" AND ");

  const memberWhere =
    accountLabel === "all"
      ? ""
      : "WHERE m.account_label = ? OR EXISTS (SELECT 1 FROM machines mc WHERE mc.member_id = m.id AND mc.account_label = ?) OR EXISTS (SELECT 1 FROM combined c2 WHERE c2.member_id = m.id)";
  const memberExtra = accountLabel === "all" ? [] : [accountLabel, accountLabel];

  const memberCombinedSql = useHourly
    ? `SELECT member_id, model_group, request_count,
              input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
              real_total_tokens, total_cost_usd, last_active_at AS created_at
       FROM hourly_stats WHERE ${detailWhere}`
    : rollup
    ? `SELECT member_id, model_group, 1 AS request_count,
              input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
              real_total_tokens, total_cost_usd, created_at
       FROM request_logs WHERE ${detailWhere}
       UNION ALL
       SELECT member_id, model_group, request_count,
              input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
              real_total_tokens, total_cost_usd, CAST(strftime('%s', date) AS INTEGER) AS created_at
       FROM (${rollup.sql})`
    : `SELECT member_id, model_group, 1 AS request_count,
              input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
              real_total_tokens, total_cost_usd, created_at
       FROM request_logs WHERE ${detailWhere}`;
  const memberBind =
    !useHourly && rollup ? [...detailParams, ...rollup.params, ...memberExtra] : [...detailParams, ...memberExtra];

  const modelCombinedSql = useHourly
    ? `SELECT canonical_model AS model, canonical_model, display_model, price_tier, model_group,
              request_count, real_total_tokens, total_cost_usd
       FROM hourly_stats WHERE ${detailWhere}`
    : rollup
    ? `SELECT model, canonical_model, display_model, price_tier, model_group,
              1 AS request_count, real_total_tokens, total_cost_usd
       FROM request_logs WHERE ${detailWhere}
       UNION ALL
       SELECT model, canonical_model, display_model, price_tier, model_group,
              request_count, real_total_tokens, total_cost_usd
       FROM (${rollup.sql})`
    : `SELECT model, canonical_model, display_model, price_tier, model_group,
              1 AS request_count, real_total_tokens, total_cost_usd
       FROM request_logs WHERE ${detailWhere}`;
  const modelBind = !useHourly && rollup ? [...detailParams, ...rollup.params] : [...detailParams];

  const knownApps = ["agy", "claude", "codex", "gemini", "opencode"];

  const [{ w5, w7 }, membersRes, modelsRes, machinesRes, appsRes, acctsRes] =
    await Promise.all([
      windowSnapshots(env.DB, appType, accountLabel),
      env.DB.prepare(
        `WITH combined AS (
          ${memberCombinedSql}
        )
        SELECT m.id AS member_id, m.display_name, m.account_label, m.notes,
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
        ${memberWhere}
        GROUP BY m.id
        ORDER BY real_total_tokens DESC, m.display_name ASC`
      )
        .bind(...memberBind)
        .all<Record<string, unknown>>(),
      env.DB.prepare(
        `WITH combined AS (
          ${modelCombinedSql}
        )
        SELECT canonical_model AS model, display_model, price_tier, model_group,
               SUM(request_count) AS request_count,
               SUM(real_total_tokens) AS real_total_tokens,
               ROUND(SUM(total_cost_usd), 4) AS total_cost_usd,
               GROUP_CONCAT(DISTINCT model) AS raw_variants
        FROM combined
        GROUP BY canonical_model, display_model, price_tier, model_group
        ORDER BY total_cost_usd DESC, real_total_tokens DESC`
      )
        .bind(...modelBind)
        .all<Record<string, unknown>>(),
      env.DB.prepare(
        `SELECT mc.*, mb.display_name AS member_name, mb.notes AS member_email
         FROM machines mc JOIN members mb ON mb.id = mc.member_id
         ${accountLabel === "all" ? "" : "WHERE mc.account_label = ?"}
         ORDER BY mc.last_seen_at DESC`
      )
        .bind(...(accountLabel === "all" ? [] : [accountLabel]))
        .all<Record<string, unknown>>(),
      env.DB.prepare(
        knownApps
          .map(() => "SELECT ? AS app_type WHERE EXISTS (SELECT 1 FROM request_logs WHERE app_type = ? LIMIT 1)")
          .join(" UNION ALL ")
      )
        .bind(...knownApps.flatMap((a) => [a, a]))
        .all<{ app_type: string }>(),
      env.DB.prepare(
        `SELECT DISTINCT account_label FROM machines WHERE account_label != ''
         UNION SELECT DISTINCT account_label FROM members WHERE account_label != ''
         UNION SELECT DISTINCT account_label FROM quota_checkpoints WHERE account_label != ''
         ORDER BY 1`
      ).all<{ account_label: string }>(),
    ]);

  const allModels = modelsRes.results || [];
  const tierMap = new Map<
    string,
    { price_tier: string; model_group: string; request_count: number; real_total_tokens: number; total_cost_usd: number }
  >();
  for (const m of allModels) {
    const pt = String(m.price_tier || "");
    const mg = String(m.model_group || "");
    const key = `${pt}||${mg}`;
    const cur = tierMap.get(key) || {
      price_tier: pt,
      model_group: mg,
      request_count: 0,
      real_total_tokens: 0,
      total_cost_usd: 0,
    };
    cur.request_count += Number(m.request_count || 0);
    cur.real_total_tokens += Number(m.real_total_tokens || 0);
    cur.total_cost_usd += Number(m.total_cost_usd || 0);
    tierMap.set(key, cur);
  }
  const priceTiers = Array.from(tierMap.values())
    .map((t) => ({ ...t, total_cost_usd: Math.round(t.total_cost_usd * 10000) / 10000 }))
    .sort((a, b) => b.total_cost_usd - a.total_cost_usd || b.real_total_tokens - a.real_total_tokens);

  const members = membersRes.results || [];
  const grandTokens = members.reduce((a, r) => a + Number(r.real_total_tokens || 0), 0);
  const grandRequests = members.reduce((a, r) => a + Number(r.total_requests || 0), 0);
  const grandCost = members.reduce((a, r) => a + Number(r.total_cost_usd || 0), 0);
  const grandGemini = members.reduce((a, r) => a + Number(r.gemini_tokens || 0), 0);
  const grand3p = members.reduce((a, r) => a + Number(r.third_party_tokens || 0), 0);

  for (const m of members) {
    m.share_pct =
      grandTokens > 0 ? Math.round((Number(m.real_total_tokens || 0) / grandTokens) * 10000) / 100 : 0;
  }

  const now = Math.floor(Date.now() / 1000);
  const machines = machinesRes.results || [];
  let freshCount = 0;
  for (const mac of machines) {
    const age = Math.max(0, now - Number(mac.last_seen_at || 0));
    mac.sync_age_seconds = age;
    mac.is_fresh = age <= 600;
    if (mac.is_fresh) freshCount++;
  }

  const appsAvail = (appsRes.results || []).map((r) => r.app_type);
  const acctsAvail = (acctsRes.results || []).map((r) => r.account_label);

  return jsonRes({
    range: rangeKey,
    start_ts: sTs,
    end_ts: eTs,
    app_type: appType,
    account_label: accountLabel,
    apps_available: appsAvail.length ? appsAvail : ["agy"],
    accounts_available: acctsAvail.length ? acctsAvail : ["default"],
    windows: { "5h": w5, "7d": w7 },
    fleet_health: {
      total_machines: machines.length,
      fresh_machines: freshCount,
      stale_machines: machines.length - freshCount,
      all_fresh: machines.length > 0 && freshCount === machines.length,
    },
    summary: {
      total_requests: grandRequests,
      real_total_tokens: grandTokens,
      total_cost_usd: Math.round(grandCost * 10000) / 10000,
      gemini_tokens: grandGemini,
      third_party_tokens: grand3p,
      member_count: members.length,
      machine_count: machines.length,
    },
    members,
    models: allModels.slice(0, 20),
    price_tiers: priceTiers,
    machines,
  });
}

async function handleTrends(url: URL, env: Env): Promise<Response> {
  const offsetSec = tzOffsetSeconds(env);
  const rangeKey = url.searchParams.get("range") || "7d";
  const appType = url.searchParams.get("app_type") || "agy";
  const accountLabel = url.searchParams.get("account_label") || "all";
  const startParam = url.searchParams.get("start_ts");
  const endParam = url.searchParams.get("end_ts");
  const { sTs, eTs, startDate } = rangeBounds(rangeKey, offsetSec, startParam, endParam);
  const gran =
    url.searchParams.get("granularity") ||
    (rangeKey === "5h" || rangeKey === "24h" || (startParam && eTs - sTs <= 4 * 86400)
      ? "hour"
      : "day");

  const clauses = ["l.created_at >= ?", "l.created_at <= ?"];
  const params: unknown[] = [sTs, eTs];
  if (appType !== "all") {
    clauses.push("l.app_type = ?");
    params.push(appType);
  }
  if (accountLabel !== "all") {
    clauses.push("l.account_label = ?");
    params.push(accountLabel);
  }
  const whereSql = clauses.join(" AND ");

  const [hasRollups] = await Promise.all([hasDailyRollups(env.DB), ensureHourlyStatsReady(env.DB)]);
  const useHourly = !startParam && !endParam && !hasRollups;

  let rows: Record<string, unknown>[] = [];
  if (useHourly) {
    const sHour = sTs > 0 ? Math.floor(sTs / 3600) * 3600 : 0;
    const eHour = Math.floor(eTs / 3600) * 3600;
    const hClauses = ["h.hour_ts >= ?", "h.hour_ts <= ?"];
    const hParams: unknown[] = [sHour, eHour];
    if (appType !== "all") {
      hClauses.push("h.app_type = ?");
      hParams.push(appType);
    }
    if (accountLabel !== "all") {
      hClauses.push("h.account_label = ?");
      hParams.push(accountLabel);
    }
    const bucketExpr = gran === "hour" ? hourExpr("h.hour_ts", offsetSec) : dateExpr("h.hour_ts", offsetSec);
    const res = await env.DB.prepare(
      `SELECT ${bucketExpr} AS bucket,
              h.member_id, m.display_name,
              SUM(h.request_count) AS request_count,
              SUM(h.real_total_tokens) AS real_total_tokens,
              SUM(h.total_cost_usd) AS total_cost_usd
       FROM hourly_stats h JOIN members m ON m.id = h.member_id
       WHERE ${hClauses.join(" AND ")}
       GROUP BY bucket, h.member_id
       ORDER BY bucket ASC`
    )
      .bind(...hParams)
      .all<Record<string, unknown>>();
    rows = res.results || [];
  } else if (gran === "hour") {
    const res = await env.DB.prepare(
      `SELECT ${hourExpr("l.created_at", offsetSec)} AS bucket,
              l.member_id, m.display_name,
              COUNT(*) AS request_count,
              SUM(l.real_total_tokens) AS real_total_tokens,
              SUM(l.total_cost_usd) AS total_cost_usd
       FROM request_logs l JOIN members m ON m.id = l.member_id
       WHERE ${whereSql}
       GROUP BY bucket, l.member_id
       ORDER BY bucket ASC`
    )
      .bind(...params)
      .all<Record<string, unknown>>();
    rows = res.results || [];
  } else {
    if (hasRollups) {
      const rollup = buildRollupCte(appType, accountLabel, startDate, offsetSec);
      const res = await env.DB.prepare(
        `WITH combined AS (
          SELECT ${dateExpr("l.created_at", offsetSec)} AS bucket,
                 l.member_id, 1 AS request_count, l.real_total_tokens, l.total_cost_usd
          FROM request_logs l WHERE ${whereSql}
          UNION ALL
          SELECT date AS bucket, member_id, request_count, real_total_tokens, total_cost_usd
          FROM (${rollup.sql})
        )
        SELECT c.bucket, c.member_id, m.display_name,
               SUM(c.request_count) AS request_count,
               SUM(c.real_total_tokens) AS real_total_tokens,
               SUM(c.total_cost_usd) AS total_cost_usd
        FROM combined c JOIN members m ON m.id = c.member_id
        GROUP BY c.bucket, c.member_id
        ORDER BY c.bucket ASC`
      )
        .bind(...params, ...rollup.params)
        .all<Record<string, unknown>>();
      rows = res.results || [];
    } else {
      const res = await env.DB.prepare(
        `SELECT ${dateExpr("l.created_at", offsetSec)} AS bucket,
                l.member_id, m.display_name,
                COUNT(*) AS request_count,
                SUM(l.real_total_tokens) AS real_total_tokens,
                SUM(l.total_cost_usd) AS total_cost_usd
         FROM request_logs l JOIN members m ON m.id = l.member_id
         WHERE ${whereSql}
         GROUP BY bucket, l.member_id
         ORDER BY bucket ASC`
      )
        .bind(...params)
        .all<Record<string, unknown>>();
      rows = res.results || [];
    }
  }

  const buckets = Array.from(new Set(rows.map((r) => String(r.bucket)))).sort();
  const seriesMap = new Map<
    string,
    { member_id: string; display_name: string; byBucket: Map<string, { req: number; tok: number }> }
  >();
  for (const r of rows) {
    const mid = String(r.member_id);
    let entry = seriesMap.get(mid);
    if (!entry) {
      entry = { member_id: mid, display_name: String(r.display_name), byBucket: new Map() };
      seriesMap.set(mid, entry);
    }
    entry.byBucket.set(String(r.bucket), {
      req: Number(r.request_count || 0),
      tok: Number(r.real_total_tokens || 0),
    });
  }

  const series = Array.from(seriesMap.values())
    .map((s) => {
      const tokens = buckets.map((b) => s.byBucket.get(b)?.tok ?? 0);
      const requests = buckets.map((b) => s.byBucket.get(b)?.req ?? 0);
      return {
        member_id: s.member_id,
        display_name: s.display_name,
        tokens,
        requests,
        total_tokens: tokens.reduce((a, b) => a + b, 0),
      };
    })
    .sort((a, b) => b.total_tokens - a.total_tokens);

  return jsonRes({ range: rangeKey, granularity: gran, buckets, series });
}

function median(vals: number[]): number {
  const sorted = [...vals].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 === 0 ? (sorted[mid - 1] + sorted[mid]) / 2 : sorted[mid];
}

async function handleReconciliation(url: URL, env: Env): Promise<Response> {
  const accountLabel = url.searchParams.get("account_label") || "all";
  const cpsRes =
    accountLabel !== "all"
      ? await env.DB.prepare(
          "SELECT * FROM quota_checkpoints WHERE account_label = ? ORDER BY account_label ASC, bucket ASC, observed_at ASC, id ASC"
        )
          .bind(accountLabel)
          .all<Record<string, unknown>>()
      : await env.DB.prepare(
          "SELECT * FROM quota_checkpoints ORDER BY account_label ASC, bucket ASC, observed_at ASC, id ASC"
        ).all<Record<string, unknown>>();

  const cps = cpsRes.results || [];
  const grouped = new Map<string, Record<string, unknown>[]>();
  for (const cp of cps) {
    const key = `${cp.account_label}\u0000${cp.bucket}`;
    const arr = grouped.get(key) || [];
    arr.push(cp);
    grouped.set(key, arr);
  }

  const intervals: Record<string, unknown>[] = [];
  const costRatios: Record<string, number[]> = {};
  const tokenRatios: Record<string, number[]> = {};

  for (const items of grouped.values()) {
    for (let i = 1; i < items.length; i++) {
      const prev = items[i - 1];
      const curr = items[i];
      const t1 = Number(prev.observed_at);
      const t2 = Number(curr.observed_at);
      if (t2 <= t1) continue;
      const acct = String(curr.account_label);
      const bucket = String(curr.bucket);
      const mgroup = BUCKET_TO_MODEL_GROUP[bucket] || "other";
      const droppedPct = Math.round((Number(prev.remaining_pct) - Number(curr.remaining_pct)) * 100) / 100;
      const isReset = droppedPct < 0;

      const acctClause = acct === "all" ? "" : "AND l.account_label = ?";
      const qParams: unknown[] = acct === "all" ? [t1, t2, mgroup] : [t1, t2, mgroup, acct];

      const [agg, byMemberRes, macRes] = await Promise.all([
        env.DB.prepare(
          `SELECT COUNT(*) AS req_count,
                  COALESCE(SUM(l.real_total_tokens), 0) AS real_tokens,
                  COALESCE(SUM(l.total_cost_usd), 0.0) AS cost_usd
           FROM request_logs l
           WHERE l.app_type = 'agy' AND l.created_at >= ? AND l.created_at <= ? AND l.model_group = ? ${acctClause}`
        )
          .bind(...qParams)
          .first<{ req_count: number; real_tokens: number; cost_usd: number }>(),
        env.DB.prepare(
          `SELECT m.display_name, COUNT(*) AS req_count,
                  COALESCE(SUM(l.real_total_tokens), 0) AS real_tokens,
                  ROUND(COALESCE(SUM(l.total_cost_usd), 0.0), 4) AS cost_usd
           FROM request_logs l JOIN members m ON m.id = l.member_id
           WHERE l.app_type = 'agy' AND l.created_at >= ? AND l.created_at <= ? AND l.model_group = ? ${acctClause}
           GROUP BY l.member_id ORDER BY cost_usd DESC, real_tokens DESC`
        )
          .bind(...qParams)
          .all<Record<string, unknown>>(),
        env.DB.prepare("SELECT machine_id, last_seen_at FROM machines WHERE account_label = ?")
          .bind(acct)
          .all<{ machine_id: string; last_seen_at: number }>(),
      ]);

      const ourReqs = Number(agg?.req_count || 0);
      const ourTokens = Number(agg?.real_tokens || 0);
      const ourCost = Math.round(Number(agg?.cost_usd || 0) * 10000) / 10000;
      const macs = macRes.results || [];
      const stale = macs.filter((m) => Number(m.last_seen_at) < t2).map((m) => m.machine_id);

      let tokensPerPct: number | null = null;
      let costPerPct: number | null = null;
      if (droppedPct > 0 && ourReqs > 0) {
        tokensPerPct = Math.round((ourTokens / droppedPct) * 10) / 10;
        (tokenRatios[bucket] ||= []).push(tokensPerPct);
        if (ourCost > 0) {
          costPerPct = Math.round((ourCost / droppedPct) * 10000) / 10000;
          (costRatios[bucket] ||= []).push(costPerPct);
        }
      }

      intervals.push({
        account_label: acct,
        bucket,
        model_group: mgroup,
        from_id: prev.id,
        to_id: curr.id,
        from_ts: t1,
        to_ts: t2,
        from_remaining_pct: prev.remaining_pct,
        to_remaining_pct: curr.remaining_pct,
        dropped_pct: droppedPct,
        is_reset: isReset,
        note: curr.note,
        our_requests: ourReqs,
        our_real_tokens: ourTokens,
        our_cost_usd: ourCost,
        our_by_member: byMemberRes.results || [],
        tokens_per_pct: tokensPerPct,
        cost_per_pct: costPerPct,
        total_machines: macs.length,
        stale_machines: stale,
      });
    }
  }

  const costMedians: Record<string, number> = {};
  for (const [b, vals] of Object.entries(costRatios)) {
    if (vals.length >= 2) costMedians[b] = median(vals);
  }
  const tokenMedians: Record<string, number> = {};
  for (const [b, vals] of Object.entries(tokenRatios)) {
    if (vals.length >= 2) tokenMedians[b] = median(vals);
  }

  for (const iv of intervals) {
    const dropped = Number(iv.dropped_pct);
    const reqs = Number(iv.our_requests);
    const stale = iv.stale_machines as string[];
    const bucket = String(iv.bucket);
    if (iv.is_reset) {
      iv.verdict = "reset";
      iv.verdict_label = "额度已重置";
    } else if (dropped === 0) {
      iv.verdict = "no_change";
      iv.verdict_label = "额度无变化";
    } else if (reqs === 0 && dropped >= 1.0) {
      if (stale.length > 0) {
        iv.verdict = "pending_sync";
        iv.verdict_label = `待确认：有 ${stale.length} 台授权机器尚未同步到此时间`;
      } else {
        iv.verdict = "suspected_unauthorized";
        iv.verdict_label = `高度疑似外部偷用：额度掉了 ${dropped}%，同期己方全部授权机器用量为 0`;
      }
    } else {
      const cMed = costMedians[bucket];
      const cpp = iv.cost_per_pct as number | null;
      const tMed = tokenMedians[bucket];
      const tpp = iv.tokens_per_pct as number | null;
      if (cMed && cpp !== null && dropped >= 5.0 && cpp < cMed * 0.35) {
        iv.verdict = "low_ratio_warning";
        iv.verdict_label = `价格加权消耗偏低：本次 $${cpp.toFixed(3)}/% 远低于历史中位 $${cMed.toFixed(3)}/%`;
      } else if (!cMed && tMed && tpp !== null && dropped >= 5.0 && tpp < tMed * 0.35) {
        iv.verdict = "low_ratio_warning";
        iv.verdict_label = "单位掉额对应的己方 Token 远低于历史中位数";
      } else {
        iv.verdict = "normal";
        iv.verdict_label = "与己方授权机器消耗吻合";
      }
    }
  }

  intervals.sort((a, b) => Number(b.to_ts) - Number(a.to_ts));
  return jsonRes({
    checkpoints: [...cps].reverse(),
    intervals,
    suspected_count: intervals.filter(
      (i) => i.verdict === "suspected_unauthorized" || i.verdict === "low_ratio_warning"
    ).length,
    bucket_medians_cost_per_pct: costMedians,
    bucket_medians_tokens_per_pct: tokenMedians,
  });
}

async function handleLogs(url: URL, env: Env): Promise<Response> {
  const offsetSec = tzOffsetSeconds(env);
  const rangeKey = url.searchParams.get("range") || "7d";
  const appType = url.searchParams.get("app_type") || "agy";
  const accountLabel = url.searchParams.get("account_label") || "all";
  const memberId = url.searchParams.get("member_id");
  const machineId = url.searchParams.get("machine_id");
  const model = url.searchParams.get("model");
  const modelGroup = url.searchParams.get("model_group");
  const page = Math.max(1, Number(url.searchParams.get("page") || "1"));
  const pageSize = Math.min(200, Math.max(1, Number(url.searchParams.get("page_size") || "50")));
  const { sTs, eTs } = rangeBounds(
    rangeKey,
    offsetSec,
    url.searchParams.get("start_ts"),
    url.searchParams.get("end_ts")
  );

  const clauses = ["l.created_at >= ?", "l.created_at <= ?"];
  const params: unknown[] = [sTs, eTs];
  if (appType !== "all") {
    clauses.push("l.app_type = ?");
    params.push(appType);
  }
  if (accountLabel !== "all") {
    clauses.push("l.account_label = ?");
    params.push(accountLabel);
  }
  if (memberId) {
    clauses.push("l.member_id = ?");
    params.push(memberId);
  }
  if (machineId) {
    clauses.push("l.machine_id = ?");
    params.push(machineId);
  }
  if (model) {
    clauses.push("(l.model LIKE ? OR l.canonical_model LIKE ? OR l.display_model LIKE ?)");
    const pat = `%${model}%`;
    params.push(pat, pat, pat);
  }
  if (modelGroup && modelGroup !== "all") {
    clauses.push("l.model_group = ?");
    params.push(modelGroup);
  }
  const whereSql = clauses.join(" AND ");
  const offset = (page - 1) * pageSize;

  // Fetch pageSize + 1 rows to avoid expensive full-table SELECT COUNT(*) scans in D1
  const itemsRes = await env.DB.prepare(
    `SELECT l.request_id, l.machine_id, l.member_id, m.display_name AS member_name,
            l.account_label, l.app_type, l.model, l.canonical_model, l.display_model,
            l.price_tier, l.model_group, l.input_tokens, l.output_tokens,
            l.cache_read_tokens, l.cache_creation_tokens, l.real_total_tokens,
            l.total_cost_usd, l.latency_ms, l.first_token_ms, l.session_id,
            l.created_at, l.data_source
     FROM request_logs l JOIN members m ON m.id = l.member_id
     WHERE ${whereSql}
     ORDER BY l.created_at DESC
     LIMIT ? OFFSET ?`
  )
    .bind(...params, pageSize + 1, offset)
    .all<Record<string, unknown>>();

  const rawItems = itemsRes.results || [];
  const hasMore = rawItems.length > pageSize;
  const items = hasMore ? rawItems.slice(0, pageSize) : rawItems;
  const total = hasMore ? offset + pageSize + 1 : offset + items.length;

  return jsonRes({
    total,
    has_more: hasMore,
    page,
    page_size: pageSize,
    items,
  });
}

async function rollupAndPruneOldLogs(env: Env): Promise<number> {
  const retainDays = Math.max(1, Number(env.RETAIN_DETAIL_DAYS ?? "14"));
  const offsetSec = tzOffsetSeconds(env);
  const nowSec = Math.floor(Date.now() / 1000);
  const localDayStart =
    Math.floor((nowSec + offsetSec) / 86400) * 86400 - offsetSec - (retainDays - 1) * 86400;

  const cntRow = await env.DB.prepare("SELECT COUNT(*) AS cnt FROM request_logs WHERE created_at < ?")
    .bind(localDayStart)
    .first<{ cnt: number }>();
  const cnt = Number(cntRow?.cnt || 0);
  if (!cnt) return 0;

  await env.DB.batch([
    env.DB.prepare(
      `INSERT INTO daily_rollups (
        machine_id, date, app_type, provider_id, model, request_model, pricing_model,
        member_id, account_label, canonical_model, display_model, price_tier, model_group,
        request_count, success_count, input_tokens, output_tokens, cache_read_tokens,
        cache_creation_tokens, real_total_tokens, total_cost_usd, avg_latency_ms, updated_at
      )
      SELECT l.machine_id, ${dateExpr("l.created_at", offsetSec)} AS d,
             l.app_type, l.provider_id, l.model, COALESCE(l.request_model, ''), '',
             l.member_id, l.account_label, l.canonical_model, l.display_model, l.price_tier, l.model_group,
             COUNT(*),
             SUM(CASE WHEN l.status_code >= 200 AND l.status_code < 300 THEN 1 ELSE 0 END),
             SUM(l.input_tokens), SUM(l.output_tokens), SUM(l.cache_read_tokens),
             SUM(l.cache_creation_tokens), SUM(l.real_total_tokens), SUM(l.total_cost_usd),
             CAST(AVG(l.latency_ms) AS INTEGER), ?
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
        updated_at = excluded.updated_at`
    ).bind(nowSec, localDayStart),
    env.DB.prepare("DELETE FROM request_logs WHERE created_at < ?").bind(localDayStart),
  ]);
  return cnt;
}

const UI_VERSION = "2026-12-02.1";

async function routeFetch(request: Request, env: Env): Promise<Response> {
  const url = new URL(request.url);
  const { pathname } = url;
  const method = request.method.toUpperCase();

  if (!pathname.startsWith("/api/")) {
    if (env.ASSETS) {
      return env.ASSETS.fetch(request);
    }
    if (pathname === "/" || pathname === "/index.html") {
      const html = await getIndexHtml();
      return new Response(html, {
        status: 200,
        headers: {
          "Content-Type": "text/html; charset=utf-8",
          "Cache-Control": "no-store, no-cache, must-revalidate",
        },
      });
    }
    return new Response("Not Found", { status: 404 });
  }

  if (pathname === "/api/health" && method === "GET") {
    return jsonRes({
      status: "ok",
      runtime: "cloudflare-workers-d1",
      admin_auth_required: Boolean(env.TRACETOGETHER_ADMIN_TOKEN),
      ui_version: UI_VERSION,
    });
  }

  if (pathname === "/api/ingest/sync" && method === "POST") {
    return handleIngestSync(request, env);
  }

  // Reject stale unrefreshed browser tabs (polling old 60s frontend) before touching D1
  if (
    method === "GET" &&
    (pathname.startsWith("/api/dashboard/") || pathname === "/api/reconciliation") &&
    request.headers.get("Referer") &&
    request.headers.get("X-TT-UI") !== "2"
  ) {
    return jsonRes(
      { detail: "面板已升级为低耗电新版本，请按 Cmd+R / F5 刷新页面自动获取最新版" },
      426
    );
  }

  // All other /api/* endpoints require optional admin token
  const adminErr = checkAdminAuth(request, env);
  if (adminErr) return adminErr;

  if (pathname === "/api/catalog" && method === "GET") {
    return cachedJsonGet(request, env, 3600, async () =>
      jsonRes({ models: Object.values(CANONICAL_CATALOG) })
    );
  }
  if (pathname === "/api/dashboard/overview" && method === "GET") {
    return cachedJsonGet(request, env, 300, () => handleOverview(url, env));
  }
  if (pathname === "/api/dashboard/trends" && method === "GET") {
    return cachedJsonGet(request, env, 300, () => handleTrends(url, env));
  }
  if (pathname === "/api/dashboard/logs" && method === "GET") {
    return cachedJsonGet(request, env, 300, () => handleLogs(url, env));
  }
  if (pathname === "/api/reconciliation" && method === "GET") {
    return cachedJsonGet(request, env, 300, () => handleReconciliation(url, env));
  }

  if (pathname === "/api/checkpoints" && method === "POST") {
    const body = (await request.json()) as Record<string, unknown>;
    const bucket = String(body.bucket ?? "");
    const pct = Number(body.remaining_pct);
    if (!BUCKET_TO_MODEL_GROUP[bucket] || !Number.isFinite(pct) || pct < 0 || pct > 100) {
      return jsonRes({ detail: "Invalid bucket or remaining_pct" }, 400);
    }
    const now = Math.floor(Date.now() / 1000);
    const obs = body.observed_at ? Number(body.observed_at) : now;
    const acct = String(body.account_label ?? "").trim() || "default";
    const note = String(body.note ?? "").trim().slice(0, 256);
    const res = await env.DB.prepare(
      "INSERT INTO quota_checkpoints (account_label, bucket, remaining_pct, observed_at, note, created_at) VALUES (?, ?, ?, ?, ?, ?) RETURNING *"
    )
      .bind(acct, bucket, Math.round(pct * 100) / 100, obs, note, now)
      .first<Record<string, unknown>>();
    await clearResponseCache(env.DB);
    return jsonRes(res || { ok: true });
  }

  const cpMatch = pathname.match(/^\/api\/checkpoints\/(\d+)$/);
  if (cpMatch && method === "DELETE") {
    const id = Number(cpMatch[1]);
    const r = await env.DB.prepare("DELETE FROM quota_checkpoints WHERE id = ?").bind(id).run();
    if (!r.meta.changes) return jsonRes({ detail: "Checkpoint not found" }, 404);
    await clearResponseCache(env.DB);
    return jsonRes({ deleted: true, id });
  }

  if (pathname === "/api/members" && method === "GET") {
    return cachedJsonGet(request, env, 300, async () => {
      const [mRes, macRes] = await Promise.all([
        env.DB.prepare("SELECT * FROM members ORDER BY display_name ASC").all<Record<string, unknown>>(),
        env.DB.prepare("SELECT * FROM machines ORDER BY last_seen_at DESC").all<Record<string, unknown>>(),
      ]);
      const byM = new Map<string, Record<string, unknown>[]>();
      for (const mac of macRes.results || []) {
        const mid = String(mac.member_id);
        const list = byM.get(mid) || [];
        list.push(mac);
        byM.set(mid, list);
      }
      const members = (mRes.results || []).map((m) => ({
        ...m,
        machines: byM.get(String(m.id)) || [],
      }));
      return jsonRes({ members });
    });
  }

  if (pathname === "/api/members" && method === "POST") {
    const body = (await request.json()) as Record<string, unknown>;
    const displayName = String(body.display_name ?? "").trim();
    if (!displayName) return jsonRes({ detail: "display_name is required" }, 400);
    const acct = String(body.account_label ?? "").trim() || "default";
    const notes = String(body.notes ?? "").trim().slice(0, 256);
    const mid = slugifyMemberId(displayName);
    const now = Math.floor(Date.now() / 1000);
    const row = await env.DB.prepare(
      `INSERT INTO members (id, display_name, account_label, notes, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?)
       ON CONFLICT(id) DO UPDATE SET
         display_name = excluded.display_name,
         account_label = excluded.account_label,
         notes = excluded.notes,
         updated_at = excluded.updated_at
       RETURNING *`
    )
      .bind(mid, displayName, acct, notes, now, now)
      .first<Record<string, unknown>>();
    await clearResponseCache(env.DB);
    return jsonRes(row || { id: mid });
  }

  const reassignMatch = pathname.match(/^\/api\/machines\/([^/]+)\/reassign$/);
  if (reassignMatch && method === "POST") {
    const machineId = decodeURIComponent(reassignMatch[1]);
    const body = (await request.json()) as Record<string, unknown>;
    const targetMember = body.member_id ? String(body.member_id) : null;
    const acct = body.account_label != null ? String(body.account_label).trim() || "default" : null;
    const mac = await env.DB.prepare(
      "SELECT machine_id, member_id, account_label FROM machines WHERE machine_id = ?"
    )
      .bind(machineId)
      .first<{ machine_id: string; member_id: string; account_label: string }>();
    if (!mac) return jsonRes({ detail: "Machine not found" }, 404);
    const nextMember = targetMember || mac.member_id;
    const nextAcct = acct ?? mac.account_label;
    await env.DB.batch([
      env.DB.prepare("UPDATE machines SET member_id = ?, account_label = ? WHERE machine_id = ?").bind(
        nextMember,
        nextAcct,
        machineId
      ),
      env.DB.prepare("UPDATE request_logs SET member_id = ?, account_label = ? WHERE machine_id = ?").bind(
        nextMember,
        nextAcct,
        machineId
      ),
      env.DB.prepare("UPDATE daily_rollups SET member_id = ?, account_label = ? WHERE machine_id = ?").bind(
        nextMember,
        nextAcct,
        machineId
      ),
    ]);
    await rebuildAllHourlyStats(env.DB);
    await clearResponseCache(env.DB);
    return jsonRes({ reassigned: true, machine_id: machineId });
  }

  return jsonRes({ detail: "Not found" }, 404);
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    try {
      return await routeFetch(request, env);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      const isQuota = /quota|limit|exceeded|D1_ERROR/i.test(msg);
      return jsonRes(
        {
          detail: isQuota
            ? "数据库触达 Cloudflare 免费版每日限额，将于北京时间 08:00 自动重置（采集端数据不会丢失）"
            : `服务端异常: ${msg.slice(0, 160)}`,
        },
        503
      );
    }
  },

  async scheduled(_controller: ScheduledController, env: Env): Promise<void> {
    await rollupAndPruneOldLogs(env);
  },
};
