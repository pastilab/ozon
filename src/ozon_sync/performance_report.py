"""Normalize checked Performance daily reports and plan test-copy cells."""

import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import io
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from .history import TEST_SPREADSHEET, date_columns, grid_cells
from .performance import PerformanceError, reporting_window
from .reporting_dates import moscow_date
from .sheets import _column_letter


_FIELDS = {"spend": "Расход, ₽", "views": "Показы", "clicks": "Клики"}
_ROWS = {48: "spend", 50: "views", 51: "clicks", 52: "baskets"}


def csv_rows(raw, *, required=()):
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1251")
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    if not set(required).issubset(reader.fieldnames or []):
        raise PerformanceError("Performance report has unsupported columns")
    return list(reader)


def _number(value, *, integer=False):
    if not isinstance(value, str):
        raise PerformanceError("Missing Performance metric")
    try:
        number = Decimal(value.replace("\u00a0", "").replace(" ", "").replace(",", "."))
        if not number.is_finite() or number < 0:
            raise InvalidOperation
        if integer:
            if number != number.to_integral_value():
                raise InvalidOperation
            return int(number)
        if number != number.quantize(Decimal("0.01")):
            raise InvalidOperation
        return number
    except InvalidOperation:
        raise PerformanceError("Invalid Performance metric amount") from None


def load_performance(folder, *, now=None):
    folder = Path(folder)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("store_id") != "sportberry" or manifest.get("transport_complete") is not True:
        raise PerformanceError("A complete SportBerry Performance source is required")
    start = date.fromisoformat(manifest["moscow_start"])
    end = date.fromisoformat(manifest["moscow_end_exclusive"])
    reporting_window(start, end, now=now)
    if moscow_date(datetime.fromisoformat(manifest["fetched_at"])) < end:
        raise PerformanceError("Performance source was fetched before the reporting day ended")
    fingerprint = manifest.get("account_fingerprint", "")
    if not isinstance(fingerprint, str) or not re.fullmatch("[0-9a-f]{64}", fingerprint):
        raise PerformanceError("Performance source has no valid account identity")
    for entry in manifest["sources"]:
        name = entry["path"]
        path = folder / name
        if Path(name).name != name or path.is_symlink():
            raise PerformanceError("Invalid Performance archive path")
        if sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            raise PerformanceError("Performance source checksum mismatch")
    source, = [entry for entry in manifest["sources"] if entry["path"] == "daily.csv"]
    rows = csv_rows((folder / "daily.csv").read_bytes(), required={"ID", "Дата", *_FIELDS.values()})
    days = {
        (start + timedelta(days=offset)).isoformat(): {"spend": None, "views": None, "clicks": None, "baskets": None}
        for offset in range((end - start).days)
    }
    normalized = {}
    types = set()
    duplicate_rows = 0
    for row_index, row in enumerate(rows, 1):
        campaign = row.get("ID")
        day = row.get("Дата")
        if campaign not in manifest["campaigns"] or day not in days:
            raise PerformanceError("Performance row does not match the campaign list or reporting window")
        campaign_type = manifest["campaigns"][campaign].get("advObjectType")
        if not isinstance(campaign_type, str) or not campaign_type:
            raise PerformanceError("Performance campaign has no type")
        types.add(campaign_type)
        values = {metric: _number(row.get(field), integer=metric != "spend") for metric, field in _FIELDS.items()}
        key = campaign, day
        if key in normalized:
            if normalized[key]["values"] != values:
                raise PerformanceError("Performance contains conflicting campaign-day rows")
            duplicate_rows += 1
            continue
        normalized[key] = {
            "store_id": "sportberry", "account_fingerprint": fingerprint,
            "record_key": ["sportberry", fingerprint, campaign, day],
            "campaign_id": campaign, "campaign_type": campaign_type, "date_moscow": day,
            "values": values, "currency": "RUB", "units": {"spend": "RUB", "views": "impressions", "clicks": "clicks"},
            "fetched_at": manifest["fetched_at"], "completeness": "daily_endpoint_scope_ui_unverified",
            "vat_status": "not_confirmed_for_this_report",
            "source_ref": {**source, "row": row_index, "snapshot_id": manifest["snapshot_id"]},
        }
        for metric, value in values.items():
            days[day][metric] = (days[day][metric] or 0) + value
    controls = _controls(folder, manifest, normalized, days)
    return {
        "store_id": "sportberry", "snapshot_id": manifest["snapshot_id"], "fetched_at": manifest["fetched_at"],
        "account_fingerprint": fingerprint, "days": days, "campaign_types": sorted(types),
        "records": list(normalized.values()), "duplicate_rows": duplicate_rows,
        "coverage_status": "daily_endpoint_scope_ui_unverified",
        "controls": controls,
    }


def archive_normalized(result, data_dir):
    if not isinstance(result.get("snapshot_id"), str) or not re.fullmatch("[0-9a-f]{32}", result["snapshot_id"]):
        raise PerformanceError("Invalid normalized Performance snapshot ID")
    root = Path(data_dir) / "stores/sportberry/performance/normalized"
    root.mkdir(parents=True, exist_ok=True)
    destination = root / result["snapshot_id"]
    payload = b"".join(
        (json.dumps(row, ensure_ascii=False, sort_keys=True, default=str) + "\n").encode("utf-8")
        for row in result["records"]
    )
    digest = sha256(payload).hexdigest()
    if destination.exists():
        if (destination / "records.jsonl").read_bytes() != payload:
            raise PerformanceError("The normalized source already exists with different values")
        return digest
    with TemporaryDirectory(dir=root, prefix=".pending-") as temporary:
        folder = Path(temporary)
        (folder / "records.jsonl").write_bytes(payload)
        (folder / "manifest.json").write_text(json.dumps({
            "store_id": "sportberry", "snapshot_id": result["snapshot_id"],
            "account_fingerprint": result["account_fingerprint"],
            "fetched_at": result["fetched_at"], "records": len(result["records"]),
            "sha256": digest, "coverage_status": result["coverage_status"],
        }, ensure_ascii=False), encoding="utf-8")
        folder.rename(destination)
    return digest


def _controls(folder, manifest, records, days):
    paths = {entry["path"]: entry for entry in manifest["sources"]}
    controls = {"expense_by_day": {}, "expense_discrepancies": {}, "cpc_baskets_by_day": {}}
    if "expense.csv" in paths:
        totals = {}
        seen = set()
        for row in csv_rows((folder / "expense.csv").read_bytes(), required={"ID", "Дата", "Расход"}):
            key = row["ID"], row["Дата"]
            if key not in records or key in seen:
                raise PerformanceError("Expense control has an unknown or duplicate campaign-day")
            seen.add(key)
            value = _number(row["Расход"])
            day = key[1]
            totals[day] = totals.get(day, Decimal(0)) + value
        for day, total in totals.items():
            controls["expense_by_day"][day] = total
            difference = total - days[day]["spend"]
            if difference:
                controls["expense_discrepancies"][day] = difference
        if any(record["values"]["spend"] != 0 for key, record in records.items() if key not in seen):
            raise PerformanceError("Expense control omits a nonzero daily campaign amount")
    for path, source in paths.items():
        if not path.startswith("cpc-") or not path.endswith(".csv"):
            continue
        day = path[4:-4]
        if day not in days:
            raise PerformanceError("CPC control is outside the reporting window")
        baskets = 0
        seen = set()
        for row in csv_rows((folder / path).read_bytes(), required={
            "ID", "Расход, ₽", "Показы", "Клики", "Добавления в корзину",
        }):
            identity = row["ID"]
            if identity not in manifest["campaigns"] or identity in seen:
                raise PerformanceError("CPC control has an unknown or duplicate campaign")
            if manifest["campaigns"][identity]["advObjectType"] != "SKU":
                raise PerformanceError("CPC control unexpectedly contains another campaign type")
            seen.add(identity)
            actual = {metric: _number(row[field], integer=metric != "spend") for metric, field in _FIELDS.items()}
            previous = records.get((identity, day), {}).get("values", {"spend": 0, "views": 0, "clicks": 0})
            if actual != previous:
                raise PerformanceError("CPC control differs from the daily source")
            baskets += _number(row["Добавления в корзину"], integer=True)
        expected = {key for key, item in manifest["campaigns"].items() if item["advObjectType"] == "SKU"}
        if seen != expected:
            raise PerformanceError("CPC campaign control is incomplete")
        controls["cpc_baskets_by_day"][day] = {
            "value": baskets, "unit": "advertising_cart_additions", "scope": "SKU_only",
            "source_ref": source,
        }
    return controls


def advertising_plan(result, observation, *, now=None):
    if observation.get("spreadsheetId") != TEST_SPREADSHEET or result.get("store_id") != "sportberry":
        raise PerformanceError("Advertising changes are scoped to the SportBerry test copy")
    days = result["days"]
    if any(date.fromisoformat(day) >= moscow_date(now) for day in days):
        raise PerformanceError("Advertising preview includes an unfinished Moscow day")
    sheet, = [item for item in observation["sheets"] if item["properties"]["title"] == "по дням Ozon"]
    cells = grid_cells(sheet)
    columns = date_columns(cells, days)
    changes, summary = [], []
    for day, metrics in days.items():
        column = columns[day]
        for row, metric in _ROWS.items():
            value = metrics[metric]
            old = cells.get((row, column), {})
            entered = old.get("userEnteredValue", {})
            if "formulaValue" in entered or old.get("dataValidation"):
                raise PerformanceError("An advertising input cell contains a formula or validation")
            status = "available_ui_unverified" if value is not None else "source_unavailable"
            expense_difference = result.get("controls", {}).get("expense_discrepancies", {}).get(day)
            if metric == "spend" and expense_difference:
                status = "expense_source_discrepancy"
            note = (
                f"OZ-008. SportBerry {day} МСК. Метрика {metric}, статус {status}. "
                f"Источник /api/client/statistics/daily, snapshot {result['snapshot_id']}. "
                f"Типы кампаний {', '.join(result['campaign_types'])}. "
                "Охват и итог рекламного кабинета пока не сверены с UI. ТЕСТОВАЯ КОПИЯ. "
                "https://github.com/pastilab/ozon/issues/31"
            )
            if metric == "baskets":
                note += " Дневной отчёт не содержит рекламных корзин. Корзины CPC требуют отдельного определения охвата."
                baskets_cpc = result.get("controls", {}).get("cpc_baskets_by_day", {}).get(day)
                if baskets_cpc:
                    note += f" Контроль CPC за этот день {baskets_cpc['value']} добавлений, охват SKU_only."
            if metric == "spend":
                note += " Валюта RUB. НДС и состав денежных/бонусных расходов проверяются отдельно."
                alternate = result.get("controls", {}).get("expense_by_day", {}).get(day)
                if alternate is not None:
                    note += f" Отчёт /statistics/expense даёт {alternate} RUB."
                if expense_difference:
                    note += f" Расхождение второго источника {expense_difference} RUB, причина требует проверки."
            if value is None and entered:
                note += f" Сохранено прежнее неподтверждённое значение {entered}."
            new_value = entered if value is None else {"numberValue": float(value)}
            color = (
                {"red": 1, "green": 0.93, "blue": 0.65}
                if value is not None else {"red": 0.93, "green": 0.93, "blue": 0.93}
            )
            if status == "expense_source_discrepancy":
                color = {"red": 1, "green": 0.72, "blue": 0.4}
            number_format = {"type": "NUMBER", "pattern": "#,##0.00" if metric == "spend" else "0"}
            format_before = old.get("userEnteredFormat", {})
            actual_color = format_before.get("backgroundColorStyle", {}).get("rgbColor", {})
            same_color = all(abs(actual_color.get(k, 0) - v) <= 1 / 255 + 1e-7 for k, v in color.items())
            summary.append({"date": day, "metric": metric, "value": value, "status": status})
            if (
                entered == new_value and old.get("note") == note and same_color
                and format_before.get("numberFormat") == number_format
            ):
                continue
            changes.append({
                "cell": f"{_column_letter(column + 1)}{row + 1}", "date": day, "metric": metric,
                "previous": old, "value": new_value, "color": color, "note": note, "status": status,
                "request": {"updateCells": {
                    "range": {"sheetId": sheet["properties"]["sheetId"], "startRowIndex": row,
                              "endRowIndex": row + 1, "startColumnIndex": column, "endColumnIndex": column + 1},
                    "rows": [{"values": [{"userEnteredValue": new_value, "note": note, "userEnteredFormat": {
                        "backgroundColorStyle": {"rgbColor": color}, "numberFormat": number_format,
                    }}]}],
                    "fields": "userEnteredValue,note,userEnteredFormat.backgroundColorStyle,userEnteredFormat.numberFormat",
                }},
            })
    return summary, changes
