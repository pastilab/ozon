"""Auditable buyer-currency conversion for management reports."""

from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import build_opener
from xml.etree import ElementTree

from .seller import _NoRedirect


_CENT = Decimal("0.01")
_MAX_XML = 256 * 1024


def amount(value):
    try:
        number = Decimal(value)
        if number.is_finite() and number >= 0:
            return number
    except (TypeError, InvalidOperation):
        pass
    raise ValueError("Invalid nonnegative amount")


def _cbr_source(day):
    return f"https://www.cbr.ru/scripts/XML_daily.asp?date_req={day:%d/%m/%Y}"


def _fetch_xml(url):
    with build_opener(_NoRedirect()).open(url, timeout=10) as response:
        return response.read(_MAX_XML + 1)


def _parse_daily_xml(raw, day):
    if len(raw) > _MAX_XML:
        raise ValueError("CBR exchange rate response is too large")
    root = ElementTree.fromstring(raw)
    if root.tag != "ValCurs":
        raise ValueError("Invalid CBR exchange rate response")
    effective = datetime.strptime(root.attrib.get("Date", ""), "%d.%m.%Y").date()
    if effective > day:
        raise ValueError("CBR quote was not yet effective on the report day")
    rates = {}
    for item in root.findall("Valute"):
        code = item.findtext("CharCode")
        nominal = int(item.findtext("Nominal", "0"))
        rate = amount(item.findtext("Value", "").replace(",", "."))
        if not code or code in rates or nominal <= 0 or rate <= 0:
            raise ValueError("Invalid CBR currency quote")
        rates[code] = (nominal, rate)
    if not rates:
        raise ValueError("CBR daily exchange rate response is empty")
    return effective, rates


class CbrRates:
    """Cache the original official response under the exact requested Moscow date."""

    def __init__(self, cache_dir, fetch=_fetch_xml, *, offline=False):
        self.cache_dir = Path(cache_dir)
        self.fetch = fetch
        self.offline = offline
        self._daily = {}

    def _load(self, day):
        source = _cbr_source(day)
        path = self.cache_dir / f"{day.isoformat()}.xml"
        if path.is_file():
            raw = path.read_bytes()
            effective, rates = _parse_daily_xml(raw, day)
        else:
            if self.offline:
                return None
            raw = self.fetch(source)
            effective, rates = _parse_daily_xml(raw, day)
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=self.cache_dir, delete=False) as file:
                temp = Path(file.name)
                file.write(raw)
            try:
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
        return effective, rates, sha256(raw).hexdigest()

    def quote(self, day, currency):
        if day not in self._daily:
            try:
                self._daily[day] = (self._load(day), "cbr_quote_unavailable")
            except (OSError, ValueError, ElementTree.ParseError):
                self._daily[day] = (None, "cbr_rates_unavailable")
        daily, blocker = self._daily[day]
        source = _cbr_source(day)
        if daily is None:
            return {"source": source, "blocker": blocker}
        effective, rates, digest = daily
        if currency not in rates:
            return {"source": source, "quote_sha256": digest, "blocker": "cbr_currency_unlisted"}
        nominal, rate = rates[currency]
        return {
            "source": source, "quote_sha256": digest, "effective_date": effective.isoformat(),
            "nominal": nominal, "rate_rub": rate,
        }


class BuyerFx:
    """Use curated same-position Ozon evidence before the CBR fallback."""

    def __init__(self, rates=None, ozon_evidence=None):
        self.rates = rates
        self.ozon_evidence = {} if ozon_evidence is None else ozon_evidence

    def convert(self, record_key, day, currency, original, quantity):
        details = {
            "record_key": record_key, "report_date_moscow": day.isoformat(),
            "source_amount": original, "source_currency": currency, "quantity": quantity,
            "estimated_fx": None, "nominal": None, "rate_rub": None, "effective_date": None,
            "rub_if_line_total": None, "rub_if_per_unit": None,
        }
        if currency == "RUB":
            rub = original
            details.update({
                "source": "ozon_posting_report_buyer_amount", "nominal": 1, "rate_rub": Decimal(1),
                "effective_date": day.isoformat(), "estimated_fx": False,
            })
        elif record_key in self.ozon_evidence:
            evidence = self.ozon_evidence[record_key]
            if (
                not isinstance(evidence, dict) or evidence.get("basis") != "same_ozon_buyer_amount"
                or evidence.get("report_date_moscow") != day.isoformat()
                or evidence.get("source_currency") != currency
                or amount(evidence.get("source_amount")) != original
                or not isinstance(evidence.get("source"), str) or not evidence["source"].strip()
            ):
                raise ValueError("Ozon RUB evidence must document the matching buyer amount")
            rub = amount(evidence.get("rub_equivalent"))
            if rub != rub.quantize(_CENT):
                raise ValueError("Confirmed Ozon RUB equivalent must be expressed to kopecks")
            details.update({"source": evidence["source"], "estimated_fx": False})
        else:
            quote = self.rates.quote(day, currency) if self.rates else {"blocker": "cbr_rates_unavailable"}
            details.update(quote)
            if "blocker" in quote:
                return details
            rub = original * quote["rate_rub"] / quote["nominal"]
            details["estimated_fx"] = True
        details["rub_if_line_total"] = rub.quantize(_CENT, rounding=ROUND_HALF_UP)
        details["rub_if_per_unit"] = (rub * quantity).quantize(_CENT, rounding=ROUND_HALF_UP)
        return details
