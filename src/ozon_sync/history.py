"""Map verified daily calculations to actual date columns of the test report."""

from datetime import date, timedelta
from decimal import Decimal

from .sheets import _column_letter
from .reporting_dates import completed_days


TEST_SPREADSHEET = "1GeEoq2_a1Nab8BRJd7WV-aeki8xVx8Yr0Mf4XkbhaW4"


def grid_cells(sheet):
    cells = {}
    for block in sheet.get("data", []):
        for row_offset, row in enumerate(block.get("rowData", [])):
            row_index = block.get("startRow", 0) + row_offset
            for column_offset, value in enumerate(row.get("values", [])):
                column_index = block.get("startColumn", 0) + column_offset
                cells[row_index, column_index] = value
    return cells


def date_columns(cells, days):
    mapping = {}
    for (row, column), cell in cells.items():
        value = cell.get("userEnteredValue", {})
        if row != 0 or set(value) != {"numberValue"}:
            continue
        serial = value["numberValue"]
        if type(serial) not in (int, float) or serial != int(serial):
            continue
        day = (date(1899, 12, 30) + timedelta(days=serial)).isoformat()
        if day in days:
            if day in mapping:
                raise ValueError("Duplicate daily header; review date columns")
            mapping[day] = column
    if mapping.keys() != days.keys():
        raise ValueError("Some report dates are missing from the sheet headers")
    return mapping


def history_plan(result, observation, benchmarks=None, partial_days=(), *, now=None):
    if observation.get("spreadsheetId") != TEST_SPREADSHEET:
        raise ValueError("History writes are authorized only for the test copy")
    sheet, = [sheet for sheet in observation["sheets"] if sheet["properties"]["title"] == "по дням Ozon"]
    cells = grid_cells(sheet)
    days = completed_days(result["days"], now=now, captured_at=result.get("captured_at_utc"))
    days = {day: totals for day, totals in days.items() if day not in partial_days}
    columns = date_columns(cells, days)
    benchmarks = benchmarks or {}
    changes = []
    summary = []
    for day, totals in days.items():
        benchmark = benchmarks.get(day)
        uncertain = totals["paid_per_unit"] != totals["paid_line_total"]
        turnover = None if uncertain or totals["fx_blockers"] else totals["rub_if_line_total"]
        discrepancy = None if turnover is None or benchmark is None else turnover - Decimal(benchmark)
        status = "verified"
        if uncertain or totals["fx_blockers"]:
            status = "unresolved_amount"
        elif discrepancy:
            status = "dashboard_discrepancy"
        elif totals["estimated_fx"]:
            status = "estimated_fx"
        summary.append({
            "date": day, "quantity": totals["quantity"], "turnover_rub": turnover, "status": status,
            "dashboard_benchmark": benchmark, "discrepancy_rub": discrepancy,
            "scenarios": {name: totals[name] for name in ("rub_if_line_total", "rub_if_per_unit")},
        })
        for row, value, metric in ((42, turnover, "оборот"), (43, totals["quantity"], "количество")):
            column = columns[day]
            old = cells.get((row, column), {})
            entered = old.get("userEnteredValue", {})
            if "formulaValue" in entered or old.get("dataValidation"):
                raise ValueError("A daily target contains a formula or validation")
            cell_status = status if row == 42 else "verified"
            color = {
                "verified": {"red": 0.78, "green": 0.92, "blue": 0.76},
                "dashboard_discrepancy": {"red": 1, "green": 0.72, "blue": 0.4},
                "unresolved_amount": {"red": 0.93, "green": 0.93, "blue": 0.93},
            }.get(cell_status, {"red": 1, "green": 0.93, "blue": 0.65})
            note = (
                f"OZ-007. SportBerry {day} МСК, {metric}. "
                f"in_process_at → Europe/Moscow, все SKU, без вычета отмен и возвратов. "
                f"Статус {cell_status}. Источник локальный архив Ozon и отчёты FBO/FBS. "
                f"Снапшот {result['snapshot_id']}. "
                f"Правила sportberry-daily-v1 и FX ЦБ, ROUND_HALF_UP по позиции. "
                f"Задача https://github.com/pastilab/ozon/issues/28. ТЕСТОВАЯ КОПИЯ."
            )
            if row == 42 and totals["estimated_fx"]:
                note += f" Исходные суммы {totals['paid_line_total']}. Курсы и XML в локальном fx_audit."
                quotes = {
                    (item["source_currency"], item.get("nominal"), str(item.get("rate_rub")),
                     item.get("effective_date"))
                    for item in result.get("fx_audit", [])
                    if item["report_date_moscow"] == day and item.get("estimated_fx")
                }
                note += " Котировки ЦБ (валюта, номинал, RUB, действует с) " + str(sorted(quotes)) + "."
            if row == 42 and uncertain:
                note += (
                    f" Масштаб поля при quantity>1 не подтверждён. "
                    f"Сценарий сумма строки {totals['rub_if_line_total']} RUB, "
                    f"цена единицы {totals['rub_if_per_unit']} RUB. "
                    "Денежное значение ожидает подтверждения."
                )
            if row == 42 and totals["fx_blockers"]:
                note += f" Недоступные курсы {totals['fx_blockers']}."
            if row == 42 and discrepancy:
                note += f" Дашборд {benchmark} RUB, отклонение {discrepancy} RUB. Причина проверяется."
            preserve_existing = value is None and bool(entered)
            if preserve_existing:
                note += f" Сохранено ранее введённое значение {entered}; оно требует сверки."
            number = entered.get("numberValue") if preserve_existing else None if value is None else float(value)
            new_value = {} if number is None else {"numberValue": number}
            current_color = old.get("userEnteredFormat", {}).get("backgroundColorStyle", {}).get("rgbColor", {})
            number_format = {"type": "NUMBER", "pattern": "#,##0.00" if row == 42 else "0"}
            if entered == new_value and old.get("note") == note and all(
                abs(current_color.get(channel, 0) - intensity) <= 1 / 255 + 1e-7
                for channel, intensity in color.items()
            ) and old.get("userEnteredFormat", {}).get("numberFormat") == number_format:
                continue
            changes.append({
                "cell": f"{_column_letter(column + 1)}{row + 1}", "date": day, "metric": metric,
                "previous": old, "value": number, "color": color, "note": note,
                "status": cell_status, "number_format": number_format,
                "request": {"updateCells": {
                    "range": {"sheetId": sheet["properties"]["sheetId"], "startRowIndex": row,
                              "endRowIndex": row + 1, "startColumnIndex": column, "endColumnIndex": column + 1},
                    "rows": [{"values": [{"userEnteredValue": new_value, "note": note,
                                         "userEnteredFormat": {"backgroundColorStyle": {"rgbColor": color},
                                                               "numberFormat": number_format}}]}],
                    "fields": "userEnteredValue,note,userEnteredFormat.backgroundColorStyle,userEnteredFormat.numberFormat",
                }},
            })
    return summary, changes
