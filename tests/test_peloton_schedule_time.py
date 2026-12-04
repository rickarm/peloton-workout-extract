import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from peloton_graphql import WINDOW  # noqa: E402
from peloton_schedule import BadInput, check_window, parse_at, time_views  # noqa: E402

LA = "America/Los_Angeles"
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def test_parse_local_wall_clock():
    assert parse_at("2026-12-05 07:00", LA).utcoffset() == timedelta(hours=-8)


def test_parse_iso_with_offset_kept():
    got = parse_at("2026-12-05T07:00:00-05:00", LA)
    assert got == datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def test_parse_iso_z_kept():
    got = parse_at("2026-12-05T12:00:00Z", LA)
    assert got == datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def test_parse_nonexistent_dst_rejected():
    with pytest.raises(BadInput, match="does not exist"):
        parse_at("2027-03-14 02:30", LA)


def test_parse_ambiguous_dst_first_occurrence():
    assert parse_at("2026-11-01 01:30", LA).utcoffset() == timedelta(hours=-7)


def test_parse_garbage_rejected():
    with pytest.raises(BadInput):
        parse_at("tomorrow 7am", LA)


def test_parse_unknown_timezone_rejected():
    with pytest.raises(BadInput, match="timezone"):
        parse_at("2026-12-05 07:00", "Mars/Olympus")


def test_odd_minute_accepted():
    assert parse_at("2026-12-05 07:07", LA).minute == 7


def test_window_past_rejected():
    with pytest.raises(BadInput):
        check_window(NOW - timedelta(minutes=1), NOW)
    with pytest.raises(BadInput):
        check_window(NOW, NOW)


def test_window_beyond_rejected():
    with pytest.raises(BadInput, match="14 days"):
        check_window(NOW + WINDOW + timedelta(minutes=1), NOW)


def test_window_edge_allowed():
    check_window(NOW + WINDOW, NOW)


def test_window_inside_ok():
    check_window(NOW + timedelta(days=1), NOW)


def test_time_views():
    start = datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)
    assert time_views(start, LA) == {
        "start_local": "2026-12-05 07:00 (PST)",
        "start_iso": "2026-12-05T07:00:00-08:00",
        "start_utc": "2026-12-05T15:00:00.000Z",
    }


def test_time_views_ambiguous_shows_offset():
    start = parse_at("2026-11-01 01:30", LA)
    views = time_views(start, LA)
    assert "PDT" in views["start_local"] and views["start_iso"].endswith("-07:00")


def test_parse_rejects_date_only_and_seconds():
    for bad in ("2026-12-05", "2026-12-05T07:00:30", "2026-W49-6T07:00"):
        with pytest.raises(BadInput):
            parse_at(bad, LA)


def test_parse_accepts_zero_seconds_and_naive_t():
    assert parse_at("2026-12-05T07:00:00", LA).utcoffset() == timedelta(hours=-8)
    assert parse_at("2026-12-05T07:00", LA).utcoffset() == timedelta(hours=-8)
