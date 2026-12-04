"""Peloton schedule CLI: time parsing and window checks (commands are added in later tasks)."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from peloton_graphql import WINDOW, time_views

__all__ = ["BadInput", "check_window", "parse_at", "time_views"]


class BadInput(ValueError):
    """User-facing input problem; the message is plain English an agent can relay."""


def parse_at(text: str, tz_name: str) -> datetime:
    """Parse 'YYYY-MM-DD HH:MM' (in tz_name) or ISO-8601 with offset/Z (used as given)."""
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise BadInput(f"unknown timezone {tz_name!r}") from None
    text = text.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise BadInput(
            f"cannot read {text!r} as a time; use 'YYYY-MM-DD HH:MM' ({tz_name}) or a full ISO-8601 timestamp with an offset"
        ) from None
    if parsed.tzinfo is not None:
        return parsed
    local = parsed.replace(tzinfo=tz, fold=0)
    roundtrip = local.astimezone(timezone.utc).astimezone(tz)
    if roundtrip.replace(tzinfo=None) != parsed:
        raise BadInput(f"{parsed:%Y-%m-%d %H:%M} does not exist in {tz_name} (clocks spring forward)")
    return local


def check_window(start: datetime, now: datetime) -> None:
    """Reject starts that are not in the future or are more than WINDOW ahead."""
    if start <= now:
        raise BadInput(f"{start.isoformat()} is in the past; pick a future time")
    if start > now + WINDOW:
        raise BadInput(
            f"{start.isoformat()} is more than {WINDOW.days} days ahead; "
            f"Peloton only allows scheduling up to {WINDOW.days} days out"
        )
