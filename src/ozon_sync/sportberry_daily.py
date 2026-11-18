"""Reconcile SportBerry posting reports and calculate a read-only daily preview."""

from collections import Counter, defaultdict
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json

from .report import _bounds, _observed
from .reporting_dates import completed_days
from .fx import BuyerFx, amount
from .seller import _moscow_midnight
from .sheets import _column_letter


def _utc(value):
    try:
        parsed = datetime.fromisoformat(value)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (TypeError, ValueError):
        raise ValueError("Invalid posting processing timestamp") from None


def _money(value):
    try:
        amount = Decimal(value)
        if amount.is_finite() and amount >= 0 and amount == amount.quantize(Decimal("0.01")):
            return amount.quantize(Decimal("0.01"))
    except (TypeError, InvalidOperation):
        pass
    raise ValueError("Invalid RUB amount in posting evidence")


def read_posting_report(path):
    with path.open(encoding="utf-8-sig", newline="") as file:
        if path.suffix.lower() == ".json":
            rows = json.load(file)
        else:
            first_line = file.readline()
            file.seek(0)
            rows = list(csv.DictReader(file, delimiter=";" if ";" in first_line else ","))
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Expected posting report rows")
    return rows


def daily_totals(snapshot, reports, fx=None, *, now=None):
    manifest, records = snapshot
    if manifest.get("store_id") != "sportberry" or manifest.get("complete") is not True:
        raise ValueError("A complete SportBerry archive is required")
    if set(reports) != {"FBO", "FBS"}:
        raise ValueError("Both SportBerry posting reports are required")
    window = manifest["window"]
    start = date.fromisoformat(window["moscow_start"])
    end = date.fromisoformat(window["moscow_end_exclusive"])
    zone = _moscow_midnight(start).tzinfo
    fx = BuyerFx() if fx is None else fx

    by_key = {}
    by_signature = defaultdict(list)
    posting_items = set()
    for record in records:
        scheme, sku = record["scheme"], record["sku"]
        key = (scheme, record["posting_number"], sku)
        processed = _utc(record["source_in_process_at"])
        day = processed.astimezone(zone).date()
        if (
            record.get("store_id") != "sportberry" or scheme not in reports or key[1:] in posting_items
            or record["identity_status"] != "unique_sku" or record["currency"] != "RUB"
            or type(record["quantity"]) is not int or record["quantity"] <= 0
            or not start <= day < end
        ):
            raise ValueError("Invalid or duplicate SportBerry archive posting item")
        signature = (scheme, sku, processed.replace(microsecond=0), record["quantity"],
                     _money(record["observed_price"]["amount"]))
        by_key[key] = (signature, day, record["status"], record["order_number"], record["record_key"])
        by_signature[signature].append(key)
        posting_items.add(key[1:])

    paid_by_key = {}
    anonymous_groups = defaultdict(list)
    duplicates = 0
    for scheme, rows in reports.items():
        for row in rows:
            currency = row.get("Код валюты покупателя")
            if (
                not isinstance(currency, str) or len(currency) != 3
                or not currency.isascii() or not currency.isalpha() or not currency.isupper()
                or row.get("Код валюты товара") != "RUB"
            ):
                raise ValueError("Invalid posting report currency")
            try:
                signature = (scheme, row["SKU"], _utc(row["Принят в обработку"]).replace(microsecond=0),
                             int(row["Количество"]), _money(row["Предельная цена"]))
            except (KeyError, TypeError, ValueError):
                raise ValueError("Invalid posting report identity fields") from None
            raw_paid = row.get("Оплачено покупателем")
            paid = (currency, _money(raw_paid) if currency == "RUB" else amount(raw_paid))
            if row.get("Номер отправления"):
                key = (scheme, row["Номер отправления"], row["SKU"])
            else:
                matches = by_signature[signature]
                if len(matches) > 1:
                    anonymous_groups[signature].append(paid)
                    continue
                if len(matches) != 1:
                    raise ValueError("An anonymized report row has no archive match")
                key = matches[0]
            record = by_key.get(key)
            if record is None or record[0] != signature or (
                row.get("Номер заказа") and row["Номер заказа"] != record[3]
            ):
                raise ValueError("Posting report row does not match the archive")
            if key in paid_by_key:
                if paid_by_key[key] != paid:
                    raise ValueError("Duplicate posting item has conflicting buyer amounts")
                duplicates += 1
            paid_by_key[key] = paid
    for signature, amounts in anonymous_groups.items():
        keys = by_signature[signature]
        # Export redaction can make separate split postings indistinguishable.
        # The archive fixes the count. A uniform amount makes the assignment immaterial.
        if len(amounts) != len(keys) or len(set(amounts)) != 1 or any(key in paid_by_key for key in keys):
            raise ValueError("Ambiguous anonymized posting group; use the report with posting numbers")
        paid_by_key.update(dict.fromkeys(keys, amounts[0]))
    if paid_by_key.keys() != by_key.keys():
        raise ValueError("Posting report does not cover the complete archive")

    days = {}
    for offset in range((end - start).days):
        days[(start + timedelta(days=offset)).isoformat()] = {
            "rows": 0, "quantity": 0, "cancelled_quantity": 0, "multi_quantity_rows": 0,
            "paid_per_unit": {}, "paid_line_total": {},
            "seller_cap_rub": Decimal("0.00"),
            "rub_if_per_unit": Decimal("0.00"), "rub_if_line_total": Decimal("0.00"),
            "fx_blockers": {}, "estimated_fx": False,
        }
    captured_at = manifest.get("captured_at_utc")
    days = completed_days(days, now=now, captured_at=captured_at)
    postings_by_order = defaultdict(set)
    fx_audit = []
    for key, (currency, paid) in paid_by_key.items():
        signature, day, status, order_number, record_key = by_key[key]
        if day.isoformat() not in days:
            continue
        scheme, _, _, quantity, cap = signature
        totals = days[day.isoformat()]
        totals["rows"] += 1
        totals["quantity"] += quantity
        totals["cancelled_quantity"] += quantity if status == "cancelled" else 0
        totals["multi_quantity_rows"] += quantity > 1
        totals["paid_per_unit"][currency] = totals["paid_per_unit"].get(currency, Decimal("0.00")) + paid * quantity
        totals["paid_line_total"][currency] = totals["paid_line_total"].get(currency, Decimal("0.00")) + paid
        totals["seller_cap_rub"] += cap * quantity
        postings_by_order[scheme, order_number].add(key[1])
        conversion = fx.convert(record_key, day, currency, paid, quantity)
        fx_audit.append(conversion)
        if "blocker" in conversion:
            totals["fx_blockers"][currency] = conversion["blocker"]
        else:
            totals["rub_if_line_total"] += conversion["rub_if_line_total"]
            totals["rub_if_per_unit"] += conversion["rub_if_per_unit"]
            totals["estimated_fx"] |= conversion["estimated_fx"]
    return {
        "rules_version": "sportberry-daily-v1",
        "snapshot_id": manifest["snapshot_id"],
        "captured_at_utc": captured_at,
        "days": days,
        "rows_by_scheme": dict(Counter(key[0] for key in by_key)),
        "duplicate_report_rows": duplicates,
        "anonymized_equal_amount_groups": len(anonymous_groups),
        "split_order_groups": sum(len(postings) > 1 for postings in postings_by_order.values()),
        "fx_audit": sorted(fx_audit, key=lambda row: row["record_key"]),
    }


def address_preview(result, worksheet_range, observed_cells, *, now=None):
    top, left, bottom, right = _bounds(worksheet_range)
    if bottom != top + 1 or right - left + 1 != len(result["days"]):
        raise ValueError("Use two rows (amount, quantity) and one column per Moscow day")
    cells = []
    days = completed_days(result["days"], now=now, captured_at=result.get("captured_at_utc"))
    for column, (day, totals) in enumerate(days.items(), left + 1):
        per_unit, line_total = totals["paid_per_unit"], totals["paid_line_total"]
        ambiguous_scale = per_unit != line_total
        fx_blockers = totals["fx_blockers"]
        rub = totals["rub_if_per_unit"]
        for row, metric, proposed in (
            (top + 1, "sum_orders_rub", None if ambiguous_scale or fx_blockers else rub),
            (bottom + 1, "quantity", totals["quantity"]),
        ):
            address = f"{_column_letter(column)}{row}"
            previous = _observed(observed_cells.get(address, {}))
            cell = {
                "A1": address, "date_moscow": day, "metric": metric,
                "previous_value_or_formula": previous, "preview_value": proposed,
            }
            if metric == "sum_orders_rub":
                cell["conditional_on_paid_per_unit"] = ambiguous_scale
                cell["paid_subtotals_by_currency"] = per_unit
                cell["estimated_fx"] = totals["estimated_fx"]
                if ambiguous_scale:
                    cell["alternative_if_paid_is_line_total"] = line_total
                    if not fx_blockers:
                        cell["rub_scenarios"] = {
                            "per_unit": rub, "line_total": totals["rub_if_line_total"],
                        }
                if fx_blockers:
                    cell["fx_blockers"] = fx_blockers
            cells.append(cell)
    return cells
