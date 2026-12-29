import asyncio
import secrets
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from enum import Enum
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from user_agents import parse  # type: ignore[import-untyped]

from app.core.enums import UserRole
from app.core.logger import logger
from app.core.settings import settings
from app.db.models.otp_code import OtpCode
from app.db.models.session import Session
from app.db.models.user import User
from app.db.session import async_session
from app.schemas.auth import AuthorizedUser


async def cleanup_old_data() -> None:
    logger.info("Cleanup old database data")

    cutoff_sessions = datetime.now(UTC) - timedelta(
        days=settings.REFRESH_TOKEN_EXPIRES_DAYS
    )
    cutoff_otp = datetime.now(UTC) - timedelta(minutes=settings.OTP_TTL)

    try:
        async with async_session() as db, db.begin():
            await db.execute(
                delete(Session).where(Session.updated_at < cutoff_sessions)
            )
            await db.execute(delete(OtpCode).where(OtpCode.created_at < cutoff_otp))
    except Exception:
        logger.exception("Cleanup of old database data failed")


async def periodic_cleanup(interval_seconds: int = 3600) -> None:
    while True:
        await cleanup_old_data()
        await asyncio.sleep(interval_seconds)


def get_session_name_from_user_agent(request: Request) -> str:
    user_agent_str = request.headers.get("user-agent", "")
    user_agent = parse(user_agent_str)

    return str(user_agent).replace(" / ", ", ")


def generate_numeric_otp(n_digits: int) -> str:
    if n_digits <= 0:
        raise ValueError("n_digits must be positive")

    upper = 10**n_digits
    code = secrets.randbelow(upper)

    return f"{code:0{n_digits}d}"


async def update_user_bool_field(
    authorized_user: AuthorizedUser,
    user_id: int,
    db: AsyncSession,
    field_name: str,
    value: bool,
    error_msg: str,
) -> User:
    q = await db.execute(select(User).where(User.id == user_id))
    user = q.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if (
        user.role == UserRole.ADMIN or user.role == UserRole.GOD
    ) and authorized_user.role != UserRole.GOD:
        raise HTTPException(status_code=403, detail="Forbidden")

    current_value = getattr(user, field_name)
    if current_value == value:
        raise HTTPException(status_code=409, detail=error_msg)

    setattr(user, field_name, value)
    await db.commit()

    return user


_MISSING = object()


def _safe_getattr(obj: object, name: str) -> Any:
    """``getattr`` that returns ``_MISSING`` when reading the attribute raises anything.

    Some property getters raise more than ``AttributeError`` (e.g. a ``TypeError``
    because they build an object without its required arguments), and the walkers
    below read every attribute of arbitrary objects.
    """
    try:
        return getattr(obj, name)
    except Exception:  # noqa: BLE001 - a foreign property getter may raise anything
        return _MISSING


def _safe_hasattr(obj: object, name: str) -> bool:
    return _safe_getattr(obj, name) is not _MISSING


# Primitives contain no Telegram objects, and walking them is not harmless: ``float.imag``
# builds a *new* float on every access, so for a message carrying a float (a location, a venue)
# the attribute walks below never ended and failed with a RecursionError - the whole update
# was lost.
_ATOMIC = (str, bytes, bytearray, int, float, complex, date, dt_time, timedelta, Enum)


def find_instances[FindType](
    obj: object, target_type: type[FindType], seen: set[int] | None = None
) -> list[FindType]:
    if seen is None:
        seen = set()

    obj_id = id(obj)
    if obj_id in seen:
        return []

    seen.add(obj_id)
    found: list[FindType] = []

    if obj is None or isinstance(obj, _ATOMIC):
        return found

    # If the object itself is the type we want
    if isinstance(obj, target_type):
        found.append(obj)

    # Explore attributes
    if isinstance(obj, dict):
        for value in obj.values():
            found.extend(find_instances(value, target_type, seen))

    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            found.extend(find_instances(item, target_type, seen))

    else:
        # Inspect object attributes (ignore private/internal)
        for attr in dir(obj):
            if attr.startswith("_"):
                continue

            value = _safe_getattr(obj, attr)
            if value is _MISSING:
                continue

            found.extend(find_instances(value, target_type, seen))

    return found


def find_objects_with_attributes(
    obj: object, required_attrs: Iterable[str], seen: set[int] | None = None
) -> list[object]:
    if seen is None:
        seen = set()

    obj_id = id(obj)
    if obj_id in seen:
        return []

    seen.add(obj_id)
    results: list[object] = []

    if obj is None or isinstance(obj, _ATOMIC):
        return results

    # Use _safe_hasattr so that property getters raising TypeError (e.g. when a
    # Telegram data-class constructor is triggered without required arguments) do
    # not propagate out and abort the entire traversal.
    if all(_safe_hasattr(obj, attr) for attr in required_attrs):
        results.append(obj)

    if isinstance(obj, dict):
        for v in obj.values():
            results.extend(find_objects_with_attributes(v, required_attrs, seen))

    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            results.extend(find_objects_with_attributes(item, required_attrs, seen))

    else:
        # Inspect object attributes (ignore private/internal)
        for attr in dir(obj):
            if attr.startswith("_"):
                continue

            value = _safe_getattr(obj, attr)
            if value is _MISSING:
                continue

            results.extend(find_objects_with_attributes(value, required_attrs, seen))

    return results


def deduplicate[DeduplicateType](
    objects: list[DeduplicateType], field_name: str
) -> dict[Any, DeduplicateType]:
    unique: dict[Any, DeduplicateType] = {}
    for obj in objects:
        try:
            key = getattr(obj, field_name)
        except AttributeError:
            # Skip objects that lack any of the fields
            continue

        if key not in unique:
            unique[key] = obj

    return unique


def deduplicate_compound[DeduplicateType](
    objects: list[DeduplicateType], field_names: Iterable[str]
) -> dict[tuple[Any, ...], DeduplicateType]:
    unique: dict[tuple[Any, ...], DeduplicateType] = {}
    for obj in objects:
        try:
            key = tuple(getattr(obj, f) for f in field_names)
        except AttributeError:
            # Skip objects that lack any of the fields
            continue

        if key not in unique:
            unique[key] = obj

    return unique


def remove_fields(
    data: dict[str, Any],
    exclude: Iterable[str] | None = None,
    exclude_nested: Iterable[str] | None = None,
) -> dict[str, Any]:
    if exclude:
        for item in exclude:
            data.pop(item, None)

    if not exclude_nested:
        return data

    def recurse(value: Any) -> Any:
        if isinstance(value, dict):
            for key in list(value.keys()):
                if key in exclude_nested:
                    del value[key]
                else:
                    value[key] = recurse(value[key])
        elif isinstance(value, list):
            return [recurse(v) for v in value]

        return value

    recurse(data)  # edits the dicts in place

    return data
