"""Tests for Task 5: Disk usage >80% alert queuing and formatting."""

from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import select

from app.config.settings import Settings
from app.cost_guard import check_disk_usage
from app.database.connection import create_db_engine, create_session_factory, db_session
from app.database.models import Base, NotificationLog
from app.notifications.formatter import format_notification

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def test_disk_usage_above_80_queues_rate_limited_alert(tmp_path: Path) -> None:
    db_file = tmp_path / "disk_test.db"
    cfg = Settings(database_url=f"sqlite:///{db_file.as_posix()}")
    engine = create_db_engine(cfg.database_url)
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)

    fake_usage = _DiskUsage(total=100 * 1024**3, used=85 * 1024**3, free=15 * 1024**3)
    with patch("app.cost_guard.shutil.disk_usage", return_value=fake_usage):
        pct = check_disk_usage(cfg, sf)
        assert pct == 85.0
        # Second call within cooldown should not duplicate
        check_disk_usage(cfg, sf)

    with db_session(sf) as db:
        rows = db.scalars(
            select(NotificationLog).where(NotificationLog.event_type == "DISK_ALERT")
        ).all()
        assert len(rows) == 1
        rendered = format_notification("DISK_ALERT", rows[0].payload)
        assert "85.0%" in rendered
