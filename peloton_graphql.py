"""Peloton GraphQL gateway client for the class schedule.

Findings behind these constants and documents (endpoint, schema traps, encoded
class id, timestamp format, error codes) are recorded in CLAUDE.md under
"Scheduling (GraphQL gateway)". Auth is the same Auth0 bearer token the REST
client uses.
"""

import base64
import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from peloton_api import USER_AGENT, PelotonAPIError

GATEWAY_URL = "https://gql-graphql-gateway.prod.k8s.onepeloton.com/graphql"

# Constants from the live spike.
ADD_ID_FORM = "encoded"  # AddClassToSchedule.$id takes the base64 class id
REMOVED_SHOWS_UNSCHEDULED = False  # removed items vanish from the list
WINDOW = timedelta(days=14)  # enforced by us only; the server allows more
MINUTE_STEP = None  # any minute is accepted

_ITEM = """id isScheduled pelotonId scheduleSource scheduledStartTime scheduledEndTime
pelotonClass { id classId title fitnessDiscipline { slug displayName } ... on OnDemandInstructorClass { instructor { name } } ... on LiveClass { instructor { name } } }"""
_ERRS = """... on ScheduledClassDoesNotExistError { code message }
... on CannotScheduleClassError { code message }"""

Q_LIST = "query UserScheduledClasses($id: ID!, $startTime: DateTime!, $endTime: DateTime!) { user(id: $id) { scheduledClasses(input: {startTime: $startTime, endTime: $endTime}) { __typename ... on ScheduledClassList { scheduledClasses { %s } } } } }" % _ITEM
Q_ADD = "mutation AddClassToSchedule($id: ID!, $startTime: DateTime!) { addClassToSchedule(scheduledClassInput: {id: $id, scheduledStartTime: $startTime}) { ... on ScheduledClass { %s } %s } }" % (_ITEM, _ERRS)
Q_MOVE = "mutation RescheduleClass($id: ID!, $startTime: DateTime!) { rescheduleClass(rescheduleClassInput: {id: $id, scheduledStartTime: $startTime}) { ... on ScheduledClass { %s } %s } }" % (_ITEM, _ERRS)
Q_RM = "mutation RemoveClassFromSchedule($id: String!) { removeClassFromSchedule(scheduledClassId: $id) { ... on ScheduledClass { id isScheduled } %s } }" % _ERRS


class AuthError(PelotonAPIError):
    """The gateway rejected the token (HTTP 401/403)."""


class ScheduleRefused(PelotonAPIError):
    """A mutation returned an error-union member (e.g. CLASS_NOT_FOUND)."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def encode_class_id(ride_id: str) -> str:
    payload = {"home_peloton_id": None, "ride_id": ride_id, "studio_peloton_id": None, "type": "on_demand"}
    return base64.b64encode(json.dumps(payload).encode()).decode()


def decode_id(opaque: str) -> dict:
    """Decode an opaque Peloton id to its JSON dict; {} when undecodable."""
    try:
        out = json.loads(base64.b64decode(opaque, validate=True))
    except (ValueError, TypeError):
        return {}
    return out if isinstance(out, dict) else {}


def _fmt(dt: datetime) -> str:
    """ISO UTC with milliseconds, e.g. 2026-12-05T15:00:00.000Z."""
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def time_views(start: datetime, tz_name: str) -> dict:
    """The three string forms of a start time: local, local ISO, and UTC."""
    local = start.astimezone(ZoneInfo(tz_name))
    return {
        "start_local": f"{local:%Y-%m-%d %H:%M} ({local.tzname()})",
        "start_iso": local.isoformat(),
        "start_utc": _fmt(start),
    }


def normalize_item(raw: dict, tz_name: str) -> dict:
    cls = raw.get("pelotonClass") or {}
    start = _parse(raw["scheduledStartTime"])
    end = _parse(raw["scheduledEndTime"])
    return {
        "scheduled_id": raw.get("id"),
        "class_id": cls.get("classId"),
        "title": cls.get("title"),
        "instructor": (cls.get("instructor") or {}).get("name"),
        "discipline": (cls.get("fitnessDiscipline") or {}).get("displayName"),
        "duration_min": int((end - start).total_seconds() // 60),
        **time_views(start, tz_name),
        "is_scheduled": bool(raw.get("isScheduled")),
    }


def _first_error(body) -> str | None:
    if isinstance(body, dict) and isinstance(body.get("errors"), list) and body["errors"]:
        first = body["errors"][0]
        return str(first.get("message", first)) if isinstance(first, dict) else str(first)
    return None


class ScheduleClient:
    def __init__(self, token: str, timeout: int = 30):
        self.token = token
        self.timeout = timeout

    def execute(self, op: str, query: str, variables: dict) -> dict:
        req = urllib.request.Request(
            GATEWAY_URL,
            data=json.dumps({"operationName": op, "query": query, "variables": variables}).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Peloton-Platform": "web",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise AuthError(
                    f"Peloton gateway rejected the token (HTTP {e.code}); run with --refresh-session"
                ) from e
            try:
                msg = _first_error(json.loads(e.read()))
            except (ValueError, OSError):
                msg = None
            raise PelotonAPIError(f"Peloton gateway HTTP {e.code}: {msg or e.reason}") from e
        except urllib.error.URLError as e:
            raise PelotonAPIError(f"Peloton gateway unreachable: {e.reason}") from e
        except ValueError as e:
            raise PelotonAPIError("Peloton gateway returned non-JSON") from e
        except (TimeoutError, OSError) as e:
            raise PelotonAPIError(
                f"Peloton gateway request timed out or failed ({e}); "
                "a write may or may not have landed, so check the schedule before retrying"
            ) from e
        msg = _first_error(body)
        if msg:
            raise PelotonAPIError(f"Peloton gateway error: {msg}")
        return body

    def _mutate(self, op: str, query: str, variables: dict, field: str) -> dict:
        result = (self.execute(op, query, variables).get("data") or {}).get(field)
        if not isinstance(result, dict):
            raise PelotonAPIError(f"Peloton gateway returned no result for {field}")
        if "code" in result:
            raise ScheduleRefused(result["code"], result.get("message", ""))
        return result

    def scheduled(self, user_id: str, start: datetime, end: datetime) -> list[dict]:
        body = self.execute("UserScheduledClasses", Q_LIST, {"id": user_id, "startTime": _fmt(start), "endTime": _fmt(end)})
        user = (body.get("data") or {}).get("user")
        if not isinstance(user, dict):
            raise PelotonAPIError("Peloton gateway returned no user for the schedule query; cannot read the schedule")
        sc = user.get("scheduledClasses")
        if not isinstance(sc, dict) or "scheduledClasses" not in sc:
            kind = sc.get("__typename") if isinstance(sc, dict) else None
            raise PelotonAPIError(f"Peloton gateway returned {kind or 'an unexpected result'} instead of a schedule list")
        return sc["scheduledClasses"] or []

    def add(self, ride_id: str, start: datetime) -> dict:
        cid = encode_class_id(ride_id) if ADD_ID_FORM == "encoded" else ride_id
        return self._mutate("AddClassToSchedule", Q_ADD, {"id": cid, "startTime": _fmt(start)}, "addClassToSchedule")

    def reschedule(self, scheduled_id: str, start: datetime) -> dict:
        return self._mutate("RescheduleClass", Q_MOVE, {"id": scheduled_id, "startTime": _fmt(start)}, "rescheduleClass")

    def remove(self, scheduled_id: str) -> dict:
        return self._mutate("RemoveClassFromSchedule", Q_RM, {"id": scheduled_id}, "removeClassFromSchedule")
