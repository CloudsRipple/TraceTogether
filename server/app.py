"""TraceTogether FastAPI Server — Authorized-Fleet Usage & Quota Reconciliation."""

from __future__ import annotations

import gzip
import hmac
import io
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

import anyio
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from db import DEFAULT_DB_PATH, TraceDB
from model_catalog import list_catalog_tiers

logger = logging.getLogger("tracetogether")

INGEST_TOKEN = os.environ.get("TRACETOGETHER_INGEST_TOKEN", "dev-ingest-token")
ADMIN_TOKEN = os.environ.get("TRACETOGETHER_ADMIN_TOKEN", "")
CORS_ORIGINS = [
    o.strip()
    for o in os.environ.get("TRACETOGETHER_CORS_ORIGINS", "").split(",")
    if o.strip()
]

MAX_COMPRESSED_BYTES = 5 * 1024 * 1024      # 5 MiB raw HTTP body limit
MAX_DECOMPRESSED_BYTES = 25 * 1024 * 1024   # 25 MiB gunzip limit (anti gzip-bomb)
MAX_LOGS_PER_BATCH = 5000
MAX_ROLLUPS_PER_BATCH = 5000

STATIC_DIR = Path(__file__).parent / "static"

db = TraceDB(DEFAULT_DB_PATH)

app = FastAPI(title="TraceTogether — Multi-Machine Antigravity Reconciliation", version="0.2.0")

if CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "X-Ingest-Token", "X-Admin-Token"],
    )

if INGEST_TOKEN == "dev-ingest-token":
    logger.warning(
        "TRACETOGETHER_INGEST_TOKEN is using the default 'dev-ingest-token'. "
        "Please set a strong secret before exposing this server!"
    )


def verify_ingest_token(x_ingest_token: Optional[str] = Header(default=None)) -> None:
    if not INGEST_TOKEN:
        return
    if not x_ingest_token or not hmac.compare_digest(x_ingest_token, INGEST_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid X-Ingest-Token")


def verify_admin_token(x_admin_token: Optional[str] = Header(default=None)) -> None:
    if not ADMIN_TOKEN:
        return
    if not x_admin_token or not hmac.compare_digest(x_admin_token, ADMIN_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid X-Admin-Token")


def _safe_gunzip(data: bytes, max_bytes: int) -> bytes:
    with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz:
        out = gz.read(max_bytes + 1)
    if len(out) > max_bytes:
        raise HTTPException(status_code=413, detail="Decompressed payload exceeds limit")
    return out


class MemberCreateReq(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=64)
    account_label: str = Field(default="default", max_length=128)
    notes: str = Field(default="", max_length=256)


class MemberPatchReq(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=64)
    account_label: Optional[str] = Field(default=None, max_length=128)
    notes: Optional[str] = Field(default=None, max_length=256)


class MachineReassignReq(BaseModel):
    member_id: Optional[str] = Field(default=None, min_length=1)
    account_label: Optional[str] = Field(default=None, max_length=128)


class CheckpointCreateReq(BaseModel):
    account_label: str = Field(default="default", max_length=128)
    bucket: str = Field(..., pattern="^(gemini_5h|gemini_weekly|third_party_5h|third_party_weekly)$")
    remaining_pct: float = Field(..., ge=0.0, le=100.0)
    observed_at: Optional[int] = Field(default=None)
    note: str = Field(default="", max_length=256)


@app.get("/", response_class=HTMLResponse)
def index() -> Any:
    index_file = STATIC_DIR / "index.html"
    if not index_file.is_file():
        return HTMLResponse("<h1>TraceTogether Server Running</h1><p>Missing static/index.html</p>")
    return FileResponse(index_file)


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "db_path": str(db.db_path),
        "admin_auth_required": bool(ADMIN_TOKEN),
    }


@app.get("/api/catalog", dependencies=[Depends(verify_admin_token)])
def model_catalog() -> Dict[str, Any]:
    return {"models": list_catalog_tiers()}


@app.post("/api/ingest/sync", dependencies=[Depends(verify_ingest_token)])
async def ingest_sync(request: Request) -> Dict[str, Any]:
    raw = await request.body()
    if len(raw) > MAX_COMPRESSED_BYTES:
        raise HTTPException(status_code=413, detail="Request payload too large")
    if request.headers.get("content-encoding", "").lower() == "gzip":
        try:
            raw = _safe_gunzip(raw, MAX_DECOMPRESSED_BYTES)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid gzip payload: {e}") from e
    elif len(raw) > MAX_DECOMPRESSED_BYTES:
        raise HTTPException(status_code=413, detail="Request payload too large")

    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {e}") from e
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payload must be a JSON object")

    logs = payload.get("request_logs") or []
    rollups = payload.get("daily_rollups") or []
    if not isinstance(logs, list) or not isinstance(rollups, list):
        raise HTTPException(status_code=400, detail="request_logs and daily_rollups must be arrays")
    if len(logs) > MAX_LOGS_PER_BATCH or len(rollups) > MAX_ROLLUPS_PER_BATCH:
        raise HTTPException(
            status_code=413,
            detail=f"Batch too large (max {MAX_LOGS_PER_BATCH} logs / {MAX_ROLLUPS_PER_BATCH} rollups)",
        )

    try:
        # Offload blocking SQLite write off the asyncio event loop
        return await anyio.to_thread.run_sync(db.ingest_sync, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.get("/api/dashboard/overview", dependencies=[Depends(verify_admin_token)])
def dashboard_overview(
    range_key: str = Query(default="5h", alias="range", pattern="^(5h|24h|7d|30d|all)$"),
    app_type: str = Query(default="agy", max_length=32),
    account_label: str = Query(default="all", max_length=128),
    start_ts: Optional[int] = Query(default=None),
    end_ts: Optional[int] = Query(default=None),
) -> Dict[str, Any]:
    return db.get_overview(
        range_key=range_key,
        app_type=app_type,
        account_label=account_label,
        start_ts=start_ts,
        end_ts=end_ts,
    )


@app.get("/api/dashboard/trends", dependencies=[Depends(verify_admin_token)])
def dashboard_trends(
    range_key: str = Query(default="24h", alias="range", pattern="^(5h|24h|7d|30d|all)$"),
    app_type: str = Query(default="agy", max_length=32),
    account_label: str = Query(default="all", max_length=128),
    granularity: Optional[str] = Query(default=None, pattern="^(hour|day)$"),
    start_ts: Optional[int] = Query(default=None),
    end_ts: Optional[int] = Query(default=None),
) -> Dict[str, Any]:
    return db.get_trends(
        range_key=range_key,
        app_type=app_type,
        account_label=account_label,
        granularity=granularity,
        start_ts=start_ts,
        end_ts=end_ts,
    )


@app.get("/api/dashboard/logs", dependencies=[Depends(verify_admin_token)])
def dashboard_logs(
    range_key: str = Query(default="5h", alias="range", pattern="^(5h|24h|7d|30d|all)$"),
    app_type: str = Query(default="agy", max_length=32),
    account_label: str = Query(default="all", max_length=128),
    member_id: Optional[str] = Query(default=None),
    machine_id: Optional[str] = Query(default=None),
    model: Optional[str] = Query(default=None),
    model_group: Optional[str] = Query(default=None),
    start_ts: Optional[int] = Query(default=None),
    end_ts: Optional[int] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
) -> Dict[str, Any]:
    return db.get_logs(
        range_key=range_key,
        app_type=app_type,
        account_label=account_label,
        member_id=member_id,
        machine_id=machine_id,
        model=model,
        model_group=model_group,
        start_ts=start_ts,
        end_ts=end_ts,
        page=page,
        page_size=page_size,
    )


@app.get("/api/reconciliation", dependencies=[Depends(verify_admin_token)])
def reconciliation(
    account_label: str = Query(default="all", max_length=128),
) -> Dict[str, Any]:
    return db.get_reconciliation(account_label=account_label)


@app.post("/api/checkpoints", dependencies=[Depends(verify_admin_token)])
def add_checkpoint(body: CheckpointCreateReq) -> Dict[str, Any]:
    try:
        return db.add_checkpoint(
            bucket=body.bucket,
            remaining_pct=body.remaining_pct,
            account_label=body.account_label,
            observed_at=body.observed_at,
            note=body.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.delete("/api/checkpoints/{checkpoint_id}", dependencies=[Depends(verify_admin_token)])
def remove_checkpoint(checkpoint_id: int) -> Dict[str, Any]:
    ok = db.delete_checkpoint(checkpoint_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Checkpoint not found")
    return {"deleted": True, "id": checkpoint_id}


@app.get("/api/members", dependencies=[Depends(verify_admin_token)])
def list_members() -> Dict[str, Any]:
    return {"members": db.list_members()}


@app.post("/api/members", dependencies=[Depends(verify_admin_token)])
def create_member(body: MemberCreateReq) -> Dict[str, Any]:
    return db.create_or_update_member(
        display_name=body.display_name,
        account_label=body.account_label,
        notes=body.notes,
    )


@app.patch("/api/members/{member_id}", dependencies=[Depends(verify_admin_token)])
def update_member(member_id: str, body: MemberPatchReq) -> Dict[str, Any]:
    updated = db.patch_member(
        member_id=member_id,
        display_name=body.display_name,
        account_label=body.account_label,
        notes=body.notes,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Member not found")
    return updated


@app.delete("/api/members/{member_id}", dependencies=[Depends(verify_admin_token)])
def remove_member(member_id: str) -> Dict[str, Any]:
    ok = db.delete_member(member_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Member not found")
    return {"deleted": True, "member_id": member_id}


@app.post("/api/machines/{machine_id}/reassign", dependencies=[Depends(verify_admin_token)])
def reassign_machine(machine_id: str, body: MachineReassignReq) -> Dict[str, Any]:
    ok = db.reassign_machine(
        machine_id=machine_id,
        target_member_id=body.member_id,
        account_label=body.account_label,
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Machine or target member not found")
    return {"reassigned": True, "machine_id": machine_id}
