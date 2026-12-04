"""CLI tests for peloton-schedule add, list, move and remove. No network: make_clients is patched."""

import copy
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import peloton_schedule as ps  # noqa: E402
from peloton_api import PelotonAPIError  # noqa: E402
from peloton_graphql import AuthError, ScheduleRefused  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "schedule"
CLASS_ID = "0123456789abcdef0123456789abcdef"
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
AT = "2026-12-06T15:07:00Z"  # same minute as the list_ok fixture item
NEW_AT = "2026-12-07T16:00:00Z"
ITEM_ID = json.loads((FIXTURES / "list_ok.json").read_text())["data"]["user"]["scheduledClasses"]["scheduledClasses"][0]["id"]


def raw_items():
    return copy.deepcopy(json.loads((FIXTURES / "list_ok.json").read_text())["data"]["user"]["scheduledClasses"]["scheduledClasses"])


class FakeSchedule:
    def __init__(self, items=None, add_lands=True, add_error=None):
        self.items = items if items is not None else []
        self.add_lands = add_lands
        self.add_error = add_error
        self.add_calls = []
        self.move_calls = []
        self.remove_calls = []
        self.move_lands = True
        self.remove_lands = True

    def scheduled(self, user_id, start, end):
        return copy.deepcopy(self.items)

    def add(self, ride_id, start):
        self.add_calls.append((ride_id, start))
        if self.add_error:
            raise self.add_error
        item = raw_items()[0]
        item["scheduledStartTime"] = start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if self.add_lands:
            self.items.append(item)
        return item


    def _find(self, scheduled_id):
        for i in self.items:
            if i["id"] == scheduled_id:
                return i
        raise ScheduleRefused("CLASS_NOT_FOUND", "no such scheduled class")

    def reschedule(self, scheduled_id, start):
        self.move_calls.append((scheduled_id, start))
        old = self._find(scheduled_id)
        new = copy.deepcopy(old)
        new["id"] = "NEWID" + scheduled_id[5:]
        new["scheduledStartTime"] = start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if self.move_lands:
            self.items[self.items.index(old)] = new
        return new

    def remove(self, scheduled_id):
        self.remove_calls.append(scheduled_id)
        old = self._find(scheduled_id)
        if self.remove_lands:
            self.items.remove(old)
        return {"id": scheduled_id, "isScheduled": False}


class FakeApi:
    def __init__(self, error=None, duration=1200):
        self.error = error
        self.duration = duration

    def ride_details(self, class_id):
        if self.error:
            raise self.error
        return {"ride": {"title": "20 min Example Ride", "duration": self.duration, "instructor": {"name": "Example Instructor"}}}


@pytest.fixture(autouse=True)
def fixed_clock():
    with mock.patch.object(ps, "_now", return_value=NOW), mock.patch.object(ps, "WAIT_PAUSE", 0):
        yield


def run(argv, client=None, api=None, capsys=None):
    client = client or FakeSchedule()
    api = api or FakeApi()
    with mock.patch.object(ps, "make_clients", return_value=(client, api, "user1")):
        code = ps.main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip().startswith("{") else out


def test_list_outputs_only_scheduled_items(capsys):
    items = raw_items()
    hidden = copy.deepcopy(items[0])
    hidden["isScheduled"] = False
    code, out = run(["list"], FakeSchedule(items + [hidden]), capsys=capsys)
    assert code == 0
    assert out["ok"] is True and out["action"] == "list"
    assert len(out["items"]) == 1


def test_list_jsonl(capsys):
    code, out = run(["list", "--format", "jsonl"], FakeSchedule(raw_items()), capsys=capsys)
    assert code == 0
    assert out["class_id"] == CLASS_ID and "items" not in out  # one bare item per line


def test_add_happy_path_verified(capsys):
    client = FakeSchedule()
    code, out = run(["add", "--class", CLASS_ID, "--at", AT], client, capsys=capsys)
    assert code == 0
    assert len(client.add_calls) == 1
    assert out["ok"] is True and out["item"]["title"]


def test_add_duplicate_returns_existing(capsys):
    client = FakeSchedule(raw_items())
    code, out = run(["add", "--class", CLASS_ID, "--at", "2026-12-06T15:10:00Z"], client, capsys=capsys)
    assert code == 4
    assert client.add_calls == []
    assert out["error"]["code"] == "DUPLICATE"
    assert out["item"]["class_id"] == CLASS_ID


def test_add_dry_run_sends_no_mutation(capsys):
    client = FakeSchedule()
    code, out = run(["add", "--class", CLASS_ID, "--at", AT, "--dry-run"], client, capsys=capsys)
    assert code == 0
    assert out["dry_run"] is True and out["item"]["class_id"] == CLASS_ID
    assert client.add_calls == []


def test_add_refused_exit_3(capsys):
    client = FakeSchedule(add_error=ScheduleRefused("X", "msg"))
    code, out = run(["add", "--class", CLASS_ID, "--at", AT], client, capsys=capsys)
    assert code == 3
    assert out["error"]["code"] == "X"


def test_add_readback_missing_exit_5(capsys):
    client = FakeSchedule(add_lands=False)
    code, out = run(["add", "--class", CLASS_ID, "--at", AT], client, capsys=capsys)
    assert code == 5
    assert out["error"]["code"] == "NOT_CONFIRMED"


def test_add_rejects_workout_url(capsys):
    url = "https://members.onepeloton.com/profile/workouts/" + CLASS_ID
    with mock.patch.object(ps, "make_clients", side_effect=AssertionError("network")):
        code = ps.main(["add", "--class", url, "--at", AT])
    out = json.loads(capsys.readouterr().out)
    assert code == 64
    assert "workout URL" in out["error"]["message"]
    assert out["error"]["code"] == "BAD_INPUT"


def test_add_bad_class_id_exit_3(capsys):
    code, out = run(["add", "--class", CLASS_ID, "--at", AT], api=FakeApi(PelotonAPIError("nope")), capsys=capsys)
    assert code == 3
    assert out["error"]["code"] == "API_ERROR"


@pytest.mark.parametrize("exc", [AuthError("bad token"), SystemExit(2)])
def test_auth_error_exit_2(exc, capsys):
    with mock.patch.object(ps, "make_clients", side_effect=exc):
        code = ps.main(["list"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2
    assert out["error"]["code"] == "AUTH"


def test_find_duplicate_boundary():
    item = ps.normalize_item(raw_items()[0], "America/Los_Angeles") | {}
    start = datetime(2026, 12, 6, 15, 7, tzinfo=timezone.utc)
    near = datetime(2026, 12, 6, 15, 26, tzinfo=timezone.utc)
    far = datetime(2026, 12, 6, 15, 27, tzinfo=timezone.utc)
    assert item["class_id"] == CLASS_ID
    assert ps.find_duplicate(raw_items(), CLASS_ID, near, 1200) is not None
    assert ps.find_duplicate(raw_items(), CLASS_ID, far, 1200) is None
    assert ps.find_duplicate(raw_items(), "f" * 32, start, 1200) is None


def test_wait_for_retries():
    calls = iter([[], [], [1]])
    assert ps.wait_for(lambda x: bool(x), lambda: next(calls), tries=5, pause=0) == [1]
    assert ps.wait_for(lambda x: False, lambda: [], tries=2, pause=0) is None


def test_add_duplicate_when_duration_missing(capsys):
    client = FakeSchedule(raw_items())
    code, out = run(["add", "--class", CLASS_ID, "--at", AT], client, FakeApi(duration=0), capsys=capsys)
    assert code == 4 and client.add_calls == []
    assert out["error"]["code"] == "DUPLICATE"
    code, out = run(["add", "--class", CLASS_ID, "--at", "2026-12-06T15:08:00Z"], FakeSchedule(raw_items()), FakeApi(duration=0), capsys=capsys)
    assert code == 0  # different start, no duration: not a duplicate


def test_unexpected_exception_prints_json_exit_3(capsys):
    bad = raw_items()
    del bad[0]["scheduledStartTime"]
    code, out = run(["list"], FakeSchedule(bad), capsys=capsys)
    assert code == 3
    assert out["ok"] is False and out["error"]["code"] == "INTERNAL"
    assert "KeyError" in out["error"]["message"]


def test_stray_value_error_is_not_bad_input(capsys):
    bad = raw_items()
    bad[0]["scheduledStartTime"] = "not a time"
    code, out = run(["list"], FakeSchedule(bad), capsys=capsys)
    assert code == 3
    assert out["error"]["code"] == "INTERNAL"
    assert "ValueError" in out["error"]["message"]


def test_move_verified_reports_live_id(capsys):
    client = FakeSchedule(raw_items())
    code, out = run(["move", "--scheduled-id", ITEM_ID, "--at", NEW_AT], client, capsys=capsys)
    assert code == 0
    assert len(client.move_calls) == 1
    assert out["action"] == "move" and out["ok"] is True
    assert out["item"]["scheduled_id"] == "NEWID" + ITEM_ID[5:]
    assert out["item"]["previous_scheduled_id"] == ITEM_ID
    assert out["item"]["class_id"] == CLASS_ID


def test_move_unknown_id_exit_3(capsys):
    client = FakeSchedule([])
    code, out = run(["move", "--scheduled-id", "nope", "--at", NEW_AT], client, capsys=capsys)
    assert code == 3
    assert out["error"]["code"] == "CLASS_NOT_FOUND"
    assert len(client.move_calls) == 1  # still sent so Peloton's error passes through


def test_move_window_checked_locally(capsys):
    client = FakeSchedule(raw_items())
    code, out = run(["move", "--scheduled-id", ITEM_ID, "--at", "2026-12-24T16:00:00Z"], client, capsys=capsys)
    assert code == 64
    assert client.move_calls == []
    with mock.patch.object(ps, "make_clients", side_effect=AssertionError("network")):
        assert ps.main(["move", "--scheduled-id", ITEM_ID, "--at", "2026-12-24T16:00:00Z"]) == 64


def test_move_readback_missing_exit_5(capsys):
    client = FakeSchedule(raw_items())
    client.move_lands = False
    code, out = run(["move", "--scheduled-id", ITEM_ID, "--at", NEW_AT], client, capsys=capsys)
    assert code == 5
    assert out["error"]["code"] == "NOT_CONFIRMED"


def test_remove_verified_gone(capsys):
    client = FakeSchedule(raw_items())
    code, out = run(["remove", "--scheduled-id", ITEM_ID], client, capsys=capsys)
    assert code == 0
    assert client.remove_calls == [ITEM_ID]
    assert out["item"]["scheduled_id"] == ITEM_ID and out["item"]["title"]


def test_remove_unknown_id_exit_3(capsys):
    code, out = run(["remove", "--scheduled-id", "nope"], FakeSchedule([]), capsys=capsys)
    assert code == 3
    assert out["error"]["code"] == "CLASS_NOT_FOUND"


def test_remove_still_present_exit_5(capsys):
    client = FakeSchedule(raw_items())
    client.remove_lands = False
    code, out = run(["remove", "--scheduled-id", ITEM_ID], client, capsys=capsys)
    assert code == 5
    assert out["error"]["code"] == "NOT_CONFIRMED"


def test_move_and_remove_dry_run_send_nothing(capsys):
    client = FakeSchedule(raw_items())
    code, out = run(["move", "--scheduled-id", ITEM_ID, "--at", NEW_AT, "--dry-run"], client, capsys=capsys)
    assert code == 0 and out["dry_run"] is True and out["item"]["scheduled_id"] == ITEM_ID
    code, out = run(["remove", "--scheduled-id", ITEM_ID, "--dry-run"], client, capsys=capsys)
    assert code == 0 and out["dry_run"] is True and out["item"]["scheduled_id"] == ITEM_ID
    assert client.move_calls == [] and client.remove_calls == []
    for cmd in (["move", "--at", NEW_AT], ["remove"]):
        code, out = run(cmd[:1] + ["--scheduled-id", "nope"] + cmd[1:] + ["--dry-run"], client, capsys=capsys)
        assert code == 3 and out["error"]["code"] == "CLASS_NOT_FOUND"
    assert client.move_calls == [] and client.remove_calls == []


# ---- final-review fixes ----

def _main_json(argv, capsys):
    with mock.patch.object(ps, "make_clients", side_effect=AssertionError("network")):
        code = ps.main(argv)
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    "argv",
    [
        ["add", "--class", CLASS_ID],
        ["bogus"],
        ["list", "--days", "abc"],
        ["list", "--nope"],
        [],
    ],
)
def test_argparse_errors_are_json_exit_64(argv, capsys):
    code, out = _main_json(argv, capsys)
    assert code == 64
    assert out["ok"] is False and out["error"]["code"] == "BAD_INPUT"


def test_help_still_exits_zero(capsys):
    with pytest.raises(SystemExit) as e:
        ps.main(["--help"])
    assert e.value.code == 0


def test_rest_401_is_auth_exit_2(capsys):
    import urllib.error

    err = PelotonAPIError("HTTP 401")
    err.__cause__ = urllib.error.HTTPError("u", 401, "x", {}, None)

    class Api:
        def user_id(self):
            raise err

    with mock.patch.object(ps, "get_token", return_value="tok"), mock.patch.object(ps, "PelotonAPI", return_value=Api()):
        code = ps.main(["list"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and out["error"]["code"] == "AUTH"
    assert "--refresh-session" in out["error"]["message"]


def test_rest_500_stays_api_error(capsys):
    import urllib.error

    err = PelotonAPIError("HTTP 500")
    err.__cause__ = urllib.error.HTTPError("u", 500, "x", {}, None)

    class Api:
        def user_id(self):
            raise err

    with mock.patch.object(ps, "get_token", return_value="tok"), mock.patch.object(ps, "PelotonAPI", return_value=Api()):
        code = ps.main(["list"])
    assert code == 3
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "API_ERROR"


def test_ride_details_403_is_auth_exit_2(capsys):
    import urllib.error

    err = PelotonAPIError("HTTP 403")
    err.__cause__ = urllib.error.HTTPError("u", 403, "x", {}, None)
    code, out = run(["add", "--class", CLASS_ID, "--at", AT], api=FakeApi(err), capsys=capsys)
    assert code == 2 and out["error"]["code"] == "AUTH"


@pytest.mark.parametrize("at", ["2026-12-06", "2026-12-06T15:07:30Z", "2026-W49-6T15:07", "2026-12-06 15:07:30"])
def test_add_rejects_loose_times(at, capsys):
    code, out = _main_json(["add", "--class", CLASS_ID, "--at", at], capsys)
    assert code == 64 and out["error"]["code"] == "BAD_INPUT"


def test_workout_url_message_points_to_resolver(capsys):
    url = "https://members.onepeloton.com/profile/workouts/" + CLASS_ID
    code, out = _main_json(["add", "--class", url, "--at", AT], capsys)
    assert code == 64
    assert "--workout-id" in out["error"]["message"] and "peloton-class-resolve.sh" in out["error"]["message"]
    assert "Pass it with --workout-id instead" not in out["error"]["message"]


def test_bad_timezone_on_list_is_64(capsys):
    code, out = _main_json(["list", "--timezone", "Mars/Olympus"], capsys)
    assert code == 64 and out["error"]["code"] == "BAD_INPUT"


@pytest.mark.parametrize("days", ["0", "-3"])
def test_days_must_be_positive(days, capsys):
    code, out = _main_json(["list", "--days", days], capsys)
    assert code == 64 and out["error"]["code"] == "BAD_INPUT"


def test_remove_item_reports_not_scheduled(capsys):
    code, out = run(["remove", "--scheduled-id", ITEM_ID], FakeSchedule(raw_items()), capsys=capsys)
    assert code == 0 and out["item"]["is_scheduled"] is False


def test_add_dry_run_uses_normal_keys(capsys):
    code, out = run(["add", "--class", CLASS_ID, "--at", AT, "--dry-run"], capsys=capsys)
    item = out["item"]
    assert code == 0 and "planned" not in item
    for k in ("class_id", "title", "instructor", "duration_min", "start_local", "start_iso", "start_utc"):
        assert k in item
    assert item["class_id"] == CLASS_ID


def test_move_dry_run_uses_normal_keys(capsys):
    code, out = run(["move", "--scheduled-id", ITEM_ID, "--at", NEW_AT, "--dry-run"], FakeSchedule(raw_items()), capsys=capsys)
    item = out["item"]
    assert code == 0 and "planned_start" not in item
    assert item["scheduled_id"] == ITEM_ID and item["class_id"] == CLASS_ID
    assert item["start_utc"] == "2026-12-07T16:00:00.000Z"
    assert item["previous_start_utc"] == "2026-12-06T15:07:00.000Z"
    assert "previous_start_local" in item


def test_internal_error_code(capsys):
    bad = raw_items()
    del bad[0]["scheduledStartTime"]
    code, out = run(["list"], FakeSchedule(bad), capsys=capsys)
    assert code == 3 and out["error"]["code"] == "INTERNAL"
    assert "list" in out["error"]["message"]


def test_missing_credentials_message_names_env_vars(capsys):
    with mock.patch.object(ps, "make_clients", side_effect=SystemExit(2)):
        code = ps.main(["list"])
    msg = json.loads(capsys.readouterr().out)["error"]["message"]
    assert code == 2 and "PELOTON_EMAIL" in msg and "PELOTON_PASSWORD" in msg


# ---- cleanup: move read-back by new id, remove of an unseen id, --at help ----
def test_move_preexisting_same_class_at_new_start_is_not_confirmation(capsys):
    decoy = raw_items()[0]
    decoy["id"] = "DECOY" + ITEM_ID[5:]
    decoy["scheduledStartTime"] = "2026-12-07T16:00:00.000Z"
    client = FakeSchedule(raw_items() + [decoy])
    client.move_lands = False
    code, out = run(["move", "--scheduled-id", ITEM_ID, "--at", NEW_AT], client, capsys=capsys)
    assert code == 5
    assert out["error"]["code"] == "NOT_CONFIRMED"


def test_move_normal_reports_new_id_with_decoy_present(capsys):
    decoy = raw_items()[0]
    decoy["id"] = "DECOY" + ITEM_ID[5:]
    decoy["scheduledStartTime"] = "2026-12-07T16:00:00.000Z"
    client = FakeSchedule(raw_items() + [decoy])
    code, out = run(["move", "--scheduled-id", ITEM_ID, "--at", NEW_AT], client, capsys=capsys)
    assert code == 0
    assert out["item"]["scheduled_id"] == "NEWID" + ITEM_ID[5:]


def test_move_unknown_class_and_no_response_id_is_not_confirmed(capsys):
    class NoIdClient(FakeSchedule):
        def reschedule(self, scheduled_id, start):
            self.move_calls.append((scheduled_id, start))
            return {}

    client = NoIdClient([])
    code, out = run(["move", "--scheduled-id", "ghost", "--at", NEW_AT], client, capsys=capsys)
    assert code == 5
    assert out["error"]["code"] == "NOT_CONFIRMED"


def test_remove_unseen_id_peloton_accepts_is_not_confirmed(capsys):
    class AcceptsAnything(FakeSchedule):
        def remove(self, scheduled_id):
            self.remove_calls.append(scheduled_id)
            return {"id": scheduled_id, "isScheduled": False}

    client = AcceptsAnything([])
    code, out = run(["remove", "--scheduled-id", "ghost"], client, capsys=capsys)
    assert code == 5
    assert client.remove_calls == ["ghost"]
    assert out["error"]["code"] == "NOT_CONFIRMED"
    assert "not on the schedule" in out["error"]["message"]
    assert out["item"] == {"scheduled_id": "ghost"}


def test_remove_unseen_id_peloton_refuses_passes_code_through(capsys):
    client = FakeSchedule([])
    code, out = run(["remove", "--scheduled-id", "ghost"], client, capsys=capsys)
    assert code == 3
    assert client.remove_calls == ["ghost"]
    assert out["error"]["code"] == "CLASS_NOT_FOUND"


def test_add_help_explains_at_refusals(capsys):
    with pytest.raises(SystemExit):
        ps.main(["add", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "date alone" in text and "14 days" in text
