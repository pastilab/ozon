"""Read-only diagnostics for the Ozon Seller API posting lists."""

import argparse
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import json
import math
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_HOST = "https://api-seller.ozon.ru"
_PATHS = {"FBO": "/v3/posting/fbo/list", "FBS": "/v4/posting/fbs/list"}
_MAX_RETRY_DELAY = 30


class SellerAPIError(RuntimeError):
    """A request or response failed. The message contains no response data."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _retry_delay(header, attempt):
    fallback = min(2**attempt, _MAX_RETRY_DELAY)
    if not header:
        return fallback
    try:
        delay = int(header)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(header)
            if retry_at.tzinfo is None:
                return fallback
            delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, OverflowError, TypeError):
            return fallback
    return max(0, delay)


def _invalid_json_constant(_value):
    raise ValueError("Non-finite JSON number")


def _utc_argument(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Use timezone-aware datetimes for the request window")
    return value.astimezone(timezone.utc)


class SellerClient:
    """Read posting lists using a single account and a bounded cursor walk."""

    def __init__(self, client_id, api_key, *, timeout=10, attempts=3, opener=None, sleep=time.sleep):
        credentials = {"OZON_CLIENT_ID": client_id, "OZON_API_KEY": api_key}
        for name, value in credentials.items():
            if not isinstance(value, str) or not value or any(not 33 <= ord(c) <= 126 for c in value):
                raise ValueError(f"Missing or invalid configuration: {name}")
        if type(attempts) is not int or not 1 <= attempts <= 5:
            raise ValueError("attempts must be between 1 and 5")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        self._headers = {"Client-Id": client_id, "Api-Key": api_key}
        self._timeout = timeout
        self._attempts = attempts
        self._open = opener if opener is not None else build_opener(ProxyHandler({}), _NoRedirect()).open
        self._sleep = sleep

    @classmethod
    def from_env(cls, environ=None, **kwargs):
        env = os.environ if environ is None else environ
        return cls(env.get("OZON_CLIENT_ID"), env.get("OZON_API_KEY"), **kwargs)

    def _request_page(self, path, payload):
        request = Request(
            _HOST + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={**self._headers, "Content-Type": "application/json"},
            method="POST",
        )
        for attempt in range(self._attempts):
            try:
                with self._open(request, timeout=self._timeout) as response:
                    if getattr(response, "status", 200) != 200:
                        raise SellerAPIError("Ozon returned an unexpected success status")
                    body = response.read()
                    parsed = json.loads(body, parse_float=Decimal, parse_constant=_invalid_json_constant)
                    return parsed, body
            except HTTPError as error:
                status = error.code
                header = error.headers.get("Retry-After") if error.headers else None
                error.close()
                message = f"Ozon returned HTTP {status}"
                if status != 429 and not 500 <= status < 600:
                    break
                delay = _retry_delay(header, attempt)
                if delay > _MAX_RETRY_DELAY:
                    message += " with a retry delay exceeding the diagnostic limit"
                    break
            except (URLError, HTTPException, OSError):
                message = "Ozon request failed or timed out"
                delay = _retry_delay(None, attempt)
            except (ValueError, RecursionError):
                message = "Ozon returned invalid JSON"
                break
            if attempt + 1 < self._attempts:
                self._sleep(delay)
        raise SellerAPIError(message)

    def list_postings(self, scheme, since, to, *, limit=100, max_pages=1000, page_observer=None):
        """Return a complete cursor walk, with raw data for private reconciliation.

        Window, page size, and page count bounds are local diagnostic limits.
        The optional observer receives (page number, exact response bytes, parsed page).
        It must treat the parsed page as read-only.
        """
        path = _PATHS.get(scheme.upper()) if isinstance(scheme, str) else None
        if path is None:
            raise ValueError("scheme must be FBO or FBS")
        since, to = _utc_argument(since), _utc_argument(to)
        if not timedelta(0) < to - since <= timedelta(days=365):
            raise ValueError("Request window must be positive and at most 365 days")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if type(max_pages) is not int or not 1 <= max_pages <= 1000:
            raise ValueError("max_pages must be between 1 and 1000")
        payload = {
            "filter": {
                "since": since.isoformat().replace("+00:00", "Z"),
                "to": to.isoformat().replace("+00:00", "Z"),
            },
            "sort_dir": "asc",
            "limit": limit,
            "cursor": "",
            "with": {"financial_data": True},
        }
        postings_by_number = {}
        seen_cursors = set()
        for page_number in range(1, max_pages + 1):
            result, body = self._request_page(path, payload)
            if not isinstance(result, dict) or type(result.get("has_next")) is not bool:
                raise SellerAPIError("Invalid Ozon page or missing pagination marker")
            postings = result.get("postings")
            if not isinstance(postings, list):
                raise SellerAPIError("Invalid or missing Ozon postings")
            for posting in postings:
                if not isinstance(posting, dict):
                    raise SellerAPIError("Invalid Ozon posting")
                number = posting.get("posting_number")
                products = posting.get("products")
                if not isinstance(number, str) or not number.strip():
                    raise SellerAPIError("Invalid or missing Ozon posting number")
                if not isinstance(products, list) or any(not isinstance(product, dict) for product in products):
                    raise SellerAPIError("Invalid or missing Ozon posting products")
                previous = postings_by_number.setdefault(number, posting)
                if previous != posting:
                    raise SellerAPIError("Conflicting versions of a posting in the Ozon listing")
            cursor = result.get("cursor", "")
            if not isinstance(cursor, str):
                raise SellerAPIError("Invalid Ozon pagination cursor")
            if result["has_next"] and (not postings or not cursor.strip() or cursor in seen_cursors):
                raise SellerAPIError("Incomplete Ozon pagination")
            if page_observer is not None:
                page_observer(page_number, body, result)
            if not result["has_next"]:
                return tuple(postings_by_number.values())
            seen_cursors.add(cursor)
            payload["cursor"] = cursor
        raise SellerAPIError("Ozon page limit reached before listing was complete")


def _moscow_midnight(day):
    try:
        zone = ZoneInfo("Europe/Moscow")
    except ZoneInfoNotFoundError:
        # Some Python installations lack the IANA database. Moscow has
        # observed UTC+03:00 without seasonal changes since October 2014.
        if day < date(2014, 10, 27):
            raise ValueError("Historical Moscow dates require the IANA time-zone database") from None
        zone = timezone(timedelta(hours=3))
    return datetime.combine(day, datetime_time.min, zone)


def _presence_summary(postings):
    products = [product for posting in postings for product in posting["products"]]
    financial_products = []
    for posting in postings:
        financial = posting.get("financial_data")
        if isinstance(financial, dict) and isinstance(financial.get("products"), list):
            financial_products.extend(
                item for item in financial["products"] if isinstance(item, dict)
            )
    return {
        "postings": len(postings),
        "product_rows": len(products),
        "financial_product_rows": len(financial_products),
        "postings_with_field": {
            field: sum(posting.get(field) is not None for posting in postings)
            for field in (
                "order_id", "order_number", "created_at", "in_process_at",
                "parent_posting_number", "financial_data",
            )
        },
        "product_rows_with_field": {
            field: sum(product.get(field) is not None for product in products)
            for field in ("price", "quantity", "currency_code")
        },
        "financial_product_rows_with_field": {
            field: sum(product.get(field) is not None for product in financial_products)
            for field in ("price", "old_price", "total_discount_value", "total_discount_percent", "actions")
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read Ozon posting lists and report field presence")
    parser.add_argument("start", help="first Moscow date (YYYY-MM-DD)")
    parser.add_argument("end", help="exclusive Moscow end date (YYYY-MM-DD)")
    parser.add_argument("--limit", default=100, type=int, help="requested page size (1–100)")
    args = parser.parse_args(argv)
    try:
        start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    except ValueError:
        print("Use ISO dates (YYYY-MM-DD)", file=sys.stderr)
        return 1
    try:
        since, to = _moscow_midnight(start), _moscow_midnight(end)
        client = SellerClient.from_env()
        summary = {}
        for scheme in _PATHS:
            try:
                postings = client.list_postings(scheme, since, to, limit=args.limit)
                summary[scheme] = _presence_summary(postings)
            except SellerAPIError as error:
                raise SellerAPIError(f"{scheme}: {error}") from None
    except (SellerAPIError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
