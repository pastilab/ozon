from datetime import date
from decimal import Decimal
import json
import unittest
from unittest.mock import patch

from ozon_sync import import_orders
from ozon_sync.seller import SellerAPIError


START = date(2026, 11, 14)
END = date(2026, 11, 16)
ENV = {
    "OZON_CLIENT_ID": "mock-account",
    "OZON_API_KEY": "mock-key",
    "GOOGLE_SPREADSHEET_ID": "mock-target",
    "GOOGLE_SERVICE_ACCOUNT_JSON": "mock-credentials",
}


def posting(number, **data):
    return {
        "posting_number": number,
        "order_id": 12345678901234567890,
        "products": [{"sku": "00001", "price": Decimal("120.50"), "quantity": 1}],
        **data,
    }


def column_values(row):
    return dict(zip(import_orders.HEADERS, row, strict=True))


class ImportOrdersTests(unittest.TestCase):
    def test_posting_identity_keeps_scheme_and_split_separate(self):
        parent = posting("001-1")
        child = posting("001-2", parent_posting_number="001-1")
        fbo = import_orders.normalize_postings("mock-account", "FBO", [parent, parent, child])
        fbs = import_orders.normalize_postings("mock-account", "FBS", [parent])

        identities = [column_values(row)["key"] for row in fbo + fbs]
        self.assertEqual(len(identities), 3)
        self.assertEqual(len(set(identities)), 3)
        self.assertEqual(column_values(fbo[1])["parent_posting_number"], "001-1")
        self.assertEqual(column_values(fbo[0])["order_id"], "12345678901234567890")
        self.assertEqual(column_values(fbo[0])["sku"], "00001")

    def test_missing_date_and_currency_are_not_guessed(self):
        observed = posting("001-1", in_process_at="2026-11-14T10:00:00Z", status="delivered")
        row, = import_orders.normalize_postings("mock-account", "FBO", [observed])
        values = column_values(row)

        self.assertEqual(values["currency_code"], "unknown")
        self.assertEqual(values["created_at"], "")
        self.assertEqual(values["in_process_at"], "2026-11-14T10:00:00Z")
        self.assertEqual(values["price"], "120.50")
        self.assertNotIn("amount_at_placement", values)
        self.assertNotIn("order_placed_at", values)

    def test_unmatched_financial_data_is_preserved_once_without_linking_product_id(self):
        observed = posting(
            "001-1",
            products=[{"sku": 200}, {"sku": 100}],
            financial_data={"products": [
                {"product_id": 100, "total_discount_value": "2.50", "unrelated": "private"},
                {"sku": 200, "price": "120.00"},
            ]},
        )
        rows = [
            column_values(row)
            for row in import_orders.normalize_postings("mock-account", "FBS", [observed])
        ]

        self.assertEqual(rows[0]["financial_price"], "120.00")
        self.assertEqual(rows[0]["posting_unmatched_financial"], "")
        self.assertEqual(rows[1]["financial_discount_value"], "")
        observation, = json.loads(rows[1]["posting_unmatched_financial"])
        self.assertEqual(observation["product_id"], "100")
        self.assertEqual(observation["total_discount_value"], "2.50")
        self.assertNotIn("unrelated", observation)

    def test_structured_money_preserves_observed_components(self):
        observed = posting("001-1", products=[{
            "sku": 100, "price": {"units": "120", "nanos": 500000000, "currency_code": "RUB"},
        }])
        row, = import_orders.normalize_postings("mock-account", "FBO", [observed])
        values = column_values(row)
        self.assertEqual(json.loads(values["price"]), {
            "units": "120", "nanos": "500000000", "currency_code": "RUB",
        })
        self.assertEqual(values["currency_code"], "RUB")

    def test_ambiguous_item_identity_blocks_window_before_sheets(self):
        ambiguous = posting("001-1", products=[{"sku": 100}, {"sku": 100}])
        with patch.object(import_orders.SellerClient, "from_env") as create_seller:
            create_seller.return_value.list_postings.return_value = [ambiguous]
            with patch.object(import_orders.SheetsWriter, "from_env") as create_writer:
                with self.assertRaisesRegex(ValueError, "excluded postings: 1") as failure:
                    import_orders.run_import(START, END, write=True, environ=ENV)

        create_writer.assert_not_called()
        self.assertNotIn(ambiguous["posting_number"], str(failure.exception))

    def test_incomplete_second_scheme_never_reaches_sheets(self):
        with patch.object(import_orders.SellerClient, "from_env") as create_seller:
            create_seller.return_value.list_postings.side_effect = [
                [posting("001-1")],
                SellerAPIError("Incomplete Ozon pagination"),
            ]
            with patch.object(import_orders.SheetsWriter, "from_env") as create_writer:
                with self.assertRaisesRegex(ValueError, "FBS.*Incomplete"):
                    import_orders.run_import(START, END, write=True, environ=ENV)

        create_writer.assert_not_called()

    def test_dry_run_empty_sources_can_read_but_never_write(self):
        with patch.object(import_orders.SellerClient, "from_env") as create_seller:
            create_seller.return_value.list_postings.return_value = []
            with patch.object(import_orders.SheetsWriter, "from_env") as create_writer:
                sync = create_writer.return_value.sync
                sync.return_value = {"written": False}
                result = import_orders.run_import(START, END, environ=ENV)

        self.assertEqual(result["mode"], "dry-run")
        self.assertEqual(result["schemes"]["FBO"]["rows"], 0)
        self.assertEqual(result["schemes"]["FBS"]["rows"], 0)
        sync.assert_called_once_with(import_orders.HEADERS, [], write=False)
