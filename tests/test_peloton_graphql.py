"""Unit tests for the Peloton GraphQL schedule client. No network: urlopen is mocked."""

import copy
import io
import json
import sys
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import peloton_graphql as pg  # noqa: E402
from peloton_api import PelotonAPIError  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "schedule"
RIDE = "0123456789abcdef0123456789abcdef"
START = datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


class FakeResponse:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, body=b""):
    return urllib.error.HTTPError(pg.GATEWAY_URL, code, "err", {}, io.BytesIO(body))


def patch_urlopen(payload=None, error=None):
    captured = {}

    def fake(req, timeout=None):
        captured["req"] = req
        captured["timeout"] = timeout
        if error is not None:
            raise error
        return FakeResponse(payload)

    return mock.patch("urllib.request.urlopen", side_effect=fake), captured


def sent(captured):
    return json.loads(captured["req"].data)


def test_encode_decode_roundtrip():
    d = pg.decode_id(pg.encode_class_id(RIDE))
    assert d["ride_id"] == RIDE
    assert d["type"] == "on_demand"


def test_decode_garbage_returns_empty():
    assert pg.decode_id("not-base64!") == {}


def test_execute_sends_headers_and_body():
    p, cap = patch_urlopen({"data": {}})
    with p:
        pg.ScheduleClient("t").execute("Op", "query { x }", {"a": 1})
    req = cap["req"]
    assert req.get_header("Authorization") == "Bearer t"
    assert req.get_header("Peloton-platform") == "web"
    assert req.get_header("Content-type") == "application/json"
    assert sent(cap) == {"operationName": "Op", "query": "query { x }", "variables": {"a": 1}}


def test_execute_auth_error():
    p, _ = patch_urlopen(error=http_error(401))
    with p, pytest.raises(pg.AuthError) as e:
        pg.ScheduleClient("t").execute("Op", "q", {})
    assert "--refresh-session" in str(e.value)


def test_execute_graphql_errors():
    p, _ = patch_urlopen({"errors": [{"message": "boom"}]})
    with p, pytest.raises(PelotonAPIError, match="boom") as e:
        pg.ScheduleClient("t").execute("Op", "q", {})
    assert not isinstance(e.value, pg.AuthError)


def test_execute_http_400_with_errors_body():
    body = json.dumps({"errors": [{"message": "Cannot query field"}]}).encode()
    p, _ = patch_urlopen(error=http_error(400, body))
    with p, pytest.raises(PelotonAPIError, match="Cannot query field") as e:
        pg.ScheduleClient("t").execute("Op", "q", {})
    assert not isinstance(e.value, pg.AuthError)


@pytest.mark.parametrize(
    "name,call",
    [
        ("move_not_found.json", lambda c: c.reschedule("sid", START)),
        ("remove_not_found.json", lambda c: c.remove("sid")),
    ],
)
def test_refused_maps_error_union(name, call):
    p, _ = patch_urlopen(fixture(name))
    with p, pytest.raises(pg.ScheduleRefused) as e:
        call(pg.ScheduleClient("t"))
    assert e.value.code == "CLASS_NOT_FOUND"
    assert e.value.message


def test_add_uses_id_form():
    p, cap = patch_urlopen(fixture("add_ok.json"))
    with p:
        res = pg.ScheduleClient("t").add(RIDE, START)
    v = sent(cap)["variables"]
    assert v["id"] == (pg.encode_class_id(RIDE) if pg.ADD_ID_FORM == "encoded" else RIDE)
    assert v["startTime"] == "2026-12-05T15:00:00.000Z"
    assert res["scheduledStartTime"] == "2026-12-05T15:00:00.000Z"


def test_reschedule_and_remove_ok():
    p, cap = patch_urlopen(fixture("move_ok.json"))
    with p:
        res = pg.ScheduleClient("t").reschedule("sid", START)
    assert sent(cap)["variables"] == {"id": "sid", "startTime": "2026-12-05T15:00:00.000Z"}
    assert res["isScheduled"] is True
    p, cap = patch_urlopen(fixture("remove_ok.json"))
    with p:
        res = pg.ScheduleClient("t").remove("sid")
    assert sent(cap)["variables"] == {"id": "sid"}
    assert res["isScheduled"] is False


def test_scheduled_returns_raw_items():
    p, cap = patch_urlopen(fixture("list_ok.json"))
    with p:
        items = pg.ScheduleClient("t").scheduled("u1", START, START.replace(day=19))
    assert len(items) == 1 and items[0]["pelotonClass"]["classId"] == RIDE
    v = sent(cap)["variables"]
    assert v["id"] == "u1" and v["startTime"].endswith("Z") and v["endTime"].endswith("Z")
    p, _ = patch_urlopen(fixture("list_empty.json"))
    with p:
        assert pg.ScheduleClient("t").scheduled("u1", START, START) == []


def test_normalize_item():
    raw = fixture("add_ok.json")["data"]["addClassToSchedule"]
    raw["scheduledEndTime"] = "2026-12-05T15:45:00.000Z"
    n = pg.normalize_item(raw, "America/Los_Angeles")
    assert n["start_local"] == "2026-12-05 07:00 (PST)"
    assert n["start_utc"].endswith("Z")
    assert n["duration_min"] == 45
    assert n["class_id"] == RIDE
    assert n["title"] == "20 min Example Ride"
    assert n["instructor"] == "Example Instructor"
    assert n["discipline"] == "Cycling"
    assert n["scheduled_id"] == raw["id"]
    assert n["is_scheduled"] is True
    assert n["start_iso"].startswith("2026-12-05T07:00:00")


def test_normalize_item_missing_instructor():
    raw = copy.deepcopy(fixture("add_ok.json")["data"]["addClassToSchedule"])
    raw["pelotonClass"]["instructor"] = None
    assert pg.normalize_item(raw, "America/Los_Angeles")["instructor"] is None
    del raw["pelotonClass"]["instructor"]
    assert pg.normalize_item(raw, "America/Los_Angeles")["instructor"] is None


def test_execute_read_timeout_raises_api_error():
    class SlowResponse(FakeResponse):
        def read(self):
            raise TimeoutError("timed out")

    with mock.patch("urllib.request.urlopen", return_value=SlowResponse({})):
        with pytest.raises(PelotonAPIError, match="may or may not have landed") as e:
            pg.ScheduleClient("t").execute("Op", "q", {})
    assert not isinstance(e.value, pg.AuthError)


def test_scheduled_null_user_raises():
    p, _ = patch_urlopen({"data": {"user": None}})
    with p, pytest.raises(PelotonAPIError, match="user"):
        pg.ScheduleClient("t").scheduled("u1", START, START)


def test_scheduled_wrong_union_member_raises():
    p, _ = patch_urlopen({"data": {"user": {"scheduledClasses": {"__typename": "SomeError"}}}})
    with p, pytest.raises(PelotonAPIError, match="SomeError"):
        pg.ScheduleClient("t").scheduled("u1", START, START)


def test_scheduled_query_selects_typename():
    assert "__typename" in pg.Q_LIST
