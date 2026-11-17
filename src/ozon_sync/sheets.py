"""Read and upsert source records in the fixed ozon_raw worksheet."""

import json
import os
import re


_TITLE = "ozon_raw"
_SHEETS_ROOT = "https://sheets.googleapis.com/v4/spreadsheets"
_SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
_TOKEN_URI = "https://oauth2.googleapis.com/token"
_METADATA_FIELDS = "sheets(properties(sheetId,title,sheetType,gridProperties(columnCount)))"
_GRID_FIELDS = (
    "sheets(properties(sheetId,title),data(startRow,startColumn,"
    "rowData(values(userEnteredValue,effectiveValue))))"
)


class SheetsError(RuntimeError):
    """A Sheets request or validation failed without exposing record values."""


def _column_letter(number):
    letters = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def _read_text(cell):
    if not isinstance(cell, dict):
        raise SheetsError("Invalid managed Google Sheets cell")
    entered = cell.get("userEnteredValue")
    if not entered and not cell.get("effectiveValue"):
        return ""
    if not isinstance(entered, dict) or set(entered) != {"stringValue"} or not isinstance(entered["stringValue"], str):
        raise SheetsError("Managed cells must contain text or be empty")
    return entered["stringValue"]


def _read_grid(sheet, width, headers):
    data = sheet.get("data", [])
    if not isinstance(data, list) or len(data) > 1:
        raise SheetsError("Invalid ozon_raw grid")
    grid = data[0] if data else {}
    if not isinstance(grid, dict) or grid.get("startColumn", 0) != 0 or grid.get("startRow", 0) != 0:
        raise SheetsError("Unexpected ozon_raw grid location")
    rows = grid.get("rowData", [])
    if not isinstance(rows, list):
        raise SheetsError("Invalid ozon_raw row data")

    header_present = False
    by_key = {}
    for index, raw in enumerate(rows):
        cells = raw.get("values", []) if isinstance(raw, dict) else None
        if not isinstance(cells, list) or len(cells) > width:
            raise SheetsError("Unexpected managed cells in ozon_raw")
        values = tuple(_read_text(cell) for cell in cells)
        values += ("",) * (len(headers) - len(values))
        if index == 0:
            if any(values) and values != headers:
                raise SheetsError("ozon_raw has unexpected managed headers")
            header_present = any(values)
        elif any(values):
            if not header_present or not values[0].strip():
                raise SheetsError("ozon_raw contains a managed row without a valid key or header")
            if values[0] in by_key:
                raise SheetsError("ozon_raw contains duplicate managed keys")
            by_key[values[0]] = (index, values)
    return header_present, by_key


def _cell_rows(rows):
    return [
        {"values": [{"userEnteredValue": {"stringValue": value}} if value else {} for value in row]}
        for row in rows
    ]


def _update_cells(sheet_id, row_index, rows):
    return {"updateCells": {
        "start": {"sheetId": sheet_id, "rowIndex": row_index, "columnIndex": 0},
        "rows": _cell_rows(rows),
        "fields": "userEnteredValue",
    }}


class SheetsWriter:
    """Send one atomic mutation for a complete, validated set of source records."""

    def __init__(self, spreadsheet_id, session):
        if not isinstance(spreadsheet_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet_id):
            raise ValueError("Missing or invalid GOOGLE_SPREADSHEET_ID")
        self._url = f"{_SHEETS_ROOT}/{spreadsheet_id}"
        self._session = session

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ
        if env.get("GOOGLE_RAW_SHEET", _TITLE) != _TITLE:
            raise ValueError("GOOGLE_RAW_SHEET must be ozon_raw")
        spreadsheet_id = env.get("GOOGLE_SPREADSHEET_ID")
        if not isinstance(spreadsheet_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet_id):
            raise ValueError("Missing or invalid GOOGLE_SPREADSHEET_ID")
        try:
            info = json.loads(env.get("GOOGLE_SERVICE_ACCOUNT_JSON", ""))
            if not isinstance(info, dict) or info.get("type") != "service_account" or info.get("token_uri") != _TOKEN_URI:
                raise ValueError
        except (TypeError, ValueError, RecursionError):
            raise ValueError("Missing or invalid GOOGLE_SERVICE_ACCOUNT_JSON") from None

        from google.auth.transport.requests import AuthorizedSession
        from google.auth.exceptions import GoogleAuthError
        from google.oauth2 import service_account

        try:
            credentials = service_account.Credentials.from_service_account_info(info, scopes=[_SHEETS_SCOPE])
        except (GoogleAuthError, KeyError, TypeError, ValueError):
            raise ValueError("Missing or invalid GOOGLE_SERVICE_ACCOUNT_JSON") from None
        return cls(spreadsheet_id, AuthorizedSession(credentials, max_refresh_attempts=0))

    def _request(self, operation, method, url, **kwargs):
        try:
            response = method(url, timeout=30, allow_redirects=False, **kwargs)
        except Exception:
            raise SheetsError(f"Google Sheets {operation} request failed") from None
        if response.status_code != 200:
            status = response.status_code
            suffix = f" (HTTP {status})" if type(status) is int and 100 <= status <= 599 else ""
            raise SheetsError(f"Google Sheets {operation} rejected the request{suffix}")
        return response

    def _get(self, **params):
        response = self._request("read", self._session.get, self._url, params=params)
        try:
            payload = response.json()
        except (ValueError, RecursionError):
            raise SheetsError("Google Sheets returned an invalid read response") from None
        sheets = payload.get("sheets") if isinstance(payload, dict) else None
        if not isinstance(sheets, list):
            raise SheetsError("Google Sheets read response omitted worksheet metadata")
        return sheets

    def _read_sheet(self, sheet_id, width, headers):
        sheets = self._get(
            ranges=f"'{_TITLE}'!A:{_column_letter(width)}",
            fields=_GRID_FIELDS,
        )
        if len(sheets) != 1 or not isinstance(sheets[0], dict):
            raise SheetsError("Google Sheets read did not identify ozon_raw")
        props = sheets[0].get("properties")
        if not isinstance(props, dict) or props.get("sheetId") != sheet_id or props.get("title") != _TITLE:
            raise SheetsError("Google Sheets returned an unexpected worksheet")
        return _read_grid(sheets[0], width, headers)

    def sync(self, headers, rows, *, write=False):
        """Plan or atomically apply a text-only upsert by the first managed column."""
        if type(write) is not bool:
            raise ValueError("write must be a boolean")
        if isinstance(headers, str):
            raise ValueError("Managed headers must be a sequence of column names")
        headers = tuple(headers)
        if not headers or any(not isinstance(value, str) or not value.strip() for value in headers):
            raise ValueError("Managed headers must be nonempty text")
        if len(set(headers)) != len(headers):
            raise ValueError("Managed headers must be unique")
        incoming = {}
        for row in rows:
            row = tuple(row) if not isinstance(row, str) else ()
            if len(row) != len(headers) or any(not isinstance(value, str) for value in row) or not row[0].strip():
                raise ValueError("Managed rows must contain text and a nonempty first-column key")
            if row[0] in incoming:
                raise ValueError("Incoming ozon_raw keys must be unique")
            incoming[row[0]] = row

        existing_sheet = None
        ids = set()
        for sheet in self._get(fields=_METADATA_FIELDS):
            props = sheet.get("properties") if isinstance(sheet, dict) else None
            if not isinstance(props, dict) or not isinstance(props.get("title"), str):
                raise SheetsError("Invalid Google Sheets worksheet metadata")
            sheet_id = props.get("sheetId")
            if type(sheet_id) is not int or sheet_id < 0 or sheet_id in ids:
                raise SheetsError("Invalid Google Sheets worksheet identifier")
            ids.add(sheet_id)
            if props["title"] == _TITLE:
                existing_sheet = props

        existing = {}
        header_present = False
        if existing_sheet is not None:
            grid_properties = existing_sheet.get("gridProperties")
            columns = grid_properties.get("columnCount") if isinstance(grid_properties, dict) else None
            if existing_sheet.get("sheetType", "GRID") != "GRID" or type(columns) is not int or columns < 1:
                raise SheetsError("ozon_raw must be a readable grid worksheet")
            sheet_id = existing_sheet["sheetId"]
            header_present, existing = self._read_sheet(sheet_id, min(columns, len(headers)), headers)

        new_rows = []
        changes = []
        unchanged = 0
        for key, row in incoming.items():
            previous = existing.get(key)
            if previous is None:
                new_rows.append(row)
            elif previous[1] == row:
                unchanged += 1
            else:
                changes.append((previous[0], row))
        summary = {
            "inserted": len(new_rows),
            "updated": len(changes),
            "unchanged": unchanged,
            "sheet_exists": existing_sheet is not None,
            "written": False,
        }
        if not write or not (new_rows or changes):
            return summary

        requests = []
        if existing_sheet is None:
            sheet_id = next(candidate for candidate in range(len(ids) + 1) if candidate not in ids)
            requests.append({"addSheet": {"properties": {
                "sheetId": sheet_id,
                "title": _TITLE,
                "gridProperties": {"rowCount": max(1000, len(new_rows) + 1), "columnCount": max(26, len(headers))},
            }}})
            requests.append(_update_cells(sheet_id, 0, [headers, *new_rows]))
        else:
            if columns < len(headers):
                requests.append({"appendDimension": {
                    "sheetId": sheet_id, "dimension": "COLUMNS", "length": len(headers) - columns,
                }})
            if not header_present:
                requests.append(_update_cells(sheet_id, 0, [headers]))
            for index, row in changes:
                requests.append(_update_cells(sheet_id, index, [row]))
            if new_rows:
                requests.append({"appendCells": {
                    "sheetId": sheet_id, "rows": _cell_rows(new_rows), "fields": "userEnteredValue",
                }})

        self._request("write", self._session.post, self._url + ":batchUpdate", json={"requests": requests})
        expected = {key: values for key, (_, values) in existing.items()}
        expected.update(incoming)
        verified_header, actual = self._read_sheet(sheet_id, len(headers), headers)
        if not verified_header or {key: values for key, (_, values) in actual.items()} != expected:
            raise SheetsError("Google Sheets did not verify the expected ozon_raw records")
        summary["written"] = True
        return summary
