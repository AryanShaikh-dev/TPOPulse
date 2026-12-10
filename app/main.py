"""FastAPI application entrypoint, health endpoint, and scheduler lifecycle."""

import asyncio
import contextlib
import hmac
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, status
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.browser_actor import BrowserActor
from app.api.profile_browser_client import ProfileBrowserClient
from app.auth.login_coordinator import LoginCoordinator
from app.auth.session_manager import AuthState, SessionManager
from app.config.secrets import read_secret_file
from app.config.settings import Settings, get_settings
from app.cost_guard import record_vm_boot, record_vm_shutdown
from app.database.connection import create_db_engine, create_session_factory, db_session
from app.database.models import NotificationLog, utcnow
from app.database.repository import MonitorRepository
from app.monitoring.health import HealthState, build_health_payload
from app.monitoring.scheduler import MonitorScheduler
from app.notifications.bot_controller import TelegramBotController
from app.notifications.telegram import TelegramClient
from app.utils.logger import configure_logging, get_logger
from app.web.routes import router as web_router

logger = get_logger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    enable_scheduler: bool = True,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    cfg = settings or get_settings()
    configure_logging(cfg.log_level, cfg.log_json)

    engine = create_db_engine(cfg.database_url)
    session_factory = create_session_factory(engine)
    session_manager = SessionManager(cfg.browser_profile_dir, cfg.browser_cdp_url)
    session_manager.load()
    session_manager.metadata.state = AuthState.AUTH_REQUIRED

    def _run_startup_hook() -> None:
        session_manager.metadata.state = AuthState.AUTH_REQUIRED
        record_vm_boot(session_factory)
        try:
            with db_session(session_factory) as db:
                repo = MonitorRepository(db)
                repo.sync_auth_state(
                    state=AuthState.AUTH_REQUIRED.value,
                    login_at=None,
                    expires_at=None,
                )
                db.add(
                    NotificationLog(
                        company_id=None,
                        event_type="VM_LIFECYCLE",
                        dedupe_key=f"BOOT:{uuid.uuid4().hex[:12]}",
                        payload={
                            "message": "VM started. Send /login to authenticate.",
                            "detected_at": utcnow().isoformat(),
                        },
                        status="pending",
                        created_at=utcnow(),
                    )
                )
        except Exception as exc:
            logger.warning("Startup hook DB sync skipped: %s", exc)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        _run_startup_hook()
        stop_event = asyncio.Event()
        async with ProfileBrowserClient(cfg) as tpo_client, TelegramClient(cfg) as tg_client:
            browser_actor = BrowserActor(tpo_client)
            scheduler = MonitorScheduler(
                settings=cfg,
                session_factory=session_factory,
                session_manager=session_manager,
                browser_actor=browser_actor,
                telegram_client=tg_client,
            )
            login_coordinator = LoginCoordinator(
                settings=cfg,
                browser_actor=browser_actor,
                session_manager=session_manager,
                session_factory=session_factory,
                trigger_poll_fn=lambda: scheduler.run_once(trigger="manual"),
            )
            bot_controller = TelegramBotController(
                settings=cfg,
                telegram_client=tg_client,
                scheduler=scheduler,
                session_manager=session_manager,
                login_coordinator=login_coordinator,
            )
            app.state.browser_actor = browser_actor
            app.state.scheduler = scheduler
            app.state.login_coordinator = login_coordinator
            app.state.bot_controller = bot_controller
            app.state.session_manager = session_manager
            app.state.session_factory = session_factory

            tasks: list[asyncio.Task[None]] = []
            if enable_scheduler:
                tasks.append(asyncio.create_task(scheduler.run_forever(stop_event)))
                tasks.append(asyncio.create_task(bot_controller.run_forever(stop_event)))
            try:
                yield
            finally:
                stop_event.set()
                record_vm_shutdown(session_factory)
                for t in tasks:
                    t.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await t

    app = FastAPI(title="TPO Placement Monitor", version="0.1.0", lifespan=lifespan)
    app.state.settings = cfg
    app.mount(
        "/static",
        StaticFiles(directory=str(Path(__file__).parent / "web" / "static")),
        name="static",
    )
    app.include_router(web_router)

    @app.get("/health")
    def health_endpoint() -> JSONResponse:
        scheduler: MonitorScheduler | None = getattr(app.state, "scheduler", None)
        state = scheduler.health_state if scheduler is not None else HealthState.STARTING
        last_err = scheduler.last_error_category if scheduler is not None else None
        failures = scheduler.consecutive_failures if scheduler is not None else 0

        db_ok, payload = build_health_payload(
            current_state=state,
            session_factory=session_factory,
            session_manager=session_manager,
            last_error_category=last_err,
            consecutive_failures=failures,
        )
        code = status.HTTP_200_OK if db_ok else status.HTTP_503_SERVICE_UNAVAILABLE
        return JSONResponse(status_code=code, content=payload)

    def _require_admin_key(x_admin_key: str | None) -> None:
        expected_key = cfg.admin_api_key
        if not expected_key:
            with contextlib.suppress(OSError, ValueError):
                expected_key = read_secret_file(cfg.secrets_dir, "admin_key")
        if not expected_key:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Admin API key is not configured.",
            )
        if not x_admin_key or not hmac.compare_digest(x_admin_key, expected_key):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid admin API key.",
            )

    @app.post("/admin/reload-session")
    def reload_session(x_admin_key: str | None = Header(default=None)) -> dict[str, Any]:
        _require_admin_key(x_admin_key)
        loaded = session_manager.reload()
        return {
            "reloaded": loaded,
            "auth": session_manager.metadata.to_public_dict(),
        }

    @app.post("/admin/pause")
    async def admin_pause(x_admin_key: str | None = Header(default=None)) -> dict[str, Any]:
        _require_admin_key(x_admin_key)
        scheduler: MonitorScheduler | None = getattr(app.state, "scheduler", None)
        if scheduler is not None:
            scheduler.pause()
            with contextlib.suppress(Exception):
                await scheduler._outbox.process_pending(
                    session_factory, scheduler._telegram_client
                )
        return {
            "paused": True,
            "health_state": scheduler.health_state.value if scheduler else HealthState.PAUSED.value,
        }

    @app.get("/admin/outbox-status")
    def admin_outbox_status(x_admin_key: str | None = Header(default=None)) -> dict[str, Any]:
        _require_admin_key(x_admin_key)
        from sqlalchemy import func, select

        from app.database.connection import db_session
        from app.database.models import NotificationLog

        with db_session(session_factory) as db:
            pending = int(
                db.scalar(
                    select(func.count())
                    .select_from(NotificationLog)
                    .where(NotificationLog.status == "pending")
                )
                or 0
            )
            failed = int(
                db.scalar(
                    select(func.count())
                    .select_from(NotificationLog)
                    .where(NotificationLog.status == "failed")
                )
                or 0
            )
        return {"pending": pending, "failed": failed, "empty": (pending + failed) == 0}

    return app


app = create_app()

