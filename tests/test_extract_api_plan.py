"""The workout extract takes its class plan from the API (peloton-workout-extract#12)."""

import peloton_extract
from peloton_extract import class_plan_from_api, enrich_from_api


def test_plan_keeps_the_old_shape():
    record = {
        "duration_sec": 1800,
        "zones": {"1": 540, "2": 570, "5": 510},
        "segments": [{"zone": 1, "start_sec": 0, "end_sec": 539, "duration_sec": 540}],
    }
    plan, breakdown = class_plan_from_api(record)
    assert list(plan) == [f"zone_{z}" for z in range(1, 8)] + ["unassigned"]
    assert plan["zone_1"] == "9:00"
    assert plan["zone_2"] == "9:30"
    assert plan["zone_3"] == "0:00"
    assert plan["zone_5"] == "8:30"
    assert plan["unassigned"] == "3:00"  # 1800 - 1620
    assert breakdown == record["segments"]


def test_int_zone_keys_work_too():
    plan, _ = class_plan_from_api({"duration_sec": 600, "zones": {2: 600}})
    assert plan["zone_2"] == "10:00"
    assert plan["unassigned"] == "0:00"


def _meta(**kw):
    base = {"extraction_status": "ok", "extraction_warnings": [], "class_id": "a" * 32}
    base.update(kw)
    return base


def test_no_class_id_is_partial():
    out = enrich_from_api(_meta(class_id=""))
    assert out["extraction_status"] == "partial"
    assert "class_plan_zones" not in out


def test_no_token_is_partial(monkeypatch):
    monkeypatch.setattr(peloton_extract, "read_cached_token", lambda path: (None, None))
    out = enrich_from_api(_meta())
    assert out["extraction_status"] == "partial"


class _FakeAPI:
    def __init__(self, record):
        self.record = record

    def __call__(self, token):
        return self

    def resolve_class(self, class_id, tz_name=None):
        return self.record


def _fresh(monkeypatch, record):
    monkeypatch.setattr(peloton_extract, "read_cached_token", lambda path: ("tok", 9999999999))
    monkeypatch.setattr(peloton_extract, "token_is_fresh", lambda expires_at: True)
    monkeypatch.setattr(peloton_extract, "PelotonAPI", _FakeAPI(record))


def test_api_fills_timestamp_and_plan(monkeypatch):
    _fresh(monkeypatch, {"class_timestamp": "2025-02-14 10:40 (-08)", "duration_sec": 1800,
                         "zones": {"1": 1800}, "segments": []})
    out = enrich_from_api(_meta())
    assert out["extraction_status"] == "ok"
    assert out["class_timestamp"] == "2025-02-14 10:40 (-08)"
    assert out["class_plan_zones"]["zone_1"] == "30:00"


def test_class_without_zone_plan_is_minimal(monkeypatch):
    _fresh(monkeypatch, {"class_timestamp": "2018-09-24 08:30 (-07)", "duration_sec": 1800, "zones": {}})
    out = enrich_from_api(_meta())
    assert out["extraction_status"] == "minimal"
    assert out["class_timestamp"] == "2018-09-24 08:30 (-07)"
    assert "class_plan_zones" not in out
