from copy import deepcopy
import unittest
from unittest.mock import Mock

from ozon_sync.report import ReportClient, ReportError, ReportSheets


SHEET_ID = 18
SPREADSHEET_ID = "mock-spreadsheet"
TAB = "по дням Ozon"
PERIOD = {"moscow_start": "2026-11-14", "moscow_end_exclusive": "2026-11-16"}
RECORD_KEY = "mock-record"
RULE = "oz-005-v1"
FORMULA = {"formulaValue": "=SUM(A1:A4)"}


def proposal(address="B5", metric="posting_item_quantity", proposed_value=2):
    return {
        "A1": address,
        "metric": metric,
        "proposed_value": proposed_value,
        "source": [RECORD_KEY],
        "reason": "Verified raw item quantity",
    }


def request(*proposals):
    return {
        "spreadsheet_id": SPREADSHEET_ID,
        "sheet": TAB,
        "range": "B5:C5",
        "period": PERIOD.copy(),
        "rules_version": RULE,
        "cells": list(proposals),
    }


def snapshot():
    return (
        {
            "schema_version": 1,
            "snapshot_id": "mock-snapshot",
            "complete": True,
            "window": PERIOD.copy(),
        },
        [{
            "record_key": RECORD_KEY,
            "quantity": 2,
            "units": {"quantity": "items"},
            "identity_status": "unique_sku",
            "source_ref": {
                "path": "fbo-0001.json",
                "page": 1,
                "posting_index": 0,
                "product_index": 0,
            },
        }],
    )


class MemoryReportSheets:
    spreadsheet_id = SPREADSHEET_ID

    def __init__(self, values=None):
        self.values = deepcopy(values or {})
        self.writes = []
        self.reads = []

    def read_cells(self, sheet, a1_range):
        if sheet != TAB:
            raise AssertionError("Preview and Apply must target the selected tab")
        self.reads.append(a1_range)
        return SHEET_ID, deepcopy(self.values)

    def write_cells(self, sheet_id, updates):
        if sheet_id != SHEET_ID:
            raise AssertionError("Apply must write to the verified tab")
        self.writes.append(deepcopy(updates))
        for address, value in updates.items():
            self.values[address] = {"userEnteredValue": {"numberValue": value}}


class ReportTests(unittest.TestCase):
    def approval(self, preview, *addresses):
        return {"preview_digest": preview["digest"], "approved_cells": list(addresses)}

    def test_preview_is_read_only_and_apply_updates_only_approved_cell(self):
        sheets = MemoryReportSheets({"C5": {"userEnteredValue": FORMULA}})
        client = ReportClient(sheets)
        context = snapshot()
        preview = client.preview(request(proposal(), proposal("C5")), context)

        self.assertEqual(sheets.writes, [])
        self.assertEqual(preview["cells"][0]["A1"], "B5")
        self.assertEqual(preview["cells"][0]["proposed_value"], 2)
        self.assertEqual(preview["cells"][1]["status"], "formula_conflict")
        result = client.apply(preview, self.approval(preview, "B5"), context)
        self.assertEqual(result["written"], 1)
        self.assertEqual(sheets.writes, [{"B5": 2}])
        self.assertEqual(sheets.values["C5"], {"userEnteredValue": FORMULA})

        repeated = client.apply(preview, self.approval(preview, "B5"), context)
        self.assertEqual(repeated["written"], 0)
        self.assertEqual(repeated["already_applied"], 1)
        self.assertEqual(sheets.writes, [{"B5": 2}])

    def test_recheck_aborts_entire_approved_batch_if_one_cell_changed(self):
        sheets = MemoryReportSheets()
        client = ReportClient(sheets)
        context = snapshot()
        preview = client.preview(request(proposal(), proposal("C5")), context)
        sheets.values["C5"] = {"userEnteredValue": FORMULA}

        with self.assertRaises(ReportError):
            client.apply(preview, self.approval(preview, "B5", "C5"), context)

        self.assertEqual(sheets.writes, [])

    def test_wrong_digest_or_unapproved_address_cannot_write(self):
        sheets = MemoryReportSheets()
        client = ReportClient(sheets)
        context = snapshot()
        preview = client.preview(request(proposal()), context)
        approvals = (
            {"preview_digest": "different-preview", "approved_cells": ["B5"]},
            self.approval(preview, "C5"),
        )
        for approval in approvals:
            with self.subTest(approval=approval):
                with self.assertRaises(ReportError):
                    client.apply(preview, approval, context)

        self.assertEqual(sheets.writes, [])

    def test_changed_proposal_with_original_approval_cannot_write(self):
        sheets = MemoryReportSheets()
        client = ReportClient(sheets)
        context = snapshot()
        preview = client.preview(request(proposal()), context)
        tampered = deepcopy(preview)
        tampered["cells"][0]["proposed_value"] = 3

        with self.assertRaises(ReportError):
            client.apply(tampered, self.approval(preview, "B5"), context)

        self.assertEqual(sheets.writes, [])

    def test_apply_requires_same_verified_snapshot_evidence(self):
        sheets = MemoryReportSheets()
        client = ReportClient(sheets)
        context = snapshot()
        preview = client.preview(request(proposal()), context)
        for field, value in (("quantity", 3), ("identity_status", "unconfirmed")):
            with self.subTest(field=field):
                changed = deepcopy(context)
                changed[1][0][field] = value
                with self.assertRaises(ReportError):
                    client.apply(preview, self.approval(preview, "B5"), changed)
        self.assertEqual(sheets.writes, [])

    def test_unsupported_turnover_and_existing_formula_cannot_write(self):
        context = snapshot()
        for candidate, existing, expected_status in (
            (proposal(metric="turnover"), {}, "unsupported_metric"),
            (proposal(), {"B5": {"userEnteredValue": FORMULA}}, "formula_conflict"),
        ):
            with self.subTest(status=expected_status):
                sheets = MemoryReportSheets(existing)
                client = ReportClient(sheets)
                preview = client.preview(request(candidate), context)
                self.assertEqual(preview["cells"][0]["status"], expected_status)

                with self.assertRaises(ReportError):
                    client.apply(preview, self.approval(preview, "B5"), context)

                self.assertEqual(sheets.writes, [])

    def test_out_of_range_cell_never_reaches_apply(self):
        sheets = MemoryReportSheets()
        client = ReportClient(sheets)

        with self.assertRaises(ReportError):
            client.preview(request(proposal("D5")), snapshot())

        self.assertEqual(sheets.writes, [])


class ReportSheetsTests(unittest.TestCase):
    def test_qualified_range_and_batch_addressing_preserve_other_cell_fields(self):
        sheet_name = "Продажи 'Ozon'"
        session = Mock()
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = {"sheets": [{
            "properties": {
                "sheetId": SHEET_ID,
                "title": sheet_name,
                "sheetType": "GRID",
                "gridProperties": {"rowCount": 50, "columnCount": 50},
            },
            "data": [{
                "startRow": 4,
                "startColumn": 26,
                "rowData": [{"values": [{}, {"userEnteredValue": FORMULA}]}],
            }],
        }]}
        session.post.return_value.status_code = 200
        client = ReportSheets(SPREADSHEET_ID, session)

        sheet_id, observed = client.read_cells(sheet_name, "AA5:AB5")
        self.assertEqual(sheet_id, SHEET_ID)
        self.assertEqual(observed, {"AB5": {"userEnteredValue": FORMULA}})
        self.assertEqual(session.get.call_args.kwargs["params"]["ranges"], "'Продажи ''Ozon'''!AA5:AB5")
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
        session.post.assert_not_called()

        client.write_cells(sheet_id, {"AA5": 2})
        self.assertTrue(session.post.call_args.args[0].endswith(":batchUpdate"))
        self.assertFalse(session.post.call_args.kwargs["allow_redirects"])
        self.assertEqual(session.post.call_args.kwargs["json"], {
            "requests": [{"updateCells": {
                "start": {"sheetId": SHEET_ID, "rowIndex": 4, "columnIndex": 26},
                "rows": [{"values": [{"userEnteredValue": {"numberValue": 2}}]}],
                "fields": "userEnteredValue",
            }}],
        })
