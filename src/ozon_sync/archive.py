"""Store complete Ozon source snapshots and traceable observations locally."""

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import uuid4

from .seller import _PATHS, _invalid_json_constant, _moscow_midnight
from .connections import store_alias


_SCHEMES = ("FBO", "FBS")
_VERSION = 1
_CURRENCY = re.compile(r"[A-Z]{3}")
_SNAPSHOT_ID = re.compile(r"[0-9a-f]{32}")
_MONEY_FIELDS = ("amount", "value", "currency", "currency_code", "units", "nanos")
_FINANCIAL_FIELDS = ("price", "old_price", "total_discount_value", "total_discount_percent")


class ArchiveError(RuntimeError):
    """A local snapshot is missing, invalid, or could not be committed."""


def _utc_iso(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _window(start, end):
    if type(start) is not date or type(end) is not date or not 1 <= (end - start).days <= 365:
        raise ValueError("Select a positive window of at most 365 Moscow days")
    since, to = _moscow_midnight(start), _moscow_midnight(end)
    return since, to, {
        "moscow_start": start.isoformat(),
        "moscow_end_exclusive": end.isoformat(),
        "since_utc": _utc_iso(since),
        "to_utc": _utc_iso(to),
        "timezone": "Europe/Moscow",
    }


def _json_bytes(value):
    return json.dumps(
        value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _decode(raw):
    return json.loads(raw, parse_float=Decimal, parse_constant=_invalid_json_constant)


def _write_file(path, body):
    with path.open("xb") as stream:
        stream.write(body)
        stream.flush()
        os.fsync(stream.fileno())


def _checksum(body):
    return sha256(body).hexdigest()


def _observed(value):
    if type(value) in (str, int) or isinstance(value, Decimal) and value.is_finite():
        return str(value)
    return None


def _money(value):
    if not isinstance(value, dict):
        return _observed(value)
    parts = {name: _observed(value[name]) for name in _MONEY_FIELDS if name in value}
    return {name: observed for name, observed in parts.items() if observed is not None} or None


def _currency(product):
    price = product.get("price")
    fields = [product.get("currency_code"), product.get("currency")]
    if isinstance(price, dict):
        fields.extend((price.get("currency_code"), price.get("currency")))
    codes = {_observed(value) for value in fields if value is not None and value != ""}
    if len(codes) == 1:
        code = next(iter(codes))
        if code is not None and _CURRENCY.fullmatch(code):
            return code
    return "unknown"


def _records(postings, scheme, page, relative_path, store_id=None):
    for posting_index, posting in postings:
        products = posting["products"]
        skus = [_observed(product.get("sku")) for product in products]
        sku_counts = Counter(skus)
        financial = posting.get("financial_data")
        financial_products = financial.get("products") if isinstance(financial, dict) else None
        financial_by_sku = {}
        if isinstance(financial_products, list):
            for index, item in enumerate(financial_products):
                sku = _observed(item.get("sku")) if isinstance(item, dict) else None
                if sku:
                    financial_by_sku.setdefault(sku, []).append((index, item))

        number = posting["posting_number"]
        for product_index, (sku, product) in enumerate(zip(skus, products)):
            identifiable = bool(sku and sku.strip() and sku_counts[sku] == 1)
            identity = ("sku", sku) if identifiable else ("source_index", product_index)
            price = _money(product.get("price"))
            currency = _currency(product)
            quantity = product.get("quantity")
            source_ref = {
                "path": relative_path,
                "page": page,
                "posting_index": posting_index,
                "product_index": product_index,
            }
            observed_financial = None
            candidates = financial_by_sku.get(sku, [])
            if identifiable and len(candidates) == 1:
                financial_index, item = candidates[0]
                observed_financial = {field: _money(item.get(field)) for field in _FINANCIAL_FIELDS}
                source_ref["financial_product_index"] = financial_index
            yield {
                **({"store_id": store_id} if store_id is not None else {}),
                "record_key": _json_bytes(
                    (store_id, scheme, number, *identity) if store_id is not None else (scheme, number, *identity)
                ).decode("ascii"),
                "identity_status": "unique_sku" if identifiable else "unconfirmed",
                "scheme": scheme,
                "posting_number": number,
                "order_number": _observed(posting.get("order_number")),
                "order_id": _observed(posting.get("order_id")),
                "parent_posting_number": _observed(posting.get("parent_posting_number")),
                "source_line_id": _observed(product.get("line_id")),
                "sku": sku,
                "offer_id": _observed(product.get("offer_id")),
                **{
                    f"source_{field}": _observed(posting.get(field))
                    for field in ("created_at", "in_process_at", "shipment_date", "delivering_date")
                },
                "status": _observed(posting.get("status")),
                "substatus": _observed(posting.get("substatus")),
                "quantity": quantity if type(quantity) is int and quantity >= 0 else None,
                "observed_price": price,
                "observed_financial": observed_financial,
                "currency": currency,
                "units": {"quantity": "items", "observed_price": currency},
                "confirmation": {"order_placed_at": "unconfirmed", "amount_at_placement": "unconfirmed"},
                "source_ref": source_ref,
            }


def _read_checked(path, checksum):
    if path.is_symlink():
        raise ArchiveError("Snapshot files must be regular local files")
    body = path.read_bytes()
    if _checksum(body) != checksum:
        raise ArchiveError("Snapshot checksum verification failed")
    return body


def _from_pages(raw_dir, snapshot_id, entries, store_id=None):
    """Check the transcript and derive all normalized observations in page order."""
    if not isinstance(entries, list):
        raise ArchiveError("Snapshot has invalid raw page metadata")
    records = []
    entry_index = 0
    expected_files = {"manifest.json"}
    for scheme in _SCHEMES:
        page_number = 0
        seen_cursors = set()
        seen_postings = {}
        while entry_index < len(entries):
            entry = entries[entry_index]
            page_number += 1
            filename = f"{scheme.lower()}-{page_number:04}.json"
            relative_path = f"raw/{snapshot_id}/{filename}"
            if (
                not isinstance(entry, dict) or entry.get("scheme") != scheme
                or entry.get("page") != page_number or entry.get("path") != relative_path
            ):
                raise ArchiveError("Snapshot page sequence is incomplete or invalid")
            expected_files.add(filename)
            raw = _read_checked(raw_dir / filename, entry.get("sha256"))
            page = _decode(raw)
            if not isinstance(page, dict) or type(page.get("has_next")) is not bool:
                raise ArchiveError("Snapshot page has no pagination marker")
            postings = page.get("postings")
            cursor = page.get("cursor", "")
            if not isinstance(postings, list) or not isinstance(cursor, str):
                raise ArchiveError("Snapshot page has invalid posting or cursor data")
            new_postings = []
            for posting_index, posting in enumerate(postings):
                number = posting.get("posting_number") if isinstance(posting, dict) else None
                products = posting.get("products") if isinstance(posting, dict) else None
                if (
                    not isinstance(number, str) or not number.strip()
                    or not isinstance(products, list) or any(not isinstance(item, dict) for item in products)
                ):
                    raise ArchiveError("Snapshot page has an invalid posting")
                if number not in seen_postings:
                    seen_postings[number] = posting
                    new_postings.append((posting_index, posting))
                elif seen_postings[number] != posting:
                    raise ArchiveError("Snapshot contains conflicting copies of a posting")
            records.extend(_records(new_postings, scheme, page_number, relative_path, store_id))
            entry_index += 1
            if not page["has_next"]:
                break
            if not postings or not cursor.strip() or cursor in seen_cursors:
                raise ArchiveError("Snapshot has an incomplete cursor sequence")
            seen_cursors.add(cursor)
        else:
            raise ArchiveError("Snapshot is missing a terminal page")
    if entry_index != len(entries):
        raise ArchiveError("Snapshot has unexpected pages after its terminal page")
    return records, expected_files


def _normalized_bytes(records):
    return b"".join(_json_bytes(record) + b"\n" for record in records)


def _store_root(data_dir, store_id):
    root = Path(data_dir)
    if store_id is None:
        return root
    namespace = root / "stores" / store_alias(store_id)
    if any(path.is_symlink() for path in (root, namespace.parent, namespace)):
        raise ArchiveError("Store archive paths must be local directories")
    return namespace


def capture(client, start: date, end: date, data_dir: Path, *, store_id=None) -> dict:
    """Fetch both complete schemes and publish an immutable local snapshot."""
    since, to, window = _window(start, end)
    snapshot_id = uuid4().hex
    data_dir = _store_root(data_dir, store_id)
    raw_root, normalized_root = data_dir / "raw", data_dir / "normalized"
    raw_final, normalized_final = raw_root / snapshot_id, normalized_root / snapshot_id
    entries = []
    try:
        for folder in (data_dir, raw_root, normalized_root):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            if folder.is_symlink():
                raise ArchiveError("Snapshot directories must be local directories")
        with (
            TemporaryDirectory(dir=raw_root, prefix=".pending-") as raw_tmp,
            TemporaryDirectory(dir=normalized_root, prefix=".pending-") as normalized_tmp,
        ):
            raw_dir, normalized_dir = Path(raw_tmp), Path(normalized_tmp)

            def save_page(scheme, page, body):
                filename = f"{scheme.lower()}-{page:04}.json"
                _write_file(raw_dir / filename, body)
                entries.append({
                    "scheme": scheme,
                    "page": page,
                    "path": f"raw/{snapshot_id}/{filename}",
                    "sha256": _checksum(body),
                })

            for scheme in _SCHEMES:
                client.list_postings(
                    scheme, since, to,
                    page_observer=lambda page, body, _parsed, scheme=scheme: save_page(scheme, page, body),
                )
            records, _ = _from_pages(raw_dir, snapshot_id, entries, store_id)
            body = _normalized_bytes(records)
            _write_file(normalized_dir / "records.jsonl", body)
            manifest = {
                "snapshot_id": snapshot_id,
                "schema_version": _VERSION if store_id is None else 2,
                **({"store_id": store_id} if store_id is not None else {}),
                "source": "Ozon Seller API",
                "source_methods": {scheme: f"POST {_PATHS[scheme]}" for scheme in _SCHEMES},
                "window": window,
                "captured_at_utc": _utc_iso(datetime.now(timezone.utc)),
                "complete": True,
                "raw_pages": entries,
                "normalized": {
                    "path": f"normalized/{snapshot_id}/records.jsonl",
                    "sha256": _checksum(body),
                    "record_count": len(records),
                },
            }
            _write_file(raw_dir / "manifest.json", _json_bytes(manifest) + b"\n")
            if raw_final.exists() or normalized_final.exists():
                raise ArchiveError("Snapshot identifier is already in use")
            os.rename(normalized_dir, normalized_final)
            try:
                # Publish the raw directory and its manifest only once both parts are ready.
                os.rename(raw_dir, raw_final)
            except OSError:
                (normalized_final / "records.jsonl").unlink()
                normalized_final.rmdir()
                raise
    except (OSError, ValueError, RecursionError):
        raise ArchiveError("Local snapshot files could not be committed") from None
    return {
        **({"store_id": store_id} if store_id is not None else {}),
        "snapshot_id": snapshot_id,
        "status": "complete",
        "complete": True,
        "window": window,
        "raw_pages": len(entries),
        "normalized_records": len(records),
    }


def load_snapshot(data_dir: Path, snapshot_id: str, *, store_id=None) -> tuple[dict, list[dict]]:
    """Load a committed snapshot after checking both parts and their provenance."""
    if not isinstance(snapshot_id, str) or not _SNAPSHOT_ID.fullmatch(snapshot_id):
        raise ArchiveError("Invalid snapshot identifier")
    data_dir = _store_root(data_dir, store_id)
    raw_dir = data_dir / "raw" / snapshot_id
    normalized_dir = data_dir / "normalized" / snapshot_id
    manifest_path = raw_dir / "manifest.json"
    try:
        if any(path.is_symlink() for path in (
            data_dir, raw_dir.parent, normalized_dir.parent, raw_dir, normalized_dir, manifest_path,
        )):
            raise ArchiveError("Snapshot paths must be local files or directories")
        manifest = _decode(manifest_path.read_bytes())
        if (
            not isinstance(manifest, dict) or manifest.get("snapshot_id") != snapshot_id
            or manifest.get("complete") is not True or type(manifest.get("schema_version")) is not int
            or manifest["schema_version"] != (_VERSION if store_id is None else 2)
            or manifest.get("store_id") != store_id or manifest.get("source") != "Ozon Seller API"
            or manifest.get("source_methods") != {scheme: f"POST {_PATHS[scheme]}" for scheme in _SCHEMES}
        ):
            raise ArchiveError("Snapshot manifest is incomplete or uses an unsupported schema")
        window = manifest.get("window")
        if not isinstance(window, dict) or not all(
            isinstance(window.get(field), str) for field in ("moscow_start", "moscow_end_exclusive")
        ):
            raise ArchiveError("Snapshot manifest has no valid Moscow window")
        start = date.fromisoformat(window["moscow_start"])
        end = date.fromisoformat(window["moscow_end_exclusive"])
        if _window(start, end)[2] != window:
            raise ArchiveError("Snapshot manifest has an inconsistent Moscow window")
        captured = manifest.get("captured_at_utc")
        if (
            not isinstance(captured, str) or not captured.endswith("Z")
            or datetime.fromisoformat(captured).utcoffset() != timedelta(0)
        ):
            raise ArchiveError("Snapshot manifest has no valid capture timestamp")

        normalized = manifest.get("normalized")
        if not isinstance(normalized, dict) or normalized.get("path") != f"normalized/{snapshot_id}/records.jsonl":
            raise ArchiveError("Snapshot manifest has no normalized records metadata")
        records, expected_raw_files = _from_pages(raw_dir, snapshot_id, manifest.get("raw_pages"), store_id)
        if (
            {path.name for path in raw_dir.iterdir()} != expected_raw_files
            or {path.name for path in normalized_dir.iterdir()} != {"records.jsonl"}
        ):
            raise ArchiveError("Snapshot is missing expected files or contains undeclared files")
        body = _read_checked(normalized_dir / "records.jsonl", normalized.get("sha256"))
        if normalized.get("record_count") != len(records) or _normalized_bytes(records) != body:
            raise ArchiveError("Normalized snapshot records do not match the declared source pages")
    except (OSError, ValueError, OverflowError, RecursionError):
        raise ArchiveError("Snapshot is missing, incomplete, or unreadable") from None
    return manifest, records
