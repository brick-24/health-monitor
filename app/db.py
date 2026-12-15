"""SQLAlchemy 2.0 database engine and session management."""

from __future__ import annotations

from collections.abc import Generator
import threading

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    """Base class for all ORM models."""


_lock = threading.Lock()
_current_url: str | None = None
_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def _attach_sqlite_pragmas(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.close()


def _build_engine(database_url: str) -> Engine:
    if database_url.startswith("sqlite"):
        engine = create_engine(
            database_url,
            connect_args={"check_same_thread": False},
        )
        _attach_sqlite_pragmas(engine)
        return engine
    engine_kwargs: dict[str, object] = {
        "pool_pre_ping": True,
        "pool_recycle": 240,
    }
    if database_url.startswith("postgresql+psycopg"):
        engine_kwargs["connect_args"] = {"prepare_threshold": None}
    return create_engine(database_url, **engine_kwargs)


def _ensure_engine_and_factory() -> tuple[Engine, sessionmaker[Session]]:
    global _current_url, _engine, _session_factory
    database_url = get_settings().database_url
    with _lock:
        if _engine is None or _session_factory is None or _current_url != database_url:
            if _engine is not None:
                _engine.dispose()
            _engine = _build_engine(database_url)
            _session_factory = sessionmaker(
                bind=_engine,
                autoflush=False,
                autocommit=False,
                expire_on_commit=False,
            )
            _current_url = database_url
        return _engine, _session_factory


def get_engine() -> Engine:
    """Return an Engine matching the current DATABASE_URL."""
    engine, _ = _ensure_engine_and_factory()
    return engine


def get_session_factory() -> sessionmaker[Session]:
    """Return a sessionmaker matching the current DATABASE_URL."""
    _, factory = _ensure_engine_and_factory()
    return factory


def init_db() -> None:
    """Initialize database tables for the current DATABASE_URL."""
    import app.models  # noqa: F401

    settings = get_settings()
    if (
        settings.database_url.startswith("postgresql")
        and settings.database_url_unpooled
        and settings.database_url_unpooled != settings.database_url
    ):
        direct_engine = _build_engine(settings.database_url_unpooled)
        try:
            Base.metadata.create_all(bind=direct_engine)
        finally:
            direct_engine.dispose()
        return

    engine = get_engine()
    Base.metadata.create_all(bind=engine)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a scoped SQLAlchemy Session."""
    factory = get_session_factory()
    db = factory()
    try:
        yield db
    finally:
        db.close()
