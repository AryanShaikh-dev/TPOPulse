"""Send a test Telegram notification (`python -m scripts.test_telegram`)."""

import argparse
import asyncio
import json
import sys

from app.config.settings import get_settings
from app.notifications.formatter import format_health_alert
from app.notifications.telegram import TelegramClient, TelegramSendOutcome


async def _send_test(message: str | None) -> tuple[int, dict[str, object]]:
    settings = get_settings()
    text = message or format_health_alert(
        {
            "title": "TPO MONITOR TEST MESSAGE",
            "state": "TEST",
            "detail": "Telegram notification channel is configured and working.",
        }
    )
    async with TelegramClient(settings) as client:
        res = await client.send_message(text)

    return (
        0 if res.outcome == TelegramSendOutcome.SENT else 1,
        {
            "outcome": res.outcome.value,
            "message_id": res.message_id,
            "error_detail": res.error_detail,
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Send a test Telegram message.")
    parser.add_argument("--message", type=str, default=None, help="Optional custom HTML text.")
    args = parser.parse_args(argv)
    code, out = asyncio.run(_send_test(args.message))
    print(json.dumps(out, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())

