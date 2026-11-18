"""Local Ozon archive and report preparation commands."""

import argparse
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlparse

from .archive import ArchiveError, capture, load_snapshot
from .catalog import capture_catalog
from .connections import DEFAULT_STORE, bind_store, report_target, seller_for_store, sheets_environ, store_alias
from .fx import BuyerFx, CbrRates
from .report import ReportClient, ReportSheets
from .performance import PerformanceClient, capture_performance
from .performance_report import advertising_plan, archive_normalized, load_performance
from .seller import SellerAPIError
from .sheets import SheetsError
from .sportberry_daily import address_preview, daily_totals, read_posting_report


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
    parser.add_argument("--store", type=store_alias, default=DEFAULT_STORE)
    parser.add_argument("--legacy-archive", action="store_true", help="read unscoped OZ-005 archive")
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="Read Ozon and create a local snapshot")
    fetch.add_argument("start", type=_date_arg, help="first Moscow date")
    fetch.add_argument("end", type=_date_arg, help="exclusive Moscow end date")
    commands.add_parser("catalog", help="Read and publish the complete local SKU register")
    performance = commands.add_parser("performance-fetch", help="Archive SportBerry Performance statistics")
    performance.add_argument("start", type=_date_arg)
    performance.add_argument("end", type=_date_arg, help="exclusive end, at most today in Moscow")
    performance_preview = commands.add_parser("performance-preview", help="Prepare SportBerry advertising cells")
    performance_preview.add_argument("--snapshot", required=True)
    performance_preview.add_argument("--observed-cells", required=True, type=Path)
    performance_preview.add_argument("--output", required=True, type=Path)
    inspect = commands.add_parser("inspect", help="Verify a snapshot and summarize its records")
    inspect.add_argument("snapshot")
    preview = commands.add_parser("preview", help="Read existing report cells and prepare proposals")
    preview.add_argument("request", type=Path)
    preview.add_argument("--snapshot")
    preview.add_argument("--observed-cells", type=Path, help="bounded read exported by the agent")
    preview.add_argument("--output", type=Path)
    daily = commands.add_parser("sportberry-daily", help="Calculate a read-only SportBerry daily preview")
    daily.add_argument("--snapshot", required=True)
    daily.add_argument("--fbo", type=Path, required=True)
    daily.add_argument("--fbs", type=Path, required=True)
    daily.add_argument("--observed-cells", type=Path, required=True)
    daily.add_argument("--ozon-rub-evidence", type=Path)
    daily.add_argument("--fx-offline", action="store_true", help="Use only cached CBR daily responses")
    apply = commands.add_parser("apply", help="Apply only explicitly approved proposals")
    apply.add_argument("preview", type=Path)
    apply.add_argument("--snapshot", required=True)
    apply.add_argument("--approval", required=True, type=Path)
    return parser


def _run(args):
    if args.command == "performance-preview":
        if args.store != "sportberry" or args.legacy_archive or not re.fullmatch("[0-9a-f]{32}", args.snapshot):
            raise ValueError("Select a scoped SportBerry Performance snapshot")
        folder = args.data_dir / "stores" / "sportberry" / "performance" / args.snapshot
        result = load_performance(folder)
        normalized_digest = archive_normalized(result, args.data_dir)
        observation = _read_object(args.observed_cells)
        summary, changes = advertising_plan(result, observation)
        with args.output.open("x", encoding="utf-8") as file:
            json.dump({**result, "cells": summary, "changes": changes}, file, default=_json_decimal,
                      ensure_ascii=False, indent=2, allow_nan=False)
        return {
            "days": len(result["days"]), "records": len(result["records"]),
            "planned_cells": len(changes), "normalized_sha256": normalized_digest,
        }
    if args.command == "performance-fetch":
        if args.store != "sportberry" or args.legacy_archive:
            raise ValueError("Performance statistics are scoped to SportBerry")
        manifest = capture_performance(
            PerformanceClient.from_env(), args.start, args.end, args.data_dir, include_controls=True,
        )
        return {
            "snapshot_id": manifest["snapshot_id"], "campaign_count": len(manifest["campaigns"]),
            "campaign_types": sorted({item.get("advObjectType", "UNKNOWN") for item in manifest["campaigns"].values()}),
            "coverage_status": manifest["coverage_status"],
        }
    if args.legacy_archive and (args.store != DEFAULT_STORE or args.command not in ("inspect", "preview")):
        raise ValueError("Legacy archives are read-only and cannot be used for other stores")
    if args.command in ("fetch", "catalog"):
        client = seller_for_store(args.store)
        bind_store(args.data_dir, args.store, client)
        if args.command == "catalog":
            return capture_catalog(client, args.store, args.data_dir)
        return capture(client, args.start, args.end, args.data_dir, store_id=args.store)
    namespace = None if args.legacy_archive else args.store
    snapshot = load_snapshot(args.data_dir, args.snapshot, store_id=namespace) if args.snapshot else None
    if args.command == "inspect":
        manifest, records = snapshot
        return {
            "snapshot_id": manifest["snapshot_id"], "window": manifest["window"],
            "complete": manifest["complete"], "records": len(records),
            "store_id": manifest.get("store_id"),
        }
    if args.command == "sportberry-daily":
        if args.store != "sportberry":
            raise ValueError("Select --store sportberry")
        observed = _read_object(args.observed_cells)
        request = {**observed, "spreadsheet_id": _spreadsheet_id(observed.get("spreadsheet_id"))}
        report_target(request, args.store)
        sheet, worksheet_range = observed.get("sheet"), observed.get("range")
        if sheet != "по дням Ozon" or not isinstance(worksheet_range, str):
            raise ValueError("Select a bounded range of the SportBerry block")
        observation = _ReadOnlyObservation(observed, request)
        _, existing = observation.read_cells(sheet, worksheet_range.upper())
        evidence = _read_object(args.ozon_rub_evidence) if args.ozon_rub_evidence else None
        rates = CbrRates(args.data_dir / "fx" / "cbr", offline=args.fx_offline)
        result = daily_totals(snapshot, {
            "FBO": read_posting_report(args.fbo), "FBS": read_posting_report(args.fbs),
        }, BuyerFx(rates, evidence))
        return {
            **result, "sheet": sheet, "range": worksheet_range.upper(),
            "cells": address_preview(result, worksheet_range, existing),
        }
    if args.command == "preview":
        request = _read_object(args.request)
        report_target(request, args.store)
        if namespace is not None:
            request["store_id"] = args.store
        request["spreadsheet_id"] = _spreadsheet_id(request.get("spreadsheet_id"))
        if args.observed_cells:
            client = ReportClient(_ReadOnlyObservation(_read_object(args.observed_cells), request))
        else:
            client = ReportClient(ReportSheets.from_env(request["spreadsheet_id"], sheets_environ(args.store)))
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
    report_target(preview, args.store)
    approval = _read_object(args.approval)
    client = ReportClient(ReportSheets.from_env(
        _spreadsheet_id(preview.get("spreadsheet_id")), sheets_environ(args.store),
    ))
    return client.apply(preview, approval, snapshot)


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        result = _run(args)
        print(json.dumps(result, ensure_ascii=True, allow_nan=False, default=_json_decimal))
    except (ArchiveError, SellerAPIError, SheetsError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    except Exception:
        print("Local tool failed; no raw response or credentials logged", file=sys.stderr)
        return 1
    return 0


def _json_decimal(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError("Unsupported JSON value")


if __name__ == "__main__":
    raise SystemExit(main())
