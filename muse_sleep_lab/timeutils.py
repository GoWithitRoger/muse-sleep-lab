"""Time helpers shared by recorders, storage, and MNE export."""

from __future__ import annotations

from datetime import datetime, timezone


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def ensure_utc_datetime(value: str | datetime) -> datetime:
    if isinstance(value, str):
        dt = datetime.fromisoformat(value)
    else:
        dt = value
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def local_session_stamp(now: datetime | None = None) -> str:
    dt = now or datetime.now().astimezone()
    return dt.strftime("%Y%m%d-%H%M%S")
