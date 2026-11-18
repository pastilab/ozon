"""Preview explicit report changes and apply only owner-approved empty-cell fills."""

from datetime import date, datetime
import hashlib
import json
import math
import os
import re

from .sheets import SheetsError, SheetsWriter, _column_letter
from .connections import store_alias
from .reporting_dates import moscow_date


RULES_VERSION = "oz-005-v1"
_QUANTITY_METRIC = "posting_item_quantity"
_PERIOD_KEYS = ("moscow_start", "moscow_end_exclusive")
_TARGET_KEYS = ("spreadsheet_id", "sheet", "range", "period", "rules_version")
_REQUEST_CELL_KEYS = {"A1", "metric", "proposed_value", "source", "reason"}
_MAX_GRID_CELLS = 10_000
_MAX_PREVIEW_CELLS = 1000
_MAX_EXACT_INTEGER = (1 << 53) - 1
_CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})", re.ASCII)
_SPREADSHEET = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)
_GRID_FIELDS = (
    "sheets(properties(sheetId,title,sheetType,gridProperties(rowCount,columnCount)),"
    "data(startRow,startColumn,rowData(values(userEnteredValue,effectiveValue))))"
)


class ReportError(SheetsError):
    """A report request is invalid or a proposed change cannot safely be applied."""


def _address(value):
    match = _CELL.fullmatch(value.upper()) if isinstance(value, str) else None
    if not match:
        raise ReportError("Use a cell-only A1 address, for example B12")
    column = 0
    for letter in match[1]:
        column = column * 26 + ord(letter) - ord("A") + 1
    return int(match[2]) - 1, column - 1


def _bounds(a1_range):
    parts = a1_range.split(":") if isinstance(a1_range, str) else []
    if len(parts) not in (1, 2):
        raise ReportError("Use a bounded cell range, for example B12:C16")
    top, left = _address(parts[0])
    bottom, right = _address(parts[-1])
    if bottom < top or right < left or (bottom - top + 1) * (right - left + 1) > _MAX_GRID_CELLS:
        raise ReportError("Report range is reversed or too large")
    return top, left, bottom, right


def _period(value):
    message = "Specify an ordered, half-open Moscow period using ISO dates"
    if not isinstance(value, dict) or set(value) != set(_PERIOD_KEYS):
        raise ReportError(message)
    raw_dates = tuple(value[key] for key in _PERIOD_KEYS)
    try:
        start, end = map(date.fromisoformat, raw_dates)
    except (TypeError, ValueError):
        raise ReportError(message) from None
    if start >= end or raw_dates != (start.isoformat(), end.isoformat()):
        raise ReportError(message)
    if end > moscow_date():
        raise ReportError("Select only completed Moscow calendar days")
    return dict(value)


def _digest(value):
    try:
        payload = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ReportError("Report artifact contains invalid JSON data") from None
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def _request(request, spreadsheet_id):
    required = {*_TARGET_KEYS, "cells"}
    if not isinstance(request, dict) or set(request) not in (required, required | {"store_id"}):
        raise ReportError("Invalid report request")
    if (
        not isinstance(spreadsheet_id, str) or not _SPREADSHEET.fullmatch(spreadsheet_id)
        or request["spreadsheet_id"] != spreadsheet_id
    ):
        raise ReportError("Report request targets a different spreadsheet")
    sheet = request["sheet"]
    if not isinstance(sheet, str) or not sheet.strip():
        raise ReportError("Specify an existing worksheet name")
    if request["rules_version"] != RULES_VERSION:
        raise ReportError("Unsupported report rules version")
    period = _period(request["period"])
    top, left, bottom, right = _bounds(request["range"])
    if not isinstance(request["cells"], list) or not 1 <= len(request["cells"]) <= _MAX_PREVIEW_CELLS:
        raise ReportError("Specify a bounded, nonempty list of report cells")

    cells = {}
    for cell in request["cells"]:
        if not isinstance(cell, dict) or set(cell) != _REQUEST_CELL_KEYS:
            raise ReportError("Each requested cell needs an address, metric, value, source and reason")
        row, column = _address(cell["A1"])
        address = cell["A1"].upper()
        if not (top <= row <= bottom and left <= column <= right) or address in cells:
            raise ReportError("Requested cells must be unique and within the report range")
        if any(not isinstance(cell[key], str) or not cell[key].strip() for key in ("metric", "reason")):
            raise ReportError("Provide a metric and reason for every requested cell")
        references = cell["source"]
        if not isinstance(references, list) or any(not isinstance(key, str) or not key for key in references):
            raise ReportError("Sources must be a list of archive record keys")
        value = cell["proposed_value"]
        if value is not None and type(value) not in (str, int, bool, float):
            raise ReportError("Proposed values must be JSON scalars")
        if type(value) is float and not math.isfinite(value):
            raise ReportError("Proposed numbers must be finite")
        cells[address] = {**cell, "A1": address}

    target = {key: request[key] for key in _TARGET_KEYS}
    if "store_id" in request:
        target["store_id"] = store_alias(request["store_id"])
    target.update(range=request["range"].upper(), period=period)
    return target, cells


def _evidence(snapshot, period, store_id=None):
    if snapshot is None:
        return {"snapshot_id": None, "snapshot_digest": None}, {}
    if not isinstance(snapshot, (tuple, list)) or len(snapshot) != 2:
        raise ReportError("Invalid verified archive")
    manifest, records = snapshot
    if (
        not isinstance(manifest, dict) or manifest.get("complete") is not True
        or type(manifest.get("schema_version")) is not int
        or manifest["schema_version"] != (1 if store_id is None else 2)
        or manifest.get("store_id") != store_id
        or not isinstance(manifest.get("snapshot_id"), str) or not manifest["snapshot_id"]
        or not isinstance(manifest.get("window"), dict)
        or any(manifest["window"].get(key) != period[key] for key in _PERIOD_KEYS)
        or not isinstance(records, (tuple, list))
    ):
        raise ReportError("The verified complete archive must cover the requested Moscow period")
    captured_at = manifest.get("captured_at_utc")
    reporting_end = date.fromisoformat(period["moscow_end_exclusive"])
    if captured_at is not None and moscow_date(datetime.fromisoformat(captured_at)) < reporting_end:
        raise ReportError("Fetch a fresh archive after the final reporting day has ended")
    by_key = {}
    for record in records:
        key = record.get("record_key") if isinstance(record, dict) else None
        if not isinstance(key, str) or not key or key in by_key or record.get("store_id") != store_id:
            raise ReportError("The archive contains missing or duplicate record keys")
        by_key[key] = record
    return {"snapshot_id": manifest["snapshot_id"], "snapshot_digest": _digest(manifest)}, by_key


def _evaluate(cell, records):
    if cell["metric"] != _QUANTITY_METRIC:
        return "unsupported_metric", []
    if len(cell["source"]) != 1 or cell["source"][0] not in records:
        return "source_missing", []
    record = records[cell["source"][0]]
    proposed = cell["proposed_value"]
    units = record.get("units")
    source_ref = record.get("source_ref")
    if (
        type(proposed) is not int or not 0 <= proposed <= _MAX_EXACT_INTEGER
        or type(record.get("quantity")) is not int or proposed != record["quantity"]
        or record.get("identity_status") != "unique_sku"
        or not isinstance(units, dict) or units.get("quantity") != "items"
        or not isinstance(source_ref, dict) or not source_ref
    ):
        return "evidence_mismatch", []
    return "ready", [{**source_ref, "record_key": record["record_key"]}]


def _observed(state):
    if not isinstance(state, dict):
        raise ReportError("Invalid cell returned by Google Sheets")
    entered = state.get("userEnteredValue")
    effective = state.get("effectiveValue")
    if any(value is not None and not isinstance(value, dict) for value in (entered, effective)):
        raise ReportError("Invalid cell value returned by Google Sheets")
    return entered or effective or None


def _numeric_match(value, proposed):
    if not isinstance(value, dict) or set(value) != {"numberValue"}:
        return False
    number = value["numberValue"]
    return type(number) in (int, float) and number == proposed


class ReportClient:
    """Use a bounded worksheet adapter and an independently verified local archive."""

    def __init__(self, sheets):
        self._sheets = sheets

    def preview(self, request, snapshot=None):
        """Read target cells; unsupported requests remain visible and unwritable."""
        target, cells = _request(request, self._sheets.spreadsheet_id)
        archive, records = _evidence(snapshot, target["period"], target.get("store_id"))
        sheet_id, current = self._sheets.read_cells(target["sheet"], target["range"])
        proposals = []
        for address, cell in cells.items():
            state = current.get(address, {})
            previous = _observed(state)
            status, source = _evaluate(cell, records)
            confidence = "confirmed_source" if status == "ready" else "unconfirmed"
            if previous and "formulaValue" in previous:
                status = "formula_conflict"
            elif status == "ready" and previous is not None:
                entered = state.get("userEnteredValue")
                status = "already_matches" if _numeric_match(entered, cell["proposed_value"]) else "conflict"
            proposals.append({
                **cell,
                "sheet": target["sheet"],
                "previous_value_or_formula": previous,
                "record_keys": cell["source"],
                "source": source,
                "confidence": confidence,
                "status": status,
            })
        preview = {**target, **archive, "sheet_id": sheet_id, "cells": proposals}
        return {**preview, "digest": _digest(preview)}

    def apply(self, preview, approval, snapshot):
        """Validate the owner's explicit selection, reread, then write only empty cells."""
        if (
            not isinstance(preview, dict) or not isinstance(approval, dict)
            or set(approval) != {"preview_digest", "approved_cells"}
        ):
            raise ReportError("Apply requires a preview and owner approval artifact")
        artifact = {key: value for key, value in preview.items() if key != "digest"}
        digest = _digest(artifact)
        addresses = approval.get("approved_cells")
        if (
            preview.get("digest") != digest or approval.get("preview_digest") != digest
            or not isinstance(addresses, list) or not addresses
            or any(not isinstance(address, str) for address in addresses)
            or len(set(addresses)) != len(addresses)
        ):
            raise ReportError("Owner approval must match the unchanged preview and select unique cells")
        try:
            request = {key: preview[key] for key in _TARGET_KEYS}
            if "store_id" in preview:
                request["store_id"] = preview["store_id"]
            request["cells"] = [
                {
                    "A1": cell["A1"], "metric": cell["metric"], "proposed_value": cell["proposed_value"],
                    "source": cell["record_keys"], "reason": cell["reason"],
                }
                for cell in preview["cells"]
            ]
            entries = {cell["A1"]: cell for cell in preview["cells"]}
        except (KeyError, TypeError):
            raise ReportError("Invalid report preview artifact") from None
        target, cells = _request(request, self._sheets.spreadsheet_id)
        archive, records = _evidence(snapshot, target["period"], target.get("store_id"))
        if snapshot is None or any(preview.get(key) != value for key, value in archive.items()):
            raise ReportError("Apply requires the same verified complete archive as preview")

        approved = {}
        for address in addresses:
            entry = entries.get(address)
            if not entry or entry.get("status") != "ready" or entry.get("previous_value_or_formula") is not None:
                raise ReportError("Owner selected a cell that was not an eligible empty-cell proposal")
            status, source = _evaluate(cells[address], records)
            if status != "ready" or source != entry.get("source"):
                raise ReportError("Approved value no longer matches the verified source record")
            approved[address] = cells[address]["proposed_value"]

        sheet_id, current = self._sheets.read_cells(target["sheet"], target["range"])
        if sheet_id != preview.get("sheet_id"):
            raise ReportError("The worksheet changed after preview")
        changes = {}
        for address, proposed in approved.items():
            state = current.get(address, {})
            if _observed(state) is None:
                changes[address] = proposed
            elif not _numeric_match(state.get("userEnteredValue"), proposed):
                raise ReportError(f"Report cell {address} changed after preview. No changes were sent.")
        if changes:
            self._sheets.write_cells(sheet_id, changes)
            verified_id, verified = self._sheets.read_cells(target["sheet"], target["range"])
            if verified_id != sheet_id or any(
                not _numeric_match(verified.get(address, {}).get("userEnteredValue"), proposed)
                for address, proposed in approved.items()
            ):
                raise ReportError("A write was submitted but the approved report values could not be verified")
        return {"written": len(changes), "already_applied": len(approved) - len(changes)}


class ReportSheets(SheetsWriter):
    """Read exact grid cells and send one targeted Google Sheets batch update."""

    def __init__(self, spreadsheet_id, session):
        super().__init__(spreadsheet_id, session)
        self.spreadsheet_id = spreadsheet_id

    @classmethod
    def from_env(cls, spreadsheet_id, environ=None):
        env = os.environ if environ is None else environ
        return super().from_env({
            "GOOGLE_SPREADSHEET_ID": spreadsheet_id,
            "GOOGLE_SERVICE_ACCOUNT_JSON": env.get("GOOGLE_SERVICE_ACCOUNT_JSON", ""),
        })

    def read_cells(self, sheet, a1_range):
        top, left, bottom, right = _bounds(a1_range)
        quoted = sheet.replace("'", "''")
        sheets = self._get(ranges=f"'{quoted}'!{a1_range}", fields=_GRID_FIELDS)
        target = sheets[0] if len(sheets) == 1 and isinstance(sheets[0], dict) else {}
        properties = target.get("properties")
        if not isinstance(properties, dict):
            raise ReportError("Google Sheets omitted the requested worksheet properties")
        sheet_id = properties.get("sheetId")
        grid = properties.get("gridProperties")
        if (
            properties.get("title") != sheet or properties.get("sheetType", "GRID") != "GRID"
            or type(sheet_id) is not int or sheet_id < 0
            or not isinstance(grid, dict)
            or type(grid.get("rowCount")) is not int or grid["rowCount"] <= bottom
            or type(grid.get("columnCount")) is not int or grid["columnCount"] <= right
        ):
            raise ReportError("Google Sheets returned an unexpected worksheet or range")
        datasets = target.get("data")
        if not isinstance(datasets, list) or len(datasets) != 1 or not isinstance(datasets[0], dict):
            raise ReportError("Google Sheets omitted the requested grid data")
        data = datasets[0]
        rows = data.get("rowData", [])
        if (
            data.get("startRow", 0) != top or data.get("startColumn", 0) != left
            or not isinstance(rows, list) or len(rows) > bottom - top + 1
        ):
            raise ReportError("Google Sheets returned unexpected grid coordinates")
        result = {}
        for row_number, row in enumerate(rows, top + 1):
            values = row.get("values", []) if isinstance(row, dict) else None
            if not isinstance(values, list) or len(values) > right - left + 1:
                raise ReportError("Google Sheets returned unexpected grid cells")
            for column, value in enumerate(values, left + 1):
                if _observed(value) is not None:
                    result[f"{_column_letter(column)}{row_number}"] = value
        return sheet_id, result

    def write_cells(self, sheet_id, updates):
        requests = []
        for address, value in updates.items():
            row, column = _address(address)
            requests.append({"updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": row, "columnIndex": column},
                "rows": [{"values": [{"userEnteredValue": {"numberValue": value}}]}],
                "fields": "userEnteredValue",
            }})
        self._request("write", self._session.post, self._url + ":batchUpdate", json={"requests": requests})
