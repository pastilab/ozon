from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ozon_sync.archive import ArchiveError, capture, load_snapshot
from ozon_sync.catalog import capture_catalog, collect_catalog
from ozon_sync.connections import bind_store, report_target, seller_for_store, sheets_environ
from ozon_sync.import_orders import normalize_postings
from ozon_sync.group_mapping import group_mapping
from ozon_sync.report import ReportClient, ReportError
from ozon_sync.seller import SellerClient


POSTING = {"posting_number": "same", "products": [{"sku": 42, "quantity": 2}]}
START = date(2026, 11, 14)
END = date(2026, 11, 16)


class FakeSeller:
    def _request_page(self, path, data):
        if path.endswith("/product/list"):
            archived = data["filter"]["visibility"] == "ARCHIVED"
            items = [] if archived else [{"product_id": 7, "sku": 42, "offer_id": "same"}]
            return {"result": {"total": len(items), "items": items}}, b""
        return {"items": [{
            "id": 7, "sku": 42, "offer_id": "same", "name": "Observed name",
            "sources": [{"sku": 42, "source": "fbo"}, {"sku": 43, "source": "fbs"}],
            "statuses": {"status": "processed"}, "is_archived": False,
        }]}, b""

    def list_postings(self, scheme, since, to, *, page_observer):
        payload = {"has_next": False, "postings": [POSTING] if scheme == "FBO" else []}
        page_observer(1, json.dumps(payload).encode(), payload)


class StoreIsolationTests(unittest.TestCase):
    def test_split_order_keeps_item_units_separate_from_order_count_and_store(self):
        class SplitSeller(FakeSeller):
            def list_postings(self, scheme, since, to, *, page_observer):
                parts = [
                    {"posting_number": "first", "order_number": "same-order",
                     "products": [{"sku": 42, "quantity": 2}]},
                    {"posting_number": "second", "order_number": "same-order",
                     "products": [{"sku": 42, "quantity": 1}]},
                ]
                page = {"has_next": False, "postings": [*parts, parts[0]] if scheme == "FBO" else []}
                page_observer(1, json.dumps(page).encode(), page)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            archived = {}
            for alias in ("sportberry", "another"):
                snap = capture(SplitSeller(), START, END, root, store_id=alias)
                _, rows = load_snapshot(root, snap["snapshot_id"], store_id=alias)
                archived[alias] = rows
            rows = archived["sportberry"]
            self.assertEqual(len({row["order_number"] for row in rows}), 1)
            self.assertEqual(len(rows), 2)
            self.assertEqual(sum(row["quantity"] for row in rows), 3)
            self.assertTrue(all(row["store_id"] == "sportberry" for row in rows))
            self.assertFalse({row["record_key"] for row in rows} & {
                row["record_key"] for row in archived["another"]
            })

    def test_same_sku_and_offer_have_separate_catalogs_archives_and_raw_keys(self):
        client = FakeSeller()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            row_keys, archive_keys = [], []
            for alias in ("sportberry", "another"):
                catalog = capture_catalog(client, alias, root)
                self.assertEqual(catalog["skus"], 2)
                path = Path(catalog["catalog"])
                self.assertEqual(path.parent.parent, root / "catalog" / alias)
                row = json.loads(path.read_text().splitlines()[0])
                self.assertEqual(row["report_group"], "SportBerry" if alias == "sportberry" else None)
                row_keys.append(row["key"])
                result = capture(client, START, END, root, store_id=alias)
                manifest, rows = load_snapshot(root, result["snapshot_id"], store_id=alias)
                self.assertEqual(manifest["store_id"], alias)
                archive_keys.append(rows[0]["record_key"])
                self.assertTrue((root / "stores" / alias / "raw" / result["snapshot_id"]).is_dir())
                with self.assertRaises(ArchiveError):
                    load_snapshot(root, result["snapshot_id"], store_id="unrelated")
            self.assertEqual(row_keys, [["sportberry", "42"], ["another", "42"]])
            self.assertNotEqual(*archive_keys)
        first = normalize_postings("shop A", "FBO", [POSTING])[0][0]
        second = normalize_postings("shop B", "FBO", [POSTING])[0][0]
        self.assertNotEqual(first, second)

    def test_catalog_fails_closed_on_incomplete_listing(self):
        class BadSeller(FakeSeller):
            def _request_page(self, path, data):
                return {"result": {"total": 2, "items": [{"product_id": 7}], "last_id": ""}}, b""
        with self.assertRaisesRegex(ValueError, "pagination"):
            collect_catalog(BadSeller(), "sportberry", observed_at="2026-11-17T00:00:00Z")

    def test_catalog_follows_cursor_and_includes_archived_cards(self):
        class PagedSeller(FakeSeller):
            def _request_page(self, path, data):
                if path.endswith("/product/list"):
                    if data["filter"]["visibility"] == "ARCHIVED":
                        return {"result": {"total": 1, "items": [{"product_id": 9}]}}, b""
                    if data["last_id"] == "":
                        return {"result": {"total": 2, "last_id": "next", "items": [{"product_id": 7}]}}, b""
                    if data["last_id"] == "next":
                        return {"result": {"total": 2, "items": [{"product_id": 8}]}}, b""
                return {"items": [
                    {"id": n, "sku": int(n) + 100, "is_archived": n == "9"}
                    for n in data["product_id"]
                ]}, b""
        summary, rows, missing = collect_catalog(PagedSeller(), "sportberry", observed_at="2026-11-17T00:00:00Z")
        self.assertEqual(summary["populations"]["ALL"]["pages"], 2)
        self.assertEqual(summary["archived_skus"], 1)
        self.assertEqual(len(rows), 3)
        self.assertEqual(missing, [])
        self.assertTrue(all(row["report_group"] == "SportBerry" for row in rows))

    def test_group_is_scoped_to_observed_sku_store_and_approved_period(self):
        for sku in ("1173963151", "archive-sku"):
            status = group_mapping("sportberry", sku, START, {sku})
            self.assertEqual(status["report_group"], "SportBerry")
            self.assertEqual(status["report_group_rule"], "sportberry-all-skus-v1")
        for alias, sku, on in (
            ("other", "1173963151", START),
            ("sportberry", "unobserved", START),
            ("sportberry", "1173963151", date(2026, 11, 13)),
        ):
            self.assertIsNone(group_mapping(alias, sku, on, {"1173963151"})["report_group"])

    def test_other_store_requires_separate_credentials_and_explicit_target(self):
        env = {"OZON_CLIENT_ID": "first", "OZON_API_KEY": "fake", "GOOGLE_SERVICE_ACCOUNT_JSON": "fake"}
        seller_for_store("sportberry", env)
        with self.assertRaises(ValueError):
            seller_for_store("another", env)
        with self.assertRaises(ValueError):
            sheets_environ("another", env)
        with self.assertRaises(ValueError):
            report_target({"store_id": "sportberry"}, "another")

    def test_local_binding_rejects_alias_reuse_or_other_cabinet(self):
        with TemporaryDirectory() as tmp:
            one = SellerClient("first", "fake")
            two = SellerClient("second", "fake")
            bind_store(tmp, "sportberry", one)
            bind_store(tmp, "sportberry", one)
            with self.assertRaises(ValueError):
                bind_store(tmp, "sportberry", two)
            with self.assertRaises(ValueError):
                bind_store(tmp, "other", one)
            bind_store(tmp, "other", two)

    def test_report_rejects_other_store_archive_before_read(self):
        class MockSheet:
            spreadsheet_id = "test"
            def read_cells(self, *_):
                raise AssertionError("must fail before reaching Sheets")
        req = {
            "store_id": "another", "spreadsheet_id": "test", "sheet": "Report", "range": "A1",
            "period": {"moscow_start": START.isoformat(), "moscow_end_exclusive": END.isoformat()},
            "rules_version": "oz-005-v1",
            "cells": [{"A1": "A1", "metric": "posting_item_quantity", "proposed_value": 2,
                       "source": [], "reason": "mock"}],
        }
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = capture(FakeSeller(), START, END, root, store_id="sportberry")
            snapshot = load_snapshot(root, result["snapshot_id"], store_id="sportberry")
            with self.assertRaises(ReportError):
                ReportClient(MockSheet()).preview(req, snapshot)
