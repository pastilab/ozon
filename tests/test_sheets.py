from copy import deepcopy
import unittest

from ozon_sync.sheets import SheetsError, SheetsWriter


HEADERS = ("row_key", "observed_price")
RAW_ID = 17
REPORT_ID = 43


def cell(value):
    return {"userEnteredValue": {"stringValue": value}}


def sheet_properties(sheet_id, title):
    return {
        "sheetId": sheet_id,
        "title": title,
        "sheetType": "GRID",
        "gridProperties": {"columnCount": 12, "rowCount": 100},
    }


class Response:
    def __init__(self, payload, status=200):
        self.status_code = status
        self.payload = payload

    def json(self):
        return deepcopy(self.payload)


class MemorySheets:
    def __init__(self, raw_rows=None):
        self.report = sheet_properties(REPORT_ID, "по дням Ozon")
        self.raw = sheet_properties(RAW_ID, "ozon_raw") if raw_rows is not None else None
        self.report_rows = [[{"userEnteredValue": {"formulaValue": "=SUM(B1:B9)"}}]]
        self.rows = deepcopy(raw_rows) if raw_rows is not None else []
        self.gets = []
        self.writes = []
        self.fail_write = False
        self.skip_write = False

    def get(self, url, *, params, timeout, allow_redirects):
        if allow_redirects:
            raise AssertionError("Do not follow authenticated redirects")
        self.gets.append((url, deepcopy(params)))
        if not params.get("ranges"):
            sheets = [{"properties": self.report}]
            if self.raw:
                sheets.append({"properties": self.raw})
            return Response({"sheets": sheets})
        if self.raw is None or "ozon_raw" not in str(params["ranges"]):
            raise AssertionError("Grid read must be limited to the raw tab")
        data = {"startRow": 0, "startColumn": 0}
        if self.rows:
            data["rowData"] = [
                {"values": [
                    {name: item[name] for name in ("userEnteredValue", "effectiveValue") if name in item}
                    for item in row[:len(HEADERS)]
                ]}
                for row in self.rows
            ]
        return Response({"sheets": [{"properties": self.raw, "data": [data]}]})

    def post(self, url, *, json, timeout, allow_redirects):
        if allow_redirects or not url.endswith(":batchUpdate"):
            raise AssertionError("Expected one spreadsheet batch update")
        self.writes.append(deepcopy(json["requests"]))
        if self.fail_write:
            return Response({"error": {"message": "private-message-sentinel"}}, 403)
        if self.skip_write:
            return Response({"replies": [{} for _ in json["requests"]]})
        for request in json["requests"]:
            if "addSheet" in request:
                properties = request["addSheet"]["properties"]
                if self.raw is not None or properties["title"] != "ozon_raw":
                    raise AssertionError("Only a missing ozon_raw tab may be created")
                self.raw = {**sheet_properties(properties["sheetId"], "ozon_raw"), **properties}
                continue
            if "appendDimension" in request:
                if request["appendDimension"]["sheetId"] != self.raw["sheetId"]:
                    raise AssertionError("Grid growth targeted a different tab")
                continue
            if "appendCells" in request:
                update = request["appendCells"]
                start = {"sheetId": update["sheetId"], "rowIndex": len(self.rows)}
            else:
                update = request["updateCells"]
                start = update.get("start", update.get("range"))
            if start["sheetId"] != self.raw["sheetId"] or update["fields"] != "userEnteredValue":
                raise AssertionError("Update must target raw values only")
            column = start.get("columnIndex", start.get("startColumnIndex", 0))
            first_row = start.get("rowIndex", start.get("startRowIndex", 0))
            for index, row in enumerate(update["rows"], first_row):
                if column + len(row["values"]) > len(HEADERS):
                    raise AssertionError("Update touched a user-managed column")
                while len(self.rows) <= index:
                    self.rows.append([])
                for offset, value in enumerate(row["values"], column):
                    while len(self.rows[index]) <= offset:
                        self.rows[index].append({})
                    target = self.rows[index][offset]
                    if "userEnteredValue" in value:
                        target["userEnteredValue"] = value["userEnteredValue"]
                    else:
                        target.pop("userEnteredValue", None)
        return Response({"replies": [{} for _ in json["requests"]]})


class SheetsWriterTests(unittest.TestCase):
    def writer(self, sheets):
        return SheetsWriter("copied-sheet-id", sheets)

    def test_dry_run_does_not_create_a_tab_or_write_cells(self):
        sheets = MemorySheets()
        result = self.writer(sheets).sync(HEADERS, [("key", "100.00")])
        self.assertEqual(result["inserted"], 1)
        self.assertFalse(result["written"])
        self.assertIsNone(sheets.raw)
        self.assertFalse(sheets.writes)

    def test_empty_source_does_not_create_raw_tab_or_touch_report(self):
        sheets = MemorySheets()
        result = self.writer(sheets).sync(HEADERS, [], write=True)
        self.assertEqual(result["inserted"], 0)
        self.assertFalse(result["written"])
        self.assertIsNone(sheets.raw)
        self.assertFalse(sheets.writes)

    def test_insert_repeat_and_update_preserve_report_user_formula_and_notes(self):
        sheets = MemorySheets()
        original_report = deepcopy(sheets.report_rows)
        writer = self.writer(sheets)

        first = writer.sync(HEADERS, [("000123", "=source-text")], write=True)
        self.assertEqual(first["inserted"], 1)
        self.assertEqual(len(sheets.writes), 1)
        self.assertEqual(sheets.raw["title"], "ozon_raw")
        self.assertEqual(sheets.rows[1], [cell("000123"), cell("=source-text")])
        sheets.rows[1][1]["note"] = "note on the managed price cell"
        user_formula = {"userEnteredValue": {"formulaValue": "=B2*2"}, "note": "keep"}
        sheets.rows[1].append(user_formula.copy())

        repeat = writer.sync(HEADERS, [("000123", "=source-text")], write=True)
        self.assertEqual(repeat["unchanged"], 1)
        self.assertEqual(len(sheets.writes), 1)
        update = writer.sync(HEADERS, [("000123", "150.00")], write=True)
        self.assertEqual(update["inserted"], 0)
        self.assertEqual(update["updated"], 1)
        self.assertEqual(len(sheets.rows), 2)
        self.assertEqual(sheets.rows[1][1], {**cell("150.00"), "note": "note on the managed price cell"})
        self.assertEqual(sheets.rows[1][2], user_formula)
        self.assertEqual(sheets.report_rows, original_report)

    def test_append_leaves_user_formula_below_managed_rows_intact(self):
        formula_row = [{}, {}, {"userEnteredValue": {"formulaValue": "=B2*2"}}]
        sheets = MemorySheets([[cell(value) for value in HEADERS], formula_row])

        result = self.writer(sheets).sync(HEADERS, [("key", "100.00")], write=True)

        self.assertEqual(result["inserted"], 1)
        self.assertEqual(sheets.rows, [
            [cell(value) for value in HEADERS],
            formula_row,
            [cell("key"), cell("100.00")],
        ])

    def test_unexpected_header_or_duplicate_stored_keys_stop_before_write(self):
        for rows in (
            [[cell("different header")]],
            [[cell(value) for value in HEADERS], [cell("key")], [cell("key")]],
        ):
            with self.subTest(rows=rows):
                sheets = MemorySheets(rows)
                with self.assertRaises(SheetsError):
                    self.writer(sheets).sync(HEADERS, [("key", "100.00")], write=True)
                self.assertFalse(sheets.writes)

    def test_failed_batch_does_not_return_success_or_disclose_remote_details(self):
        sheets = MemorySheets()
        sheets.fail_write = True
        with self.assertRaises(SheetsError) as failure:
            self.writer(sheets).sync(HEADERS, [("key", "100.00")], write=True)
        self.assertNotIn("private-message-sentinel", str(failure.exception))
        self.assertEqual(len(sheets.writes), 1)

    def test_formula_in_managed_cells_blocks_write(self):
        formula = {"userEnteredValue": {"formulaValue": "=100"}}
        sheets = MemorySheets([[cell(value) for value in HEADERS], [cell("key"), formula]])

        with self.assertRaises(SheetsError):
            self.writer(sheets).sync(HEADERS, [("key", "100.00")], write=True)

        self.assertFalse(sheets.writes)
        self.assertEqual(sheets.rows[1][1], formula)

    def test_unverified_batch_is_not_reported_as_success_or_retried(self):
        sheets = MemorySheets([[cell(value) for value in HEADERS]])
        sheets.skip_write = True

        with self.assertRaisesRegex(SheetsError, "did not verify"):
            self.writer(sheets).sync(HEADERS, [("key", "100.00")], write=True)

        self.assertEqual(len(sheets.writes), 1)
