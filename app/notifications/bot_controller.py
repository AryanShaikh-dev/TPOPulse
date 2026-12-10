"""Two-way Telegram bot controller (long polling getUpdates, outbound-only)."""

import asyncio
import html
import re
from typing import Any

from app.auth.login_coordinator import LoginCoordinator
from app.auth.session_manager import SessionManager
from app.config.settings import Settings
from app.cost_guard import get_current_cost_estimate
from app.monitoring.scheduler import MonitorScheduler
from app.notifications.telegram import TelegramClient, TelegramSendOutcome, TelegramSendResult
from app.utils.logger import get_logger

logger = get_logger(__name__)

_OTP_RE = re.compile(r"^[0-9]{6}$")


class TelegramBotController:
    """Handles `/status`, `/poll`, `/login`, `/cancel` from OWNER_TELEGRAM_ID only."""

    def __init__(
        self,
        *,
        settings: Settings,
        telegram_client: TelegramClient,
        scheduler: MonitorScheduler,
        session_manager: SessionManager,
        login_coordinator: LoginCoordinator,
    ) -> None:
        self._settings = settings
        self._tg = telegram_client
        self._scheduler = scheduler
        self._session_manager = session_manager
        self._login = login_coordinator
        self._offset: int | None = None

    async def _send_with_retry(
        self,
        html_text: str,
        *,
        chat_id: int | str,
        attempts: int = 3,
    ) -> TelegramSendResult:
        """Retry transient Telegram send failures so login results are not lost."""
        res = await self._tg.send_message(html_text, chat_id=chat_id)
        for attempt in range(1, attempts):
            if res.outcome != TelegramSendOutcome.RETRYABLE_ERROR:
                break
            await asyncio.sleep(float(attempt))
            res = await self._tg.send_message(html_text, chat_id=chat_id)
        return res

    def _is_authorized_message(self, msg: dict[str, Any]) -> bool:
        owner_id = self._settings.owner_telegram_id
        if owner_id is None:
            return False
        sender = msg.get("from") or {}
        chat = msg.get("chat") or {}
        return sender.get("id") == owner_id and chat.get("id") == owner_id

    async def drop_stale_updates(self) -> None:
        """Advance offset past any queued updates from before startup."""
        updates = await self._tg.get_updates(offset=-1, timeout=0)
        if updates:
            last_id = max(int(u["update_id"]) for u in updates if "update_id" in u)
            self._offset = last_id + 1
            logger.info("Dropped stale Telegram updates up to update_id=%d", last_id)

    async def handle_update(self, update: dict[str, Any]) -> None:
        """Process a single Telegram update safely."""
        if "update_id" in update:
            self._offset = int(update["update_id"]) + 1

        msg = update.get("message")
        if not isinstance(msg, dict) or not self._is_authorized_message(msg):
            return

        chat_id = msg["chat"]["id"]
        msg_id = msg["message_id"]
        text = str(msg.get("text") or "").strip()
        if not text:
            return

        # 1. Handle MFA force_reply if waiting for a code
        reply_to = msg.get("reply_to_message")
        if (
            self._login.is_active
            and self._login.prompt_message_id is not None
            and isinstance(reply_to, dict)
            and reply_to.get("message_id") == self._login.prompt_message_id
        ):
            if _OTP_RE.fullmatch(text):
                accepted = self._login.submit_code(text)
                await self._tg.delete_message(chat_id, msg_id)
                if accepted:
                    await self._tg.send_message(
                        "⏳ Code received. Verifying login...", chat_id=chat_id
                    )
            return

        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/status":
            meta = self._session_manager.metadata
            rem = meta.seconds_remaining
            rem_str = f"{rem // 60} min" if rem is not None else "N/A"
            last_poll = (
                meta.last_verified_at.strftime("%H:%M:%S UTC")
                if meta.last_verified_at
                else "Never"
            )
            await self._tg.send_message(
                f"📊 <b>TPO-Pulse Status</b>\n"
                f"• <b>Health:</b> {html.escape(self._scheduler.health_state.value)}\n"
                f"• <b>Auth:</b> {html.escape(meta.state.value)}\n"
                f"• <b>Time Left:</b> {rem_str}\n"
                f"• <b>Last Verified:</b> {last_poll}",
                chat_id=chat_id,
            )
        elif cmd == "/poll":
            await self._tg.send_message("🔄 Running manual poll...", chat_id=chat_id)
            report = await self._scheduler.run_once(trigger="manual")
            err = (
                f"\n• <b>Error:</b> {html.escape(report.error_category)}"
                if report.error_category
                else ""
            )
            await self._tg.send_message(
                f"✅ <b>Manual Poll Finished</b>\n"
                f"• <b>State:</b> {html.escape(report.health_state.value)}\n"
                f"• <b>New:</b> {report.new_count} | <b>Updated:</b> {report.updated_count}"
                f"{err}",
                chat_id=chat_id,
            )
        elif cmd == "/login":
            if self._login.is_active:
                await self._tg.send_message(
                    "⚠️ A login is already in progress. Send /cancel to abort it.",
                    chat_id=chat_id,
                )
                return

            async def _send_prompt() -> int | None:
                res = await self._tg.send_message(
                    "🔐 Reply to this message with your <b>6-digit Google Authenticator code</b> "
                    f"(expires in {self._settings.mfa_prompt_timeout_seconds}s):",
                    chat_id=chat_id,
                    reply_markup={"force_reply": True, "selective": True},
                )
                return int(res.message_id) if res.message_id else None

            async def _on_done(ok: bool, detail: str) -> None:
                prefix = "✅" if ok else "❌"
                await self._send_with_retry(
                    f"{prefix} {html.escape(detail)}",
                    chat_id=chat_id,
                )

            self._login.start_login(on_prompt_needed=_send_prompt, on_finished=_on_done)
            await self._tg.send_message(
                "🔑 Starting login (filling credentials)...", chat_id=chat_id
            )
        elif cmd == "/cancel":
            if self._login.cancel_login():
                await self._tg.send_message("🛑 Login cancelled.", chat_id=chat_id)
            else:
                await self._tg.send_message("ℹ️ No active login to cancel.", chat_id=chat_id)
        elif cmd == "/cost":
            est = await get_current_cost_estimate(
                self._settings, self._scheduler._session_factory
            )
            proj = est.projected_end_date or "N/A"
            await self._tg.send_message(
                f"💰 <b>TPO-Pulse Cost (ESTIMATE)</b>\n"
                f"• <b>Est. Spend:</b> ${est.estimated_spend_usd:.2f} / "
                f"${est.credit_total_usd:.2f} ({est.pct_used:.1f}%)\n"
                f"• <b>Est. Remaining:</b> ${est.remaining_credit_usd:.2f}\n"
                f"• <b>Uptime:</b> {est.uptime_hours:.1f} h @ "
                f"${est.hourly_price_usd:.4f}/h ({html.escape(est.price_source)})\n"
                f"• <b>Disk+IP Est.:</b> ${est.extras_usd:.2f}\n"
                f"• <b>Projected End:</b> {html.escape(proj)}",
                chat_id=chat_id,
            )

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Long-poll Telegram updates until stop_event is set."""
        if not self._tg.is_configured or self._settings.owner_telegram_id is None:
            logger.info("Telegram bot controller disabled (missing token or OWNER_TELEGRAM_ID).")
            return
        await self.drop_stale_updates()
        logger.info("Telegram bot controller started.")
        while not stop_event.is_set():
            updates = await self._tg.get_updates(
                offset=self._offset,
                timeout=self._settings.telegram_poll_timeout_seconds,
            )
            for upd in updates:
                await self.handle_update(upd)
            if not updates:
                await asyncio.sleep(0.5)
