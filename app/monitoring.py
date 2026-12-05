from __future__ import annotations

import hashlib
import hmac
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import database
from .security import require_admin

router = APIRouter(tags=["private monitoring"])


def system_memory() -> dict:
    path = Path("/proc/meminfo")
    if not path.exists():
        return {"status": "unavailable", "detail": "System memory metrics require Linux /proc/meminfo."}
    try:
        values = {}
        for line in path.read_text(encoding="ascii").splitlines():
            parts = line.split()
            if parts and parts[0] in {"MemTotal:", "MemAvailable:"}:
                values[parts[0]] = int(parts[1]) * 1024
        total, available = values["MemTotal:"], values["MemAvailable:"]
        if total <= 0 or available < 0 or available > total:
            raise ValueError("Invalid memory measurements")
    except (OSError, ValueError, KeyError, IndexError):
        return {"status": "unavailable", "detail": "Could not read system memory metrics."}
    return {"status": "warning" if available / total < 0.1 else "ok", "total_bytes": total, "available_bytes": available}


def public_health() -> dict:
    url = os.environ.get("PUBLIC_CATALOG_URL", "").strip()
    if not url:
        unavailable = {"status": "unavailable", "detail": "PUBLIC_CATALOG_URL is not configured."}
        return {"public_catalog": unavailable, "public_esl_api": unavailable.copy()}
    try:
        parsed = urlsplit(url)
        _ = parsed.port
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Invalid public catalog URL")
    except ValueError:
        unavailable = {"status": "unavailable", "detail": "PUBLIC_CATALOG_URL must be an HTTPS URL without credentials or a query."}
        return {"public_catalog": unavailable, "public_esl_api": unavailable.copy()}
    checks = {}
    with httpx.Client(timeout=5.0, follow_redirects=False, trust_env=False) as client:
        for name, method, target in (
            ("public_catalog", "GET", url),
            ("public_esl_api", "POST", url.rstrip("/") + "/api/esl/device/poll"),
        ):
            try:
                with client.stream(method, target, json={} if method == "POST" else None) as response:
                    expected = 200 if method == "GET" else 401
                    content_type = response.headers.get("content-type", "")
                    correct_type = content_type.startswith("text/html") if method == "GET" else content_type.startswith("application/json")
                    checks[name] = {
                        "status": "ok" if response.status_code == expected and correct_type else "failed",
                        "http_status": response.status_code,
                    }
                    if name == "public_esl_api":
                        checks[name]["detail"] = (
                            "Expected: the unauthenticated probe was rejected. Device credentials are not tested."
                            if checks[name]["status"] == "ok" else
                            "Expected an HTTP 401 JSON response to an unauthenticated probe."
                        )
            except (httpx.HTTPError, httpx.InvalidURL):
                checks[name] = {"status": "failed", "detail": "The public endpoint could not be reached over HTTPS."}
    return checks


def collect_health() -> dict:
    checks: dict = {"application": {"status": "ok"}, "memory": system_memory(), **public_health()}
    try:
        usage = shutil.disk_usage(database.DATA_DIR)
        if usage.total <= 0:
            raise OSError("Invalid disk size")
        checks["disk"] = {
            "status": "warning" if usage.free / usage.total < 0.1 else "ok",
            "total_bytes": usage.total, "free_bytes": usage.free,
        }
    except OSError:
        checks["disk"] = {"status": "unavailable", "detail": "Could not read the inventory volume."}
    try:
        with database.connect_db() as connection:
            connection.execute("SELECT 1").fetchone()
            failed = connection.execute(
                "SELECT COALESCE(SUM(count), 0) FROM security_events "
                "WHERE event_type = 'failed_signin' AND occurred_at >= ?",
                (int(time.time()) - 86400,),
            ).fetchone()[0]
            devices = connection.execute(
                "SELECT COUNT(*) AS total, SUM(CASE WHEN last_seen_at >= ? AND last_seen_at <= ? THEN 1 ELSE 0 END) AS online "
                "FROM esl_devices", (int(time.time()) - 30, int(time.time()))
            ).fetchone()
        checks["database"] = {"status": "ok"}
        checks["displays"] = {"status": "ok", "total": devices["total"], "online": devices["online"] or 0}
        checks["security"] = {
            "status": "warning" if failed else "ok", "failed_signins_24h": failed,
            "detail": "Counts failed application sign-ins only; this cannot establish whether the system is compromised.",
        }
    except sqlite3.Error:
        checks["database"] = {"status": "failed", "detail": "Database query failed."}
        checks["displays"] = {"status": "unavailable", "detail": "Database query failed."}
        checks["security"] = {"status": "unavailable", "detail": "Database query failed."}
    return {"checked_at": int(time.time()), "checks": checks}


def owner_only(username: Annotated[str, Depends(require_admin)]) -> None:
    if username != database.DEFAULT_OWNER:
        raise HTTPException(status_code=403, detail="Only the default owner can view system health.")


@router.get("/system-health", response_class=HTMLResponse)
def health_dashboard(_: Annotated[None, Depends(owner_only)]) -> HTMLResponse:
    template = Path(__file__).resolve().parent / "templates" / "health.html"
    return HTMLResponse(template.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@router.get("/api/admin/system/health")
def owner_health(_: Annotated[None, Depends(owner_only)]) -> JSONResponse:
    return JSONResponse(collect_health(), headers={"Cache-Control": "no-store"})


@router.get("/api/monitoring/health")
def machine_health(request: Request, authorization: Annotated[str | None, Header()] = None) -> JSONResponse:
    allow_local = os.environ.get("APP_ENV", "development").lower() != "production" and os.environ.get("MONITORING_ALLOW_INSECURE_HTTP") == "1"
    if request.url.scheme != "https" and not allow_local:
        raise HTTPException(status_code=403, detail="HTTPS is required for monitoring.")
    configured = os.environ.get("MONITORING_TOKEN_SHA256", "")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", configured):
        raise HTTPException(status_code=503, detail="Machine monitoring is not configured.")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Monitoring authentication required.")
    token = authorization[7:]
    try:
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    except UnicodeEncodeError:
        raise HTTPException(status_code=401, detail="Invalid monitoring credentials.")
    if not hmac.compare_digest(digest, configured.lower()):
        raise HTTPException(status_code=401, detail="Invalid monitoring credentials.")
    return JSONResponse(collect_health(), headers={"Cache-Control": "no-store"})
