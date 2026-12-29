"""``INSERT ... ON CONFLICT`` for the two databases the app supports."""

from collections.abc import Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession


def dialect_insert(db: AsyncSession) -> Callable[..., Any]:
    """The ``insert`` construct of the session's dialect (it has ``on_conflict_*``)."""
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        return pg_insert

    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        return sqlite_insert

    # pragma: no cover - the app only supports these two
    raise NotImplementedError(f"Unsupported database dialect: {dialect}")
