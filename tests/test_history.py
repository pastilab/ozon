from decimal import Decimal

import pytest

from ozon_sync.history import TEST_SPREADSHEET, date_columns, history_plan


def day(quantity=2, *, ambiguous=False, fx=False):
    return {
        "quantity": quantity, "paid_per_unit": {"RUB": Decimal("20") if ambiguous else Decimal("10")},
        "paid_line_total": {"RUB": Decimal("10")}, "fx_blockers": {},
        "rub_if_per_unit": Decimal("20") if ambiguous else Decimal("10"),
        "rub_if_line_total": Decimal("10"), "estimated_fx": fx,
    }


def observation(old=None):
    return {
        "spreadsheetId": TEST_SPREADSHEET,
        "sheets": [{"properties": {"title": "по дням Ozon", "sheetId": 0}, "data": [
            {"startColumn": 59, "rowData": [{"values": [
                {"userEnteredValue": {"numberValue": 46307}},
                {"userEnteredValue": {"formulaValue": "=BH1"}},
                {"userEnteredValue": {"numberValue": 46308}},
            ]}]},
            {"startRow": 42, "startColumn": 59, "rowData": [{"values": [old or {}]}]},
        ]}],
    }


def test_real_dates_skip_d2d_and_keep_ambiguity():
    result = {"snapshot_id": "test", "days": {"2026-10-12": day(), "2026-10-13": day(ambiguous=True)}}
    summary, changes = history_plan(result, observation())
    assert [item["cell"] for item in changes] == ["BH43", "BH44", "BJ43", "BJ44"]
    assert changes[2]["value"] is None
    assert "Сценарий" in changes[2]["note"]
    assert summary[1]["turnover_rub"] is None
    assert summary[1]["scenarios"]["rub_if_per_unit"] == Decimal("20")


def test_wrong_workbook_missing_dates_duplicate_headers_and_formula_fail():
    result = {"snapshot_id": "test", "days": {"2026-10-12": day()}}
    wrong = observation()
    wrong["spreadsheetId"] = "production"
    with pytest.raises(ValueError, match="test copy"):
        history_plan(result, wrong)
    with pytest.raises(ValueError, match="formula"):
        history_plan(result, observation({"userEnteredValue": {"formulaValue": "=1"}}))
    with pytest.raises(ValueError, match="missing"):
        date_columns({}, result["days"])
    with pytest.raises(ValueError, match="Duplicate"):
        date_columns({(0, 1): {"userEnteredValue": {"numberValue": 46307}},
                      (0, 2): {"userEnteredValue": {"numberValue": 46307}}}, result["days"])


def test_benchmark_discrepancy_is_visible_and_rerun_is_empty():
    result = {"snapshot_id": "test", "days": {"2026-10-12": day(fx=True)}}
    summary, changes = history_plan(result, observation(), {"2026-10-12": "9"})
    assert summary[0]["discrepancy_rub"] == 1
    assert changes[0]["color"]["green"] == 0.72
    obs = observation()
    for change in changes:
        grid = change["request"]["updateCells"]
        obs["sheets"][0]["data"].append({
            "startRow": grid["range"]["startRowIndex"], "startColumn": grid["range"]["startColumnIndex"],
            "rowData": grid["rows"],
        })
    assert history_plan(result, obs, {"2026-10-12": "9"})[1] == []


def test_unresolved_existing_amount_is_preserved_with_scenarios_and_numeric_format():
    result = {"snapshot_id": "test", "days": {"2026-10-12": day(ambiguous=True)}}
    _, changes = history_plan(result, observation({
        "userEnteredValue": {"numberValue": 9}, "userEnteredFormat": {"numberFormat": {"type": "PERCENT"}},
    }))
    assert changes[0]["value"] == 9
    assert changes[0]["number_format"] == {"type": "NUMBER", "pattern": "#,##0.00"}
    assert "Сохранено ранее" in changes[0]["note"]
    assert "Сценарий" in changes[0]["note"]
