# db/engine.py
"""
Sovereign AI Trading Engine v4.0 — Database Engine Layer
Provides dual-mode database connectivity:
  - PostgreSQL/TimescaleDB (production) via async SQLAlchemy
  - SQLite (local development) via sync SQLAlchemy
Controlled by DATABASE_URL environment variable.
"""

import os
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.observability.logger import get_logger
from db.models import Base

_log = get_logger("db.engine")

# --- Configuration ---
# Production: DATABASE_URL=postgresql+psycopg://user:pass@host:5432/sovereign_db
# Local Dev:  DATABASE_URL=sqlite:///stocks.db  (or unset for default)
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SQLITE_PATH = (PROJECT_ROOT / "runtime" / "stocks.db").resolve()
DEFAULT_SQLITE_PATH.parent.mkdir(parents=True, exist_ok=True)


def _normalize_database_url(raw_url: str) -> str:
    """Anchor file-based SQLite URLs before consumers resolve the database path."""
    url = make_url(raw_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return raw_url
    if url.database.startswith("file:") or Path(url.database).is_absolute():
        return raw_url
    relative = Path(url.database)
    base = DEFAULT_SQLITE_PATH.parent if len(relative.parts) == 1 else PROJECT_ROOT
    return url.set(database=(base / relative).resolve().as_posix()).render_as_string(hide_password=False)


DATABASE_URL = _normalize_database_url(os.getenv(
    "DATABASE_URL",
    f"sqlite:///{DEFAULT_SQLITE_PATH.as_posix()}",
))
IS_SQLITE = DATABASE_URL.startswith("sqlite")


# --- Engine Factory ---
def _build_engine():
    if IS_SQLITE:
        return create_engine(
            DATABASE_URL,
            connect_args={"check_same_thread": False, "timeout": 5},
            poolclass=StaticPool,
            echo=False,
        )
    else:
        return create_engine(
            DATABASE_URL,
            pool_size=10,
            max_overflow=20,
            pool_pre_ping=True,
            pool_recycle=3600,
            echo=False,
        )


engine = _build_engine()

from sqlalchemy import event  # noqa: E402


@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    if IS_SQLITE:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


def get_session():
    """Yield a database session (context-managed)."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def init_tables():
    """Create all tables from ORM models if they don't exist."""
    Base.metadata.create_all(bind=engine)
    if not IS_SQLITE:
        # Enable TimescaleDB hypertable on fundamentals_pit for time-series queries
        with engine.connect() as conn:
            try:
                conn.execute(
                    "SELECT create_hypertable('fundamentals_pit', 'created_at', "
                    "if_not_exists => TRUE, migrate_data => TRUE)"
                )
                conn.commit()
                _log.info("TimescaleDB hypertable enabled on fundamentals_pit.")
            except Exception as e:
                _log.warning(f"TimescaleDB hypertable setup skipped: {e}")
    _log.info(f"Database engine ready. Backend: {'PostgreSQL' if not IS_SQLITE else 'SQLite'}")


def get_engine_info() -> dict:
    """Return diagnostic info about the current database connection."""
    return {
        "url": DATABASE_URL.split("@")[-1] if "@" in DATABASE_URL else DATABASE_URL,
        "backend": "PostgreSQL/TimescaleDB" if not IS_SQLITE else "SQLite/WAL",
        "pool_size": engine.pool.size() if hasattr(engine.pool, "size") else "N/A",
    }
