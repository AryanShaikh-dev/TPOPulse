"""Dashboard web UI routes (Jinja2 + vendored HTMX)."""

import asyncio
import math
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.browser_actor import BrowserActor
from app.auth.login_coordinator import LoginCoordinator
from app.auth.session_manager import SessionManager
from app.config.settings import Settings
from app.cost_guard import CostEstimate, get_current_cost_estimate
from app.database.connection import db_session
from app.database.models import Company, MonitoringLog, MonitorState, NotificationLog
from app.monitoring.scheduler import MonitorScheduler
from app.web.auth import (
    SESSION_COOKIE_NAME,
    check_dashboard_password,
    set_session_cookie,
    verify_same_origin,
    verify_session_token,
)

_TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
_IST = ZoneInfo("Asia/Kolkata")
_MANUAL_POLL_COOLDOWN_SECONDS = 60.0

router = APIRouter()


@dataclass(slots=True)
class WebJobRecord:
    """In-memory status for dashboard-triggered async jobs."""

    job_id: str
    job_type: str
    status: str = "pending"
    outcome: str | None = None
    companies_received: int | None = None
    duration_ms: int | None = None
    error: str | None = None


def _fmt_ist(dt: datetime | None) -> str:
    if dt is None:
        return "-"
    aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt
    return aware.astimezone(_IST).strftime("%d-%b %H:%M:%S IST")


def _is_authenticated(request: Request, settings: Settings) -> bool:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    return verify_session_token(settings, token)


def _require_auth_or_redirect(request: Request, settings: Settings) -> RedirectResponse | None:
    if not _is_authenticated(request, settings):
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    return None


def _require_auth_api(request: Request, settings: Settings) -> None:
    if not _is_authenticated(request, settings):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


def _get_jobs_store(request: Request) -> dict[str, WebJobRecord]:
    store: dict[str, WebJobRecord] | None = getattr(request.app.state, "web_jobs", None)
    if store is None:
        store = {}
        request.app.state.web_jobs = store
    return store


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    if _is_authenticated(request, settings):
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request, "login.html", {"error": None})


@router.post("/login")
def login_submit(request: Request, password: str = Form(...)) -> Response:
    verify_same_origin(request)
    settings: Settings = request.app.state.settings
    if not check_dashboard_password(password, settings.secrets_dir):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Invalid password."},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    resp = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    set_session_cookie(request, resp, settings)
    return resp


@router.post("/logout")
def logout_submit(request: Request) -> Response:
    verify_same_origin(request)
    resp = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return resp


@router.get("/", response_class=HTMLResponse)
async def dashboard_home(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    redir = _require_auth_or_redirect(request, settings)
    if redir is not None:
        return redir

    scheduler: MonitorScheduler | None = getattr(request.app.state, "scheduler", None)
    session_mgr: SessionManager = request.app.state.session_manager
    sf: sessionmaker[Session] = request.app.state.session_factory
    coord: LoginCoordinator | None = getattr(request.app.state, "login_coordinator", None)

    last_poll_dt: datetime | None = None
    db_status = "ok"
    try:
        with db_session(sf) as db:
            ms = db.get(MonitorState, 1)
            if ms is not None:
                last_poll_dt = ms.last_successful_poll_at
    except Exception:
        db_status = "unavailable"

    rem = session_mgr.metadata.seconds_remaining
    time_left_str = f"{rem // 60}m {rem % 60}s" if rem is not None else "N/A"

    cost_est: CostEstimate | None = None
    try:
        cost_est = await get_current_cost_estimate(settings, sf)
    except Exception:
        cost_est = None

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "health_state": scheduler.health_state.value if scheduler else "STARTING",
            "manual_paused": scheduler.manual_paused if scheduler else False,
            "db_status": db_status,
            "auth_state": session_mgr.metadata.state.value,
            "time_left_str": time_left_str,
            "last_poll_str": _fmt_ist(last_poll_dt),
            "next_poll_str": _fmt_ist(scheduler.next_poll_at if scheduler else None),
            "login_active": coord.is_active if coord else False,
            "cost": cost_est,
        },
    )


@router.get("/logs", response_class=HTMLResponse)
def logs_page(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    redir = _require_auth_or_redirect(request, settings)
    if redir is not None:
        return redir

    sf: sessionmaker[Session] = request.app.state.session_factory
    rows_view: list[dict[str, Any]] = []
    with db_session(sf) as db:
        rows = db.scalars(
            select(MonitoringLog).order_by(MonitoringLog.id.desc()).limit(50)
        ).all()
        for r in rows:
            rows_view.append(
                {
                    "started_ist": _fmt_ist(r.started_at),
                    "trigger": r.trigger,
                    "outcome": r.outcome,
                    "companies_received": r.companies_received,
                    "new_count": r.new_count,
                    "updated_count": r.updated_count,
                    "duration_ms": r.duration_ms,
                    "error_summary": r.error_summary,
                }
            )
    return templates.TemplateResponse(request, "logs.html", {"rows": rows_view})


@router.get("/alerts", response_class=HTMLResponse)
def alerts_page(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    redir = _require_auth_or_redirect(request, settings)
    if redir is not None:
        return redir

    sf: sessionmaker[Session] = request.app.state.session_factory
    rows_view: list[dict[str, Any]] = []
    with db_session(sf) as db:
        rows = db.scalars(
            select(NotificationLog).order_by(NotificationLog.id.desc()).limit(50)
        ).all()
        for r in rows:
            rows_view.append(
                {
                    "created_ist": _fmt_ist(r.created_at),
                    "event_type": r.event_type,
                    "status": r.status,
                    "attempts": r.attempts,
                    "sent_ist": _fmt_ist(r.sent_at) if r.sent_at else None,
                    "last_error": r.last_error,
                }
            )
    return templates.TemplateResponse(request, "alerts.html", {"rows": rows_view})


@router.get("/companies", response_class=HTMLResponse)
def companies_page(
    request: Request,
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=20, ge=1, le=100),
) -> Response:
    settings: Settings = request.app.state.settings
    redir = _require_auth_or_redirect(request, settings)
    if redir is not None:
        return redir

    sf: sessionmaker[Session] = request.app.state.session_factory
    with db_session(sf) as db:
        total = int(db.scalar(select(func.count()).select_from(Company)) or 0)
        total_pages = max(1, math.ceil(total / per_page))
        offset = (page - 1) * per_page
        rows = db.scalars(
            select(Company)
            .order_by(Company.first_seen_at.desc(), Company.id.desc())
            .offset(offset)
            .limit(per_page)
        ).all()
        rows_view = [
            {
                "id": c.id,
                "company": c.company,
                "company_code": c.company_code,
                "placement_type": c.placement_type,
                "min_package": c.min_package,
                "max_package": c.max_package,
                "reg_end_date": c.reg_end_date,
                "is_active": c.is_active,
            }
            for c in rows
        ]
    return templates.TemplateResponse(
        request,
        "companies.html",
        {
            "rows": rows_view,
            "total": total,
            "page": page,
            "total_pages": total_pages,
        },
    )


@router.post("/actions/check-auth")
async def action_check_auth(request: Request) -> Response:
    verify_same_origin(request)
    settings: Settings = request.app.state.settings
    _require_auth_api(request, settings)

    actor: BrowserActor = request.app.state.browser_actor
    session_mgr: SessionManager = request.app.state.session_manager
    job_id = uuid.uuid4().hex[:12]
    rec = WebJobRecord(job_id=job_id, job_type="check_auth", status="running")
    _get_jobs_store(request)[job_id] = rec

    async def _run() -> None:
        res = await actor.check_auth()
        rec.duration_ms = res.duration_ms
        if res.fetch_result is not None:
            session_mgr.record_fetch_result(res.fetch_result)
            rec.outcome = res.fetch_result.outcome.value
            rec.error = res.fetch_result.error_detail
        rec.status = res.status.value
        if res.error:
            rec.error = res.error

    asyncio.create_task(_run())
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"job_id": job_id, "status": rec.status})
    return templates.TemplateResponse(request, "_job_status.html", {"job": rec})


@router.post("/actions/poll")
async def action_manual_poll(request: Request) -> Response:
    verify_same_origin(request)
    settings: Settings = request.app.state.settings
    _require_auth_api(request, settings)

    now_mono = time.monotonic()
    last_ts: float = getattr(request.app.state, "last_manual_poll_ts", 0.0)
    remaining = int(_MANUAL_POLL_COOLDOWN_SECONDS - (now_mono - last_ts))
    if last_ts > 0.0 and remaining > 0:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Cooldown active; wait {remaining}s before triggering another manual poll.",
        )
    request.app.state.last_manual_poll_ts = now_mono

    scheduler: MonitorScheduler = request.app.state.scheduler
    job_id = uuid.uuid4().hex[:12]
    rec = WebJobRecord(job_id=job_id, job_type="manual_poll", status="running")
    _get_jobs_store(request)[job_id] = rec

    async def _run() -> None:
        started = time.monotonic()
        try:
            report = await scheduler.run_once(trigger="manual")
            rec.duration_ms = int((time.monotonic() - started) * 1000)
            rec.status = "succeeded"
            rec.outcome = report.health_state.value
            rec.companies_received = report.new_count + report.updated_count
            rec.error = report.error_category
        except Exception as exc:
            rec.duration_ms = int((time.monotonic() - started) * 1000)
            rec.status = "failed"
            rec.error = f"{type(exc).__name__}: {exc}"

    asyncio.create_task(_run())
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"job_id": job_id, "status": rec.status})
    return templates.TemplateResponse(request, "_job_status.html", {"job": rec})


@router.get("/jobs/{job_id}")
def get_job_status(request: Request, job_id: str) -> Response:
    settings: Settings = request.app.state.settings
    _require_auth_api(request, settings)
    rec = _get_jobs_store(request).get(job_id)
    if rec is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse(
            {
                "job_id": rec.job_id,
                "job_type": rec.job_type,
                "status": rec.status,
                "outcome": rec.outcome,
                "companies_received": rec.companies_received,
                "duration_ms": rec.duration_ms,
                "error": rec.error,
            }
        )
    return templates.TemplateResponse(request, "_job_status.html", {"job": rec})


@router.post("/actions/login")
async def action_start_login(request: Request) -> Response:
    verify_same_origin(request)
    settings: Settings = request.app.state.settings
    _require_auth_api(request, settings)

    coord: LoginCoordinator = request.app.state.login_coordinator
    if coord.is_active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A login job is already active.",
        )

    async def _on_prompt() -> int | None:
        return None

    coord.start_login(on_prompt_needed=_on_prompt)
    return HTMLResponse(
        "🔑 Login started. Enter your 6-digit Google Authenticator code below when ready."
    )


@router.post("/actions/login/code")
async def action_submit_login_code(request: Request, code: str = Form(...)) -> Response:
    verify_same_origin(request)
    settings: Settings = request.app.state.settings
    _require_auth_api(request, settings)

    coord: LoginCoordinator = request.app.state.login_coordinator
    if not coord.submit_code(code):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No active MFA prompt or invalid 6-digit code.",
        )
    return HTMLResponse("⏳ Code submitted. Verifying login and running immediate poll...")


@router.post("/actions/pause")
def action_pause(request: Request) -> Response:
    verify_same_origin(request)
    settings: Settings = request.app.state.settings
    _require_auth_api(request, settings)
    scheduler: MonitorScheduler = request.app.state.scheduler
    scheduler.pause()
    return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/actions/resume")
def action_resume(request: Request) -> Response:
    verify_same_origin(request)
    settings: Settings = request.app.state.settings
    _require_auth_api(request, settings)
    scheduler: MonitorScheduler = request.app.state.scheduler
    scheduler.resume()
    return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)

