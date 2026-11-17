from datetime import date
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ozon_sync.archive import ArchiveError, capture, load_snapshot
from ozon_sync.seller import SellerAPIError, SellerClient


START = date(2026, 11, 14)
END = date(2026, 11, 16)
CUSTOMER = "private-customer-sentinel"


def source_page(*postings, cursor="", has_next=False):
    return json.dumps({
        "postings": list(postings),
        "has_next": has_next,
        "cursor": cursor,
    }, indent=2).encode()


def source_posting(number, **kwargs):
    return {
        "posting_number": number,
        "products": [{"sku": "001", "quantity": 2, "price": "20.50"}],
        "customer": {"name": CUSTOMER},
        **kwargs,
    }


def seller(*pages):
    stream = iter(pages)

    def opener(request, *, timeout):
        return BytesIO(next(stream))

    return SellerClient("mock-client", "mock-key", attempts=1, opener=opener)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)

    def test_complete_archive_preserves_exact_pages_and_normalized_provenance(self):
        first = source_page(source_posting("posting-1"), cursor="next", has_next=True)
        second = source_page(source_posting("posting-2"))
        third = source_page(source_posting("posting-1"))
        result = capture(seller(first, second, third), START, END, self.data)
        snapshot_id = result["snapshot_id"]
        manifest, records = load_snapshot(self.data, snapshot_id)

        self.assertTrue(manifest["complete"])
        self.assertEqual(manifest["window"]["moscow_start"], START.isoformat())
        self.assertEqual(manifest["window"]["moscow_end_exclusive"], END.isoformat())
        raw = self.data / "raw" / snapshot_id
        self.assertEqual((raw / "fbo-0001.json").read_bytes(), first)
        self.assertEqual((raw / "fbo-0002.json").read_bytes(), second)
        self.assertEqual((raw / "fbs-0001.json").read_bytes(), third)
        self.assertEqual(len({record["record_key"] for record in records}), 3)
        self.assertEqual({record["scheme"] for record in records}, {"FBO", "FBS"})
        record = next(item for item in records if item["posting_number"] == "posting-2")
        self.assertEqual(record["quantity"], 2)
        self.assertEqual(record["currency"], "unknown")
        self.assertEqual(record["source_ref"]["page"], 2)
        self.assertEqual(record["source_ref"]["posting_index"], 0)
        self.assertEqual(record["source_ref"]["product_index"], 0)
        self.assertEqual(record["confirmation"]["amount_at_placement"], "unconfirmed")
        self.assertNotIn(CUSTOMER, json.dumps(records))

    def test_empty_complete_source_is_an_explicit_snapshot(self):
        empty = source_page()
        result = capture(seller(empty, empty), START, END, self.data)
        manifest, records = load_snapshot(self.data, result["snapshot_id"])

        self.assertTrue(manifest["complete"])
        self.assertEqual(records, [])

    def test_incomplete_pagination_does_not_publish_snapshot(self):
        first = source_page(source_posting("first"), cursor="next", has_next=True)
        invalid = source_page(source_posting("second"), cursor="next", has_next=True)

        with self.assertRaises((ArchiveError, SellerAPIError)):
            capture(seller(first, invalid), START, END, self.data)

        self.assertFalse(list(self.data.rglob("manifest.json")))
        self.assertFalse(list(self.data.rglob("records.jsonl")))

    def test_failed_raw_publication_rolls_back_normalized_directory(self):
        empty = source_page()
        rename = os.rename

        def fail_raw_rename(source, destination):
            if destination.parent.name == "raw":
                raise OSError("simulated publication failure")
            return rename(source, destination)

        with patch("ozon_sync.archive.os.rename", side_effect=fail_raw_rename):
            with self.assertRaises(ArchiveError):
                capture(seller(empty, empty), START, END, self.data)

        self.assertFalse(list((self.data / "raw").iterdir()))
        self.assertFalse(list((self.data / "normalized").iterdir()))

    def test_tampered_raw_or_normalized_payload_is_rejected(self):
        empty = source_page()
        result = capture(seller(empty, empty), START, END, self.data)
        snapshot_id = result["snapshot_id"]
        for path in (
            self.data / "raw" / snapshot_id / "fbo-0001.json",
            self.data / "normalized" / snapshot_id / "records.jsonl",
        ):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.write_bytes(original + b" ")
                with self.assertRaises(ArchiveError):
                    load_snapshot(self.data, snapshot_id)
                path.write_bytes(original)
