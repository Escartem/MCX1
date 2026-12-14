from __future__ import annotations

import re
from datetime import datetime, timezone

_CREATED = re.compile(r"(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2}),savedgame")
_SPECIAL = re.compile(r"\d+(OPTIONS|GENERIC),savedgame")


def format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def parse_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def format_local(dt: datetime | None) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M") if dt else "-"


def parse_created(file_name: str) -> datetime | None:
    m = _CREATED.fullmatch(file_name)
    if not m:
        return None
    try:
        return datetime(*map(int, m.groups()))
    except ValueError:
        return None


def format_created(file_name: str) -> str:
    dt = parse_created(file_name)
    return dt.strftime("%Y-%m-%d %H:%M") if dt else "-"


def is_special(file_name: str) -> bool:
    # Player settings or misc stuff goes into special worlds
    return bool(_SPECIAL.fullmatch(file_name))


def format_ago(dt: datetime) -> str:
    seconds = int((datetime.now(timezone.utc) - dt).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} day(s) ago"
