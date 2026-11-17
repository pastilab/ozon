from decimal import Decimal
from unittest.mock import Mock
import unittest

from ozon_sync.fx import BuyerFx
from ozon_sync.sportberry_daily import address_preview, daily_totals


def posting(number, timestamp, *, quantity=1, status="delivering", scheme="FBO"):
    return {
        "store_id": "sportberry", "scheme": scheme, "posting_number": number,
        "record_key": number,
        "order_number": "split-order", "sku": "archived-sku",
        "source_in_process_at": timestamp, "quantity": quantity, "status": status,
        "identity_status": "unique_sku", "currency": "RUB", "observed_price": {"amount": "913"},
    }


def report(record, *, paid="651.43", currency="RUB"):
    return {
        "Номер отправления": record["posting_number"], "SKU": record["sku"],
        "Принят в обработку": record["source_in_process_at"][0:19].replace("T", " "),
        "Количество": str(record["quantity"]), "Предельная цена": "913.00",
        "Код валюты товара": "RUB", "Код валюты покупателя": currency,
        "Оплачено покупателем": paid,
    }


def calculate(records, fbo, fbs=(), fx=None):
    manifest = {
        "complete": True, "store_id": "sportberry", "snapshot_id": "test",
        "window": {"moscow_start": "2026-11-14", "moscow_end_exclusive": "2026-11-16"},
    }
    return daily_totals((manifest, records), {"FBO": fbo, "FBS": fbs}, fx)


class SportBerryDailyTests(unittest.TestCase):
    def test_moscow_midnight_split_cancelled_and_duplicate(self):
        first = posting("first", "2026-11-14T20:59:59.999999Z", status="cancelled")
        second = posting("second", "2026-11-14T21:00:00Z", quantity=2)
        result = calculate([first, second], [report(first), report(second), report(second)])
        day14, day15 = result["days"].values()
        self.assertEqual((day14["quantity"], day15["quantity"]), (1, 2))
        self.assertEqual(day14["cancelled_quantity"], 1)
        self.assertEqual(day14["paid_per_unit"]["RUB"], Decimal("651.43"))
        self.assertEqual(day15["paid_per_unit"]["RUB"], Decimal("1302.86"))
        self.assertEqual(day15["paid_line_total"]["RUB"], Decimal("651.43"))
        self.assertEqual(result["split_order_groups"], 1)
        self.assertEqual(result["duplicate_report_rows"], 1)

    def test_mixed_currency_does_not_produce_single_rub_cell(self):
        rub = posting("rub", "2026-11-15T10:00:00Z")
        kzt = posting("kzt", "2026-11-15T10:00:00Z", scheme="FBS")
        result = calculate([rub, kzt], [report(rub)], [report(kzt, paid="7133", currency="KZT")])
        preview = {cell["A1"]: cell for cell in address_preview(result, "DN43:DO44", {})}
        self.assertIsNone(preview["DO43"]["preview_value"])
        self.assertEqual(preview["DO43"]["paid_subtotals_by_currency"], {
            "RUB": Decimal("651.43"), "KZT": Decimal("7133.00"),
        })
        self.assertEqual(preview["DO44"]["preview_value"], 2)

    def test_fx_completes_mixed_day_but_does_not_choose_a_quantity_scale(self):
        rub = posting("rub", "2026-11-14T10:00:00Z", quantity=2)
        kzt = posting("kzt", "2026-11-15T10:00:00Z", scheme="FBS")
        rates = Mock()
        rates.quote.return_value = {
            "source": "CBR", "effective_date": "2026-11-14", "nominal": 100,
            "rate_rub": Decimal("18.5185"),
        }
        result = calculate([rub, kzt], [report(rub)], [report(kzt, paid="7133", currency="KZT")], BuyerFx(rates))
        preview = {cell["A1"]: cell for cell in address_preview(result, "DN43:DO44", {})}
        self.assertIsNone(preview["DN43"]["preview_value"])
        self.assertEqual(preview["DN43"]["rub_scenarios"]["line_total"], Decimal("651.43"))
        self.assertEqual(preview["DO43"]["preview_value"], Decimal("1320.92"))
        self.assertTrue(preview["DO43"]["estimated_fx"])
        self.assertEqual(len(result["fx_audit"]), 2)

    def test_anonymous_split_requires_matching_cardinality_and_uniform_amounts(self):
        first = posting("first", "2026-11-14T10:00:00Z")
        second = posting("second", first["source_in_process_at"])
        row = report(first)
        del row["Номер отправления"]
        result = calculate([first, second], [row, row])
        self.assertEqual(result["days"]["2026-11-14"]["quantity"], 2)
        for possible_rows in ([row], [row, row, row], [row, {**row, "Оплачено покупателем": "1"}]):
            with self.subTest(possible_rows=len(possible_rows)), self.assertRaisesRegex(ValueError, "Ambiguous"):
                calculate([first, second], possible_rows)

    def test_conflicting_duplicate_and_incomplete_report_fail(self):
        record = posting("first", "2026-11-14T10:00:00Z")
        with self.assertRaisesRegex(ValueError, "conflicting"):
            calculate([record], [report(record), report(record, paid="1")])
        with self.assertRaisesRegex(ValueError, "complete archive"):
            calculate([record], [])

    def test_cross_scheme_duplicate_fails(self):
        record = posting("first", "2026-11-14T10:00:00Z")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            calculate([record, {**record, "scheme": "FBS"}], [])
