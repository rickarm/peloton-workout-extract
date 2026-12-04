"""Peloton schedule CLI: put classes on the Peloton schedule (add, list, move, remove).

Exit codes: 0 done and verified, 2 credentials, 3 Peloton refused or API error,
4 duplicate, 5 read-back did not confirm, 64 bad input (including bad flags). Every result is one JSON
object on stdout; progress text goes to stderr.
"""

import argparse
import json
import re
import sys
import time
import urllib.error
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from peloton_api import DEFAULT_CLASS_TZ, PelotonAPI, PelotonAPIError
from peloton_class_resolve import class_id_from_text
from peloton_graphql import (
    WINDOW,
    AuthError,
    ScheduleClient,
    ScheduleRefused,
    _parse,
    normalize_item,
    time_views,
)
from peloton_workout_ids import get_token

__all__ = ["BadInput", "check_window", "find_duplicate", "main", "parse_at", "time_views", "wait_for"]

WAIT_PAUSE = 1.0


class BadInput(ValueError):
    """User-facing input problem; the message is plain English an agent can relay."""


_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:00(\.0+)?)?(Z|[+-]\d{2}:?\d{2})?$")


def _auth_from_rest(e: PelotonAPIError) -> AuthError | None:
    """An AuthError when a REST failure was a 401/403, else None."""
    cause = e.__cause__
    if isinstance(cause, urllib.error.HTTPError) and cause.code in (401, 403):
        return AuthError(f"Peloton rejected the session (HTTP {cause.code}); run with --refresh-session")
    return None


def parse_at(text: str, tz_name: str) -> datetime:
    """Parse 'YYYY-MM-DD HH:MM' (in tz_name) or ISO-8601 with offset/Z (used as given).

    Date-only values, week dates and non-zero seconds are refused rather than rounded.
    """
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise BadInput(f"unknown timezone {tz_name!r}") from None
    text = text.strip()
    if not _AT_RE.match(text):
        raise BadInput(
            f"cannot read {text!r} as a time; use 'YYYY-MM-DD HH:MM' ({tz_name}) or "
            "'YYYY-MM-DDTHH:MM[:00]' with an optional offset or Z; date-only values and non-zero seconds are not accepted"
        )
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


def _now() -> datetime:
    return datetime.now(timezone.utc)


def make_clients(refresh: bool, headed: bool) -> tuple[ScheduleClient, PelotonAPI, str]:
    try:
        token = get_token(refresh, headed)
    except PelotonAPIError as e:
        raise AuthError(str(e)) from e
    api = PelotonAPI(token)
    try:
        user_id = api.user_id()
    except PelotonAPIError as e:
        raise (_auth_from_rest(e) or e) from e
    return ScheduleClient(token), api, user_id


def find_duplicate(items: list[dict], class_id: str, start: datetime, duration_s: int) -> dict | None:
    """First raw item for class_id starting within duration_s of start, else None.

    With no known duration (0 or missing) only an exactly equal start (to the second) counts.
    """
    for item in items:
        cls = item.get("pelotonClass") or {}
        if cls.get("classId") != class_id:
            continue
        gap = abs((_parse(item["scheduledStartTime"]) - start).total_seconds())
        if duration_s and duration_s > 0:
            if gap < duration_s:
                return item
        elif int(_parse(item["scheduledStartTime"]).timestamp()) == int(start.timestamp()):
            return item
    return None


def wait_for(
    predicate: Callable[[list[dict]], bool],
    fetch: Callable[[], list[dict]],
    tries: int = 5,
    pause: float = 1.0,
) -> list[dict] | None:
    """Poll fetch() until predicate(items) holds; None if it never does."""
    for attempt in range(tries):
        items = fetch()
        if predicate(items):
            return items
        if attempt < tries - 1 and pause:
            time.sleep(pause)
    return None


class _Exit(Exception):
    def __init__(self, code: int, err_code: str, message: str, item=None):
        super().__init__(message)
        self.code, self.err_code, self.message, self.item = code, err_code, message, item


def _result(action: str, dry_run: bool, *, item=None, items=None, error=None) -> dict:
    out = {"ok": error is None, "action": action, "dry_run": dry_run}
    if items is not None:
        out["items"] = items
    else:
        out["item"] = item
    out["error"] = error
    return out


def _fetch_window(client: ScheduleClient, user_id: str, now: datetime, days: int) -> list[dict]:
    return client.scheduled(user_id, now, now + timedelta(days=days))


def _cmd_list(args, now: datetime) -> tuple[int, dict, list | None]:
    client, _api, user_id = make_clients(args.refresh_session, args.headed)
    raw = _fetch_window(client, user_id, now, args.days)
    items = [normalize_item(r, args.timezone) for r in raw if r.get("isScheduled")]
    items.sort(key=lambda i: i["start_utc"])
    return 0, _result("list", False, items=items), items


def _cmd_add(args, now: datetime) -> tuple[int, dict, list | None]:
    try:
        class_id = class_id_from_text(args.cls)
    except ValueError as e:
        msg = str(e)
        if "--workout-id" in msg:
            msg = (
                f"that is a workout URL, not a class URL: {args.cls}. Resolve it to a class id first with "
                "peloton-class-resolve.sh --workout-id <url>, then pass that id to --class"
            )
        raise BadInput(msg) from None
    start = parse_at(args.at, args.timezone)
    check_window(start, now)

    client, api, user_id = make_clients(args.refresh_session, args.headed)
    try:
        ride = (api.ride_details(class_id) or {}).get("ride") or {}
    except PelotonAPIError as e:
        raise (_auth_from_rest(e) or e) from e
    duration_s = ride.get("duration") or 0
    existing = _fetch_window(client, user_id, now, WINDOW.days + 1)
    dup = find_duplicate(existing, class_id, start, duration_s)
    if dup:
        raise _Exit(4, "DUPLICATE", "this class is already scheduled at that time", normalize_item(dup, args.timezone))

    if args.dry_run:
        instructor = ride.get("instructor") or {}
        planned = {
            "class_id": class_id,
            "title": ride.get("title"),
            "instructor": instructor.get("name") if isinstance(instructor, dict) else None,
            "duration_min": round(duration_s / 60) if duration_s else None,
            **time_views(start, args.timezone),
        }
        return 0, _result("add", True, item=planned), None

    client.add(class_id, start)

    def landed(items: list[dict]) -> bool:
        return any(
            (i.get("pelotonClass") or {}).get("classId") == class_id
            and int(_parse(i["scheduledStartTime"]).timestamp()) == int(start.timestamp())
            for i in items
        )

    found = wait_for(landed, lambda: _fetch_window(client, user_id, now, WINDOW.days + 1), tries=5, pause=WAIT_PAUSE)
    if found is None:
        raise _Exit(5, "NOT_CONFIRMED", "Peloton accepted the add but the schedule does not show it yet; check before retrying")
    confirmed = next(i for i in found if (i.get("pelotonClass") or {}).get("classId") == class_id and int(_parse(i["scheduledStartTime"]).timestamp()) == int(start.timestamp()))
    return 0, _result("add", False, item=normalize_item(confirmed, args.timezone)), None


def _find_by_id(items: list[dict], scheduled_id: str) -> dict | None:
    return next((i for i in items if i.get("id") == scheduled_id and i.get("isScheduled", True)), None)


def _class_id_of(raw: dict) -> str | None:
    return (raw.get("pelotonClass") or {}).get("classId")


def _same_second(raw: dict, start: datetime) -> bool:
    return int(_parse(raw["scheduledStartTime"]).timestamp()) == int(start.timestamp())


def _cmd_move(args, now: datetime) -> tuple[int, dict, list | None]:
    start = parse_at(args.at, args.timezone)
    check_window(start, now)

    client, _api, user_id = make_clients(args.refresh_session, args.headed)
    fetch = lambda: _fetch_window(client, user_id, now, WINDOW.days + 1)  # noqa: E731
    current = _find_by_id(fetch(), args.scheduled_id)

    if args.dry_run:
        if current is None:
            raise _Exit(3, "CLASS_NOT_FOUND", "no scheduled class with that id; nothing to move")
        old = normalize_item(current, args.timezone)
        planned = {
            **old,
            **time_views(start, args.timezone),
            "previous_start_local": old["start_local"],
            "previous_start_utc": old["start_utc"],
        }
        return 0, _result("move", True, item=planned), None

    response = client.reschedule(args.scheduled_id, start)
    new_id = (response or {}).get("id")
    class_id = _class_id_of(current) if current else None
    class_id = class_id or _class_id_of(response or {})
    if not new_id and class_id is None:
        raise _Exit(5, "NOT_CONFIRMED", "Peloton accepted the move but returned no new id and the class is unknown, so it cannot be confirmed; run list before retrying")

    def matches(i: dict) -> bool:
        if new_id:
            return i.get("id") == new_id and _same_second(i, start)
        return _class_id_of(i) == class_id and _same_second(i, start)

    found = wait_for(lambda items: any(matches(i) for i in items), fetch, tries=5, pause=WAIT_PAUSE)
    if found is None:
        raise _Exit(5, "NOT_CONFIRMED", "Peloton accepted the move but the schedule does not show it yet; check before retrying")
    confirmed = next(i for i in found if matches(i))
    item = {**normalize_item(confirmed, args.timezone), "previous_scheduled_id": args.scheduled_id}
    return 0, _result("move", False, item=item), None


def _cmd_remove(args, now: datetime) -> tuple[int, dict, list | None]:
    client, _api, user_id = make_clients(args.refresh_session, args.headed)
    fetch = lambda: _fetch_window(client, user_id, now, WINDOW.days + 1)  # noqa: E731
    current = _find_by_id(fetch(), args.scheduled_id)
    item = normalize_item(current, args.timezone) if current else {"scheduled_id": args.scheduled_id}

    if args.dry_run:
        if current is None:
            raise _Exit(3, "CLASS_NOT_FOUND", "no scheduled class with that id; nothing to remove")
        return 0, _result("remove", True, item=item), None

    client.remove(args.scheduled_id)
    if current is None:
        raise _Exit(
            5,
            "NOT_CONFIRMED",
            "Peloton accepted the removal but the class was not on the schedule in the listed window, so the tool could not confirm it; run list to check",
            item,
        )
    item = {**item, "is_scheduled": False}
    gone = wait_for(lambda items: _find_by_id(items, args.scheduled_id) is None, fetch, tries=5, pause=WAIT_PAUSE)
    if gone is None:
        raise _Exit(5, "NOT_CONFIRMED", "Peloton accepted the removal but the class is still on the schedule; check before retrying")
    return 0, _result("remove", False, item=item), None


class _Parser(argparse.ArgumentParser):
    """Argparse that reports usage errors as BadInput so they stay in the JSON contract."""

    def error(self, message):
        raise BadInput(f"{message} (see --help)")


HELP_AT = (
    "'YYYY-MM-DD HH:MM' (wall clock in --timezone) or ISO-8601 with offset or Z; "
    "a date alone and seconds other than :00 are refused; must be in the future, within 14 days"
)


def build_parser() -> argparse.ArgumentParser:
    common = _Parser(add_help=False)
    common.add_argument("--timezone", default=DEFAULT_CLASS_TZ)
    common.add_argument("--refresh-session", action="store_true")
    common.add_argument("--headed", action="store_true")
    common.add_argument("--format", choices=["json", "jsonl"], default="json")
    parser = _Parser(prog="peloton-schedule", description="Manage the Peloton class schedule.")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", parents=[common], help="schedule a class")
    add.add_argument("--class", dest="cls", required=True, help="class URL or 32-hex class id")
    add.add_argument("--at", required=True, help=HELP_AT)
    add.add_argument("--dry-run", action="store_true")
    lst = sub.add_parser("list", parents=[common], help="list scheduled classes")
    lst.add_argument("--days", type=int, default=14)
    mv = sub.add_parser("move", parents=[common], help="move a scheduled class to another time")
    mv.add_argument("--scheduled-id", required=True, help="scheduled id from 'list' (a move returns a new id)")
    mv.add_argument("--at", required=True, help=HELP_AT)
    mv.add_argument("--dry-run", action="store_true")
    rm = sub.add_parser("remove", parents=[common], help="remove a class from the schedule")
    rm.add_argument("--scheduled-id", required=True)
    rm.add_argument("--dry-run", action="store_true")
    return parser


def _emit(payload: dict) -> None:
    print(json.dumps(payload))


def main(argv: list[str] | None = None) -> int:
    handlers = {"add": _cmd_add, "list": _cmd_list, "move": _cmd_move, "remove": _cmd_remove}
    argv_list = list(sys.argv[1:] if argv is None else argv)
    state = {"command": argv_list[0] if argv_list and argv_list[0] in handlers else "unknown", "dry": "--dry-run" in argv_list}

    def fail(code: int, err_code: str, message: str, item=None) -> int:
        _emit(_result(state["command"], state["dry"], item=item, items=[] if state["command"] == "list" else None,
                      error={"code": err_code, "message": message}))
        return code

    try:
        args = build_parser().parse_args(argv_list)
        state["command"] = args.command
        try:
            ZoneInfo(args.timezone)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise BadInput(f"unknown timezone {args.timezone!r}") from None
        if args.command == "list" and args.days < 1:
            raise BadInput("--days must be at least 1")
        handler = handlers[args.command]
        code, payload, items = handler(args, _now())
    except _Exit as e:
        return fail(e.code, e.err_code, e.message, e.item)
    except BadInput as e:
        return fail(64, "BAD_INPUT", str(e))
    except AuthError as e:
        return fail(2, "AUTH", str(e))
    except SystemExit as e:
        if e.code == 2:
            return fail(2, "AUTH", (
                "Peloton credentials are missing: PELOTON_EMAIL and PELOTON_PASSWORD are not set. "
                "The caller must inject them (for example with op run); "
                "--refresh-session --headed is only the fix for an expired session"
            ))
        raise
    except ScheduleRefused as e:
        return fail(3, e.code, e.message)
    except PelotonAPIError as e:
        return fail(3, "API_ERROR", str(e))
    except Exception as e:  # noqa: BLE001 - output must stay JSON whatever goes wrong
        return fail(3, "INTERNAL", f"{type(e).__name__}: {e}; a write may have landed, so run list before retrying")
    if args.command == "list" and args.format == "jsonl":
        for item in items or []:
            print(json.dumps(item))
    else:
        _emit(payload)
    return code


if __name__ == "__main__":
    sys.exit(main())
