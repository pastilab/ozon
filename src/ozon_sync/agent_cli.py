"""Local Ozon archive and report preparation commands."""

import argparse
from datetime import date
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlparse

from .archive import ArchiveError, capture, load_snapshot
from .report import ReportClient, ReportSheets
from .seller import SellerAPIError, SellerClient
from .sheets import SheetsError


def _read_object(path):
    try:
        with path.open(encoding="utf-8-sig") as file:
            value = json.load(file)
    except (OSError, ValueError, RecursionError):
        raise ValueError("Cannot read the local JSON input") from None
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def _spreadsheet_id(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value):
        return value
    parsed = urlparse(value) if isinstance(value, str) else None
    if parsed and parsed.scheme == "https" and parsed.netloc == "docs.google.com":
        match = re.fullmatch(r"/spreadsheets/d/([A-Za-z0-9_-]+)(?:/edit)?/?", parsed.path)
        if match:
            return match[1]
    raise ValueError("Use a Google Sheets ID or a docs.google.com spreadsheet URL")


class _ReadOnlyObservation:
    """Bridge a bounded read made by the agent with its connected Sheets account."""

    def __init__(self, observation, request):
        self.spreadsheet_id = _spreadsheet_id(observation.get("spreadsheet_id"))
        observed_range = observation.get("range")
        requested_range = request.get("range")
        if (
            observation.get("sheet") != request.get("sheet")
            or not isinstance(observed_range, str) or not isinstance(requested_range, str)
            or observed_range.upper() != requested_range.upper()
        ):
            raise ValueError("Observation does not match the requested sheet and range")
        if self.spreadsheet_id != request["spreadsheet_id"]:
            raise ValueError("Observation does not match the requested spreadsheet")
        self._data = observation

    def read_cells(self, sheet, a1_range):
        if sheet != self._data["sheet"] or a1_range != self._data["range"].upper():
            raise ValueError("Observation does not contain the requested range")
        sheet_id, cells = self._data.get("sheet_id"), self._data.get("cells")
        if type(sheet_id) is not int or sheet_id < 0 or not isinstance(cells, dict):
            raise ValueError("Observation has invalid sheet ID or cells")
        return sheet_id, cells


def _date_arg(value):
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Use YYYY-MM-DD") from None
    if day.isoformat() != value:
        raise argparse.ArgumentTypeError("Use YYYY-MM-DD")
    return day


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="Read Ozon and create a local snapshot")
    fetch.add_argument("start", type=_date_arg, help="first Moscow date")
    fetch.add_argument("end", type=_date_arg, help="exclusive Moscow end date")
    inspect = commands.add_parser("inspect", help="Verify a snapshot and summarize its records")
    inspect.add_argument("snapshot")
    preview = commands.add_parser("preview", help="Read existing report cells and prepare proposals")
    preview.add_argument("request", type=Path)
    preview.add_argument("--snapshot")
    preview.add_argument("--observed-cells", type=Path, help="bounded read exported by the agent")
    preview.add_argument("--output", type=Path)
    apply = commands.add_parser("apply", help="Apply only explicitly approved proposals")
    apply.add_argument("preview", type=Path)
    apply.add_argument("--snapshot", required=True)
    apply.add_argument("--approval", required=True, type=Path)
    return parser


def _run(args):
    if args.command == "fetch":
        return capture(SellerClient.from_env(), args.start, args.end, args.data_dir)
    snapshot = load_snapshot(args.data_dir, args.snapshot) if args.snapshot else None
    if args.command == "inspect":
        manifest, records = snapshot
        return {
            "snapshot_id": manifest["snapshot_id"], "window": manifest["window"],
            "complete": manifest["complete"], "records": len(records),
        }
    if args.command == "preview":
        request = _read_object(args.request)
        request["spreadsheet_id"] = _spreadsheet_id(request.get("spreadsheet_id"))
        if args.observed_cells:
            client = ReportClient(_ReadOnlyObservation(_read_object(args.observed_cells), request))
        else:
            client = ReportClient(ReportSheets.from_env(request["spreadsheet_id"]))
        result = client.preview(request, snapshot)
        if args.output:
            try:
                with args.output.open("x", encoding="utf-8") as file:
                    json.dump(result, file, ensure_ascii=False, indent=2, allow_nan=False)
                    file.write("\n")
            except OSError:
                raise ValueError("Cannot create the local preview output") from None
            counts = {}
            for cell in result["cells"]:
                status = cell["status"]
                counts[status] = counts.get(status, 0) + 1
            return {"preview_digest": result["digest"], "cells_by_status": counts}
        return result
    preview = _read_object(args.preview)
    approval = _read_object(args.approval)
    client = ReportClient(ReportSheets.from_env(_spreadsheet_id(preview.get("spreadsheet_id"))))
    return client.apply(preview, approval, snapshot)


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        result = _run(args)
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
    except (ArchiveError, SellerAPIError, SheetsError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    except Exception:
        print("Local tool failed; no raw response or credentials logged", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
