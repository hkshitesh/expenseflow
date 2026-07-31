"""Database wiring for ExpenseFlow.

Provides the SQLAlchemy engine, a ``SessionLocal`` factory, the declarative
``Base``, a ``get_db`` FastAPI dependency, and ``init_db`` to create tables.

Per project conventions the database lives in a local SQLite file
(``expenseflow.db``) for the PoC. The connection URL is read from the
``DATABASE_URL`` environment variable (via python-dotenv) and falls back to the
local file if unset. No secrets are hardcoded.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

load_dotenv()

# SQLite file in the project root by default; overridable via env for tests.
DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite:///expenseflow.db")

# check_same_thread=False is required so the SQLite connection can be shared
# across FastAPI's worker threads. It only applies to the sqlite dialect.
_connect_args: dict[str, object] = (
    {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
)

engine: Engine = create_engine(DATABASE_URL, connect_args=_connect_args, future=True)

SessionLocal: sessionmaker[Session] = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
    future=True,
)


class Base(DeclarativeBase):
    """Declarative base class shared by every ORM model."""


def get_db() -> Iterator[Session]:
    """Yield a database session for the lifetime of a single request.

    Intended for use as a FastAPI dependency::

        @router.get("/expenses")
        def list_expenses(db: Session = Depends(get_db)) -> list[ExpenseOut]:
            ...

    The session is always closed when the request finishes, even on error.
    """
    db: Session = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Create all tables registered on ``Base.metadata``.

    Models are imported here (not at module top level) so importing ``db`` never
    depends on ``models`` — the import side effect registers each mapped class on
    ``Base.metadata`` before ``create_all`` runs. Safe to call repeatedly:
    ``create_all`` skips tables that already exist.
    """
    from app import models  # noqa: F401  (registers models on Base.metadata)

    Base.metadata.create_all(bind=engine)
