"""Database engine, session factory, and PostgreSQL advisory lock helpers."""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

_ADVISORY_LOCK_KEY = 48291047  # Fixed app-specific 32-bit lock key


def create_db_engine(database_url: str, *, echo: bool = False) -> Engine:
    """Create a SQLAlchemy engine with pool pre-ping enabled."""
    return create_engine(database_url, echo=echo, pool_pre_ping=True)


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a configured SQLAlchemy sessionmaker."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@contextmanager
def db_session(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Provide a transactional database session scope."""
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def postgres_advisory_lock(
    session: Session, lock_key: int = _ADVISORY_LOCK_KEY
) -> Iterator[bool]:
    """Acquire a non-blocking PostgreSQL advisory lock for a poll cycle.

    On non-PostgreSQL backends (e.g., SQLite in unit tests), yields True directly.
    """
    dialect_name = session.bind.dialect.name if session.bind is not None else ""
    if dialect_name != "postgresql":
        yield True
        return

    acquired = bool(
        session.execute(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key}
        ).scalar()
    )
    try:
        yield acquired
    finally:
        if acquired:
            session.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})

