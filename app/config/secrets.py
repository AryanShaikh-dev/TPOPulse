"""Read-only loader for Docker secret files (`/run/secrets/*`).

Credentials are never read from environment variables or the database,
and are never logged or persisted in memory longer than needed.
"""

from pathlib import Path


def read_secret_file(secrets_dir: Path, name: str) -> str:
    """Read a non-empty secret from `<secrets_dir>/<name>`."""
    path = secrets_dir / name
    if not path.exists():
        raise FileNotFoundError(f"Required secret file missing: {name}")
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise ValueError(f"Required secret file is empty: {name}")
    return value

