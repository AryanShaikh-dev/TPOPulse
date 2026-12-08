"""FastAPI application entrypoint, health endpoint, and scheduler lifecycle."""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException, status
from fastapi.responses import JSONResponse

from app.api.profile_browser_client import ProfileBrowserClient
from app.auth.session_manager import SessionManager
from app.config.settings import Settings, get_settings
from app.database.connection import create_db_engine, create_session_factory
from app.monitoring.health import HealthState, build_health_payload
from app.monitoring.scheduler import MonitorScheduler
from app.notifications.telegram import TelegramClient
from app.utils.logger import configure_logging, get_logger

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

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        stop_event = asyncio.Event()
        async with ProfileBrowserClient(cfg) as tpo_client, TelegramClient(cfg) as tg_client:
            scheduler = MonitorScheduler(
                settings=cfg,
                session_factory=session_factory,
                session_manager=session_manager,
                tpo_client=tpo_client,
                telegram_client=tg_client,
            )
            app.state.scheduler = scheduler
            app.state.session_manager = session_manager
            app.state.session_factory = session_factory

            task: asyncio.Task[None] | None = None
            if enable_scheduler:
                task = asyncio.create_task(scheduler.run_forever(stop_event))
            try:
                yield
            finally:
                stop_event.set()
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

    app = FastAPI(title="TPO Placement Monitor", version="0.1.0", lifespan=lifespan)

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

    @app.post("/admin/reload-session")
    def reload_session(x_admin_key: str | None = Header(default=None)) -> dict[str, Any]:
        if not cfg.admin_api_key:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Admin API key is not configured.",
            )
        if x_admin_key != cfg.admin_api_key:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid admin API key.",
            )
        loaded = session_manager.reload()
        return {
            "reloaded": loaded,
            "auth": session_manager.metadata.to_public_dict(),
        }

    return app


app = create_app()

