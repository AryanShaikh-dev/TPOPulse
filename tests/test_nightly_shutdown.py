"""Tests for admin pause/outbox endpoints and ops/nightly_shutdown.sh."""

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config.settings import Settings
from app.database.connection import create_db_engine, create_session_factory, db_session
from app.database.models import Base, NotificationLog
from app.main import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "ops" / "nightly_shutdown.sh"


def _find_bash() -> str | None:
    for candidate in (
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        shutil.which("bash"),
    ):
        if not candidate:
            continue
        p = Path(candidate)
        if not p.exists():
            continue
        if "system32" in str(p).lower():
            continue
        return str(p)
    return None


def test_admin_pause_and_outbox_status_endpoints(tmp_path: Path) -> None:
    db_file = tmp_path / "admin_test.db"
    cfg = Settings(
        database_url=f"sqlite:///{db_file.as_posix()}",
        admin_api_key="test-secret-key",
        browser_profile_dir=tmp_path / "chrome_profile",
    )
    engine = create_db_engine(cfg.database_url)
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)

    app = create_app(cfg, enable_scheduler=False)
    with TestClient(app) as client:
        assert client.post("/admin/pause").status_code == 401
        assert client.get("/admin/outbox-status").status_code == 401

        headers = {"X-Admin-Key": "test-secret-key"}
        pause_res = client.post("/admin/pause", headers=headers)
        assert pause_res.status_code == 200
        assert pause_res.json()["paused"] is True

        outbox_res = client.get("/admin/outbox-status", headers=headers)
        assert outbox_res.status_code == 200
        # Startup hook queues 1 VM_LIFECYCLE boot notification
        assert outbox_res.json() == {"pending": 1, "failed": 0, "empty": False}

        with db_session(sf) as db:
            db.add(
                NotificationLog(
                    company_id=None,
                    event_type="HEALTH",
                    dedupe_key="HEALTH:test:1",
                    payload={"detail": "test"},
                    status="pending",
                )
            )
        outbox_res2 = client.get("/admin/outbox-status", headers=headers)
        assert outbox_res2.status_code == 200
        assert outbox_res2.json() == {"pending": 2, "failed": 0, "empty": False}


class _MockServer:
    def __init__(self, *, outbox_empty: bool, imds_ok: bool = True) -> None:
        self.outbox_empty = outbox_empty
        self.imds_ok = imds_ok
        self.telegram_messages: list[str] = []
        self.paused_called = False
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path.startswith("/admin/outbox-status"):
                    body = json.dumps(
                        {
                            "pending": 0 if parent.outbox_empty else 1,
                            "failed": 0,
                            "empty": parent.outbox_empty,
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith("/metadata/"):
                    if not parent.imds_ok:
                        self.send_response(500)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm")
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                if self.path == "/admin/pause":
                    parent.paused_called = True
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"paused":true}')
                    return
                if "/sendMessage" in self.path:
                    data = json.loads(raw)
                    parent.telegram_messages.append(data["text"])
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"ok":true}')
                    return
                self.send_response(404)
                self.end_headers()

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_MockServer":
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()


def _write_fake_bin(path: Path, *, log_file: Path, fail_deallocate: bool = False) -> None:
    content = (
        "#!/usr/bin/env bash\n"
        f'echo "$0 $*" >> "{log_file.as_posix()}"\n'
        + ('if [[ "$*" == *"deallocate"* ]]; then exit 1; fi\n' if fail_deallocate else "")
        + "exit 0\n"
    )
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def test_nightly_shutdown_dry_run_skips_deallocate(tmp_path: Path) -> None:
    bash = _find_bash()
    if bash is None:
        pytest.skip("bash not available on this host")

    call_log = tmp_path / "calls.log"
    fake_docker = tmp_path / "fake_docker.sh"
    fake_az = tmp_path / "fake_az.sh"
    _write_fake_bin(fake_docker, log_file=call_log)
    _write_fake_bin(fake_az, log_file=call_log)

    with _MockServer(outbox_empty=True) as srv:
        env = os.environ.copy()
        env.update(
            {
                "APP_DIR": tmp_path.as_posix(),
                "APP_URL": f"http://127.0.0.1:{srv.port}",
                "IMDS_URL": f"http://127.0.0.1:{srv.port}/metadata/vm",
                "TELEGRAM_API_BASE": f"http://127.0.0.1:{srv.port}",
                "ADMIN_API_KEY": "k",
                "TELEGRAM_BOT_TOKEN": "tok",
                "TELEGRAM_CHAT_ID": "123",
                "DOCKER_CMD": fake_docker.as_posix(),
                "AZ_CMD": fake_az.as_posix(),
                "OUTBOX_WAIT_SECONDS": "2",
                "OUTBOX_POLL_INTERVAL": "1",
            }
        )
        res = subprocess.run(
            [bash, SCRIPT_PATH.as_posix(), "--dry-run"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res.returncode == 0, res.stderr
        assert not call_log.exists()
        assert srv.paused_called is False
        assert srv.telegram_messages == []


def test_nightly_shutdown_aborts_if_outbox_not_empty(tmp_path: Path) -> None:
    bash = _find_bash()
    if bash is None:
        pytest.skip("bash not available on this host")

    call_log = tmp_path / "calls.log"
    fake_docker = tmp_path / "fake_docker.sh"
    fake_az = tmp_path / "fake_az.sh"
    _write_fake_bin(fake_docker, log_file=call_log)
    _write_fake_bin(fake_az, log_file=call_log)

    with _MockServer(outbox_empty=False) as srv:
        env = os.environ.copy()
        env.update(
            {
                "APP_DIR": tmp_path.as_posix(),
                "APP_URL": f"http://127.0.0.1:{srv.port}",
                "IMDS_URL": f"http://127.0.0.1:{srv.port}/metadata/vm",
                "TELEGRAM_API_BASE": f"http://127.0.0.1:{srv.port}",
                "ADMIN_API_KEY": "k",
                "TELEGRAM_BOT_TOKEN": "tok",
                "TELEGRAM_CHAT_ID": "123",
                "DOCKER_CMD": fake_docker.as_posix(),
                "AZ_CMD": fake_az.as_posix(),
                "OUTBOX_WAIT_SECONDS": "1",
                "OUTBOX_POLL_INTERVAL": "1",
            }
        )
        res = subprocess.run(
            [bash, SCRIPT_PATH.as_posix()],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res.returncode != 0
        assert srv.paused_called is True
        assert not call_log.exists()
        assert any("aborted" in m.lower() for m in srv.telegram_messages)


def test_nightly_shutdown_alerts_and_restarts_if_deallocate_fails(tmp_path: Path) -> None:
    bash = _find_bash()
    if bash is None:
        pytest.skip("bash not available on this host")

    call_log = tmp_path / "calls.log"
    fake_docker = tmp_path / "fake_docker.sh"
    fake_az = tmp_path / "fake_az.sh"
    _write_fake_bin(fake_docker, log_file=call_log)
    _write_fake_bin(fake_az, log_file=call_log, fail_deallocate=True)

    with _MockServer(outbox_empty=True) as srv:
        env = os.environ.copy()
        env.update(
            {
                "APP_DIR": tmp_path.as_posix(),
                "APP_URL": f"http://127.0.0.1:{srv.port}",
                "IMDS_URL": f"http://127.0.0.1:{srv.port}/metadata/vm",
                "TELEGRAM_API_BASE": f"http://127.0.0.1:{srv.port}",
                "ADMIN_API_KEY": "k",
                "TELEGRAM_BOT_TOKEN": "tok",
                "TELEGRAM_CHAT_ID": "123",
                "DOCKER_CMD": fake_docker.as_posix(),
                "AZ_CMD": fake_az.as_posix(),
                "OUTBOX_WAIT_SECONDS": "2",
                "OUTBOX_POLL_INTERVAL": "1",
            }
        )
        res = subprocess.run(
            [bash, SCRIPT_PATH.as_posix()],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res.returncode != 0
        logged = call_log.read_text(encoding="utf-8")
        assert "stop" in logged
        assert "up -d" in logged
        assert any("failed" in m.lower() for m in srv.telegram_messages)

