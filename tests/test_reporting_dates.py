from datetime import date, datetime, timezone
from unittest.mock import patch

import pytest

from ozon_sync.reporting_dates import completed_days
from ozon_sync.report import ReportError, _period, _evidence
from ozon_sync.history import history_plan
from ozon_sync.sportberry_daily import address_preview, daily_totals
from test_history import day, observation
from test_sportberry_daily import posting, report
from test_report import snapshot, PERIOD


def test_moscow_midnight_changes_eligible_day():
    days = {"2026-11-17": 1, "2026-11-18": 2, "2026-11-19": 3}
    before = datetime(2026, 11, 18, 20, 59, 59, tzinfo=timezone.utc)
    midnight = datetime(2026, 11, 18, 21, tzinfo=timezone.utc)
    assert completed_days(days, now=before) == {"2026-11-17": 1}
    assert completed_days(days, now=midnight) == {"2026-11-17": 1, "2026-11-18": 2}
    assert completed_days(days, now=midnight, captured_at="2026-11-18T08:00:00Z") == {"2026-11-17": 1}
    with pytest.raises(ValueError, match="timezone"):
        completed_days(days, now=datetime(2026, 11, 18))


def test_legacy_preview_and_history_plan_exclude_current_day():
    now = datetime(2026, 10, 13, 12, tzinfo=timezone.utc)
    result = {"snapshot_id": "test", "days": {"2026-10-12": day(), "2026-10-13": day()}}
    summary, changes = history_plan(result, observation(), now=now)
    assert [item["date"] for item in summary] == ["2026-10-12"]
    assert {change["cell"] for change in changes} == {"BH43", "BH44"}
    preview = address_preview(result, "B43:C44", {}, now=now)
    assert {cell["A1"] for cell in preview} == {"B43", "B44"}


def test_daily_calculation_excludes_current_day_and_requires_fresh_next_day_snapshot():
    yesterday = posting("yesterday", "2026-11-17T10:00:00Z")
    today = posting("today", "2026-11-18T10:00:00Z")
    manifest = {
        "complete": True, "store_id": "sportberry", "snapshot_id": "test",
        "captured_at_utc": "2026-11-18T12:00:00Z",
        "window": {"moscow_start": "2026-11-17", "moscow_end_exclusive": "2026-11-19"},
    }
    snapshot = (manifest, [yesterday, today])
    reports = {"FBO": [report(yesterday), report(today)], "FBS": []}
    now = datetime(2026, 11, 18, 13, tzinfo=timezone.utc)
    result = daily_totals(snapshot, reports, now=now)
    assert list(result["days"]) == ["2026-11-17"]
    assert len(result["fx_audit"]) == 1
    tomorrow = datetime(2026, 11, 19, 1, tzinfo=timezone.utc)
    assert list(daily_totals(snapshot, reports, now=tomorrow)["days"]) == ["2026-11-17"]
    manifest["captured_at_utc"] = "2026-11-19T00:00:00Z"
    assert list(daily_totals(snapshot, reports, now=tomorrow)["days"]) == ["2026-11-17", "2026-11-18"]


def test_existing_report_entry_points_reject_period_including_today():
    with patch("ozon_sync.report.moscow_date", return_value=date(2026, 11, 18)):
        with pytest.raises(ReportError, match="completed"):
            _period({"moscow_start": "2026-11-17", "moscow_end_exclusive": "2026-11-19"})
        assert _period({"moscow_start": "2026-11-17", "moscow_end_exclusive": "2026-11-18"})


def test_report_apply_cannot_reuse_a_snapshot_captured_during_the_last_day():
    archive = snapshot()
    archive[0]["captured_at_utc"] = "2026-11-15T12:00:00Z"
    with pytest.raises(ReportError, match="fresh archive"):
        _evidence(archive, PERIOD)
    archive[0]["captured_at_utc"] = "2026-11-15T21:00:00Z"
    assert _evidence(archive, PERIOD)[0]["snapshot_id"] == "mock-snapshot"
