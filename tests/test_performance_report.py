from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json

import pytest

from ozon_sync.history import TEST_SPREADSHEET
from ozon_sync.performance import PerformanceError
from ozon_sync.performance_report import advertising_plan, archive_normalized, load_performance


HEADER = "ID;Название;Дата;Показы;Клики;Расход, ₽;Заказы, шт.;Заказы, ₽\n"
ROW = "1;CPC;2026-10-12;10;2;12,35;1;100,00\n"
OTHER = "2;CPO;2026-10-12;20;3;5,00;0;0,00\n"


def archive(folder, rows=ROW + OTHER):
    raw = (HEADER + rows).encode("utf-8-sig")
    (folder / "daily.csv").write_bytes(raw)
    manifest = {
        "store_id": "sportberry", "transport_complete": True, "snapshot_id": "test",
        "moscow_start": "2026-10-12", "moscow_end_exclusive": "2026-10-14",
        "fetched_at": "2026-11-18T12:00:00Z", "account_fingerprint": "a" * 64,
        "campaigns": {"1": {"advObjectType": "SKU"}, "2": {"advObjectType": "ALL_SKU_PROMO"}},
        "sources": [{"path": "daily.csv", "sha256": sha256(raw).hexdigest()}],
    }
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return load_performance(folder)


def observation():
    return {
        "spreadsheetId": TEST_SPREADSHEET,
        "sheets": [{"properties": {"sheetId": 0, "title": "по дням Ozon"}, "data": [
            {"startColumn": 59, "rowData": [{"values": [
                {"userEnteredValue": {"numberValue": 46307}},
                {"userEnteredValue": {"formulaValue": "=BH1"}},
                {"userEnteredValue": {"numberValue": 46308}},
            ]}]},
            {"startColumn": 59, "startRow": 49, "rowData": [
                {"values": [{"userEnteredValue": {"formulaValue": "=BH49/BH43"}}]},
            ]},
        ]}],
    }


def test_campaign_types_decimal_missing_day_and_duplicate_rows(tmp_path):
    result = archive(tmp_path, ROW + ROW + OTHER)
    assert result["days"]["2026-10-12"] == {
        "spend": Decimal("17.35"), "views": 30, "clicks": 5, "baskets": None,
    }
    assert result["days"]["2026-10-13"]["spend"] is None
    assert result["duplicate_rows"] == 1
    assert len(result["records"]) == 2
    assert result["campaign_types"] == ["ALL_SKU_PROMO", "SKU"]
    assert all(row["source_ref"]["sha256"] for row in result["records"])


def test_conflicting_rows_unknown_campaign_and_corrupt_checksum_fail(tmp_path):
    with pytest.raises(PerformanceError, match="conflicting"):
        archive(tmp_path, ROW + ROW.replace("12,35", "12,36"))
    with pytest.raises(PerformanceError, match="campaign list"):
        archive(tmp_path, ROW.replace("1;CPC", "3;CPC"))
    archive(tmp_path)
    (tmp_path / "daily.csv").write_text(HEADER + ROW, encoding="utf-8")
    with pytest.raises(PerformanceError, match="checksum"):
        load_performance(tmp_path)


def test_zero_and_empty_data_are_distinct(tmp_path):
    result = archive(tmp_path, ROW.replace("10;2;12,35", "0;0;0,00"))
    assert result["days"]["2026-10-12"]["spend"] == 0
    assert result["days"]["2026-10-13"]["spend"] is None
    result = archive(tmp_path, "")
    assert all(day["spend"] is None for day in result["days"].values())


def test_plan_protects_formulas_columns_scope_and_reruns(tmp_path):
    result = archive(tmp_path)
    observed = observation()
    before = deepcopy(observed)
    summary, changes = advertising_plan(result, observed)
    assert observed == before
    assert len(summary) == 8
    assert {change["request"]["updateCells"]["range"]["startRowIndex"] for change in changes} == {48, 50, 51, 52}
    assert all(change["request"]["updateCells"]["range"]["startColumnIndex"] in (59, 61) for change in changes)
    assert next(change for change in changes if change["cell"] == "BH53")["value"] == {}
    for change in changes:
        update = change["request"]["updateCells"]
        observed["sheets"][0]["data"].append({
            "startRow": update["range"]["startRowIndex"], "startColumn": update["range"]["startColumnIndex"],
            "rowData": update["rows"],
        })
    assert advertising_plan(result, observed)[1] == []
    observed["spreadsheetId"] = "original"
    with pytest.raises(PerformanceError, match="test copy"):
        advertising_plan(result, observed)
    with pytest.raises(PerformanceError, match="unfinished"):
        advertising_plan(result, observation(), now=datetime(2026, 10, 13, tzinfo=timezone.utc))


def test_expense_discrepancy_and_cpc_baskets_stay_explicit(tmp_path):
    archive(tmp_path)
    files = {
        "expense.csv": "ID;Дата;Расход\n1;2026-10-12;12,35\n2;2026-10-12;4,00\n",
        "cpc-2026-10-12.csv": "ID;Расход, ₽;Показы;Клики;Добавления в корзину\n1;12,35;10;2;3\n",
    }
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    for name, text in files.items():
        raw = text.encode("utf-8")
        (tmp_path / name).write_bytes(raw)
        manifest["sources"].append({"path": name, "sha256": sha256(raw).hexdigest()})
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    result = load_performance(tmp_path)
    assert result["controls"]["expense_discrepancies"] == {"2026-10-12": Decimal("-1.00")}
    assert result["controls"]["cpc_baskets_by_day"]["2026-10-12"]["value"] == 3
    summary, changes = advertising_plan(result, observation())
    spend = next(x for x in changes if x["cell"] == "BH49")
    assert spend["status"] == "expense_source_discrepancy"
    assert spend["value"] == {"numberValue": 17.35}
    baskets = next(x for x in changes if x["cell"] == "BH53")
    assert baskets["value"] == {}
    assert "3 добавлений" in baskets["note"]


def test_normalized_archive_replay_is_immutable(tmp_path):
    result = archive(tmp_path)
    result["snapshot_id"] = "a" * 32
    digest = archive_normalized(result, tmp_path)
    assert archive_normalized(result, tmp_path) == digest
    result["records"][0]["values"]["spend"] = Decimal("999")
    with pytest.raises(PerformanceError, match="different"):
        archive_normalized(result, tmp_path)
