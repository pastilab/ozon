"""Import observed Ozon posting items into the managed raw tab."""

import argparse
from collections import Counter
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
import os
import re
import sys

from .seller import SellerAPIError, SellerClient, _moscow_midnight
from .sheets import SheetsError, SheetsWriter


HEADERS = (
    "key", "account", "scheme", "posting_number", "order_id", "order_number",
    "parent_posting_number", "sku", "offer_id", "created_at", "in_process_at",
    "status", "substatus", "price", "quantity", "currency_code",
    "financial_price", "financial_old_price", "financial_discount_value",
    "financial_discount_percent", "posting_unmatched_financial",
)
_MONEY_FIELDS = ("price", "old_price", "total_discount_value", "total_discount_percent")
_MONEY_OBJECT_FIELDS = ("amount", "value", "currency", "currency_code", "units", "nanos")
_CURRENCY_INDEX = HEADERS.index("currency_code")
_MONEY_START = HEADERS.index("financial_price")


def _text(value):
    if value is None:
        return ""
    if type(value) in (str, int) or isinstance(value, Decimal) and value.is_finite():
        return str(value)
    raise ValueError("Unexpected type in an Ozon source field")


def _money(value):
    if not isinstance(value, dict):
        return _text(value)
    parts = {field: _text(value[field]) for field in _MONEY_OBJECT_FIELDS if field in value}
    if not parts:
        raise ValueError("Unrecognized Ozon monetary object")
    return json.dumps(parts, separators=(",", ":"))


def _currency(product):
    price = product.get("price")
    fields = [product.get("currency_code"), product.get("currency")]
    if isinstance(price, dict):
        fields.extend((price.get("currency_code"), price.get("currency")))
    codes = {_text(value) for value in fields if value is not None and value != ""}
    if len(codes) == 1:
        code = next(iter(codes))
        if re.fullmatch(r"[A-Z]{3}", code):
            return code
    return "unknown"


def normalize_postings(account_id, scheme, postings):
    account = sha256(account_id.encode("utf-8")).hexdigest()
    rows = {}
    excluded = Counter()
    for posting in postings:
        try:
            posting_number = _text(posting.get("posting_number"))
            products = posting["products"]
            skus = [_text(product.get("sku")) for product in products]
            if not posting_number.strip() or not skus or any(not sku.strip() for sku in skus):
                raise ValueError("missing identity")
            if len(skus) != len(set(skus)):
                raise ValueError("duplicate SKU")
            financial = posting.get("financial_data")
            candidates = financial.get("products") if isinstance(financial, dict) else None
            by_sku = {}
            ambiguous = set()
            financial_items = (
                [item for item in candidates if isinstance(item, dict)]
                if isinstance(candidates, list) else []
            )
            for item in financial_items:
                sku = _text(item.get("sku"))
                if not sku:
                    continue
                if sku in by_sku:
                    ambiguous.add(sku)
                by_sku[sku] = item
            unmatched = [
                {
                    **{field: _text(item.get(field)) for field in ("sku", "product_id")},
                    **{field: _money(item.get(field)) for field in _MONEY_FIELDS},
                }
                for item in financial_items
                if _text(item.get("sku")) not in skus or _text(item.get("sku")) in ambiguous
            ]
            unmatched_json = json.dumps(sorted(unmatched, key=lambda item: tuple(item.values()))) if unmatched else ""
            anchor_sku = min(skus)
            posting_rows = {}
            for sku, product in zip(skus, products):
                key = json.dumps((account, scheme, posting_number, sku), separators=(",", ":"))
                money = by_sku.get(sku, {}) if sku not in ambiguous else {}
                row = (
                    key, account, scheme, posting_number,
                    *(_text(posting.get(field)) for field in (
                        "order_id", "order_number", "parent_posting_number",
                    )),
                    sku, _text(product.get("offer_id")),
                    *(_text(posting.get(field)) for field in (
                        "created_at", "in_process_at", "status", "substatus",
                    )),
                    _money(product.get("price")), _text(product.get("quantity")),
                    _currency(product),
                    *(_money(money.get(field)) for field in _MONEY_FIELDS),
                    unmatched_json if sku == anchor_sku else "",
                )
                if key in rows and rows[key] != row:
                    raise ValueError("conflicting row")
                posting_rows[key] = row
            rows.update(posting_rows)
        except (ValueError, KeyError, AttributeError, TypeError) as error:
            known_reasons = (
                "missing identity", "duplicate SKU", "conflicting row",
                "Unexpected type in an Ozon source field", "Unrecognized Ozon monetary object",
            )
            reason = str(error)
            excluded[reason if reason in known_reasons else "invalid structure"] += 1
    if excluded:
        counts = ", ".join(f"{reason}: {count}" for reason, count in sorted(excluded.items()))
        raise ValueError(
            f"Unverified Ozon item identity or fields; excluded postings: {sum(excluded.values())} ({counts})"
        )
    return list(rows.values())


def run_import(start, end, *, write=False, environ=None):
    env = os.environ if environ is None else environ
    if not 1 <= (end - start).days <= 7:
        raise ValueError("Select a window of 1 to 7 Moscow days")
    has_target = bool(env.get("GOOGLE_SPREADSHEET_ID") and env.get("GOOGLE_SERVICE_ACCOUNT_JSON"))
    if write and not has_target:
        raise ValueError("Write requires the configured and approved Google Sheets target")
    client = SellerClient.from_env(env)
    since, to = _moscow_midnight(start), _moscow_midnight(end)
    totals = {}
    rows = []
    for scheme in ("FBO", "FBS"):
        try:
            postings = client.list_postings(scheme, since, to, max_pages=100)
            normalized = normalize_postings(env["OZON_CLIENT_ID"], scheme, postings)
        except (SellerAPIError, ValueError) as error:
            raise ValueError(f"{scheme}: {error}") from None
        rows.extend(normalized)
        totals[scheme] = {
            "postings": len(postings),
            "rows": len(normalized),
            "excluded_postings": 0,
            "currency_unknown": sum(row[_CURRENCY_INDEX] == "unknown" for row in normalized),
            "financial_rows_matched_by_sku": sum(any(row[_MONEY_START:-1]) for row in normalized),
            "postings_with_unmatched_financial": sum(bool(row[-1]) for row in normalized),
        }
    result = {
        "mode": "write" if write else "dry-run",
        "moscow_start": start.isoformat(),
        "moscow_end_exclusive": end.isoformat(),
        "schemes": totals,
        "target": "ozon_raw",
        "sheets": "not checked: missing Google Sheets configuration",
    }
    if has_target:
        result["sheets"] = SheetsWriter.from_env(env).sync(HEADERS, rows, write=write)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("start", help="first Moscow date (YYYY-MM-DD)")
    parser.add_argument("end", help="exclusive Moscow end date (YYYY-MM-DD)")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    try:
        start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
        if start.isoformat() != args.start or end.isoformat() != args.end:
            raise ValueError
    except ValueError:
        print("Use dates in YYYY-MM-DD format", file=sys.stderr)
        return 1
    try:
        result = run_import(start, end, write=args.write)
    except (ValueError, SellerAPIError, SheetsError) as error:
        print(error, file=sys.stderr)
        return 1
    except Exception:
        print("Unexpected import error; check the target before retrying a write", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
