from datetime import date
from decimal import Decimal
from unittest.mock import Mock

import pytest

from ozon_sync.fx import BuyerFx, CbrRates


DAY = date(2026, 11, 15)
WEEKEND_XML = b"""<ValCurs Date="14.11.2026">
<Valute><CharCode>KZT</CharCode><Nominal>100</Nominal><Value>18,5185</Value></Valute>
<Valute><CharCode>USD</CharCode><Nominal>1</Nominal><Value>82,1516</Value></Valute>
<Valute><CharCode>EUR</CharCode><Nominal>1</Nominal><Value>90,0050</Value></Valute>
</ValCurs>"""


def test_weekend_nominal_precision_and_offline_replay(tmp_path):
    fetch = Mock(return_value=WEEKEND_XML)
    rates = CbrRates(tmp_path, fetch)
    fx = BuyerFx(rates)
    kzt = fx.convert("kzt", DAY, "KZT", Decimal("7133.00"), 1)
    usd = fx.convert("usd", DAY, "USD", Decimal("2"), 2)
    eur = fx.convert("eur", DAY, "EUR", Decimal("1"), 2)
    assert kzt["nominal"] == 100
    assert kzt["rate_rub"] == Decimal("18.5185")
    assert kzt["effective_date"] == "2026-11-14"
    assert kzt["rub_if_line_total"] == Decimal("1320.92")
    assert kzt["estimated_fx"] is True
    assert usd["rub_if_per_unit"] == Decimal("328.61")
    assert eur["rub_if_line_total"] == Decimal("90.01")
    assert eur["rub_if_per_unit"] == Decimal("180.01")
    fetch.assert_called_once_with("https://www.cbr.ru/scripts/XML_daily.asp?date_req=15/11/2026")
    offline = BuyerFx(CbrRates(tmp_path, offline=True))
    assert offline.convert("kzt", DAY, "KZT", Decimal("7133.00"), 1) == kzt
    assert offline.convert("kzt", date(2026, 11, 16), "KZT", Decimal("1"), 1)["blocker"] == "cbr_quote_unavailable"


def test_ozon_evidence_takes_priority_and_matches_original(tmp_path):
    fetch = Mock(side_effect=AssertionError("Ozon and RUB do not fetch quotes"))
    evidence = {
        "basis": "same_ozon_buyer_amount", "report_date_moscow": DAY.isoformat(),
        "source_currency": "KZT", "source_amount": "7133.00", "rub_equivalent": "1318.41",
        "source": "Reviewed Ozon evidence for this buyer position",
    }
    fx = BuyerFx(CbrRates(tmp_path, fetch), {"item": evidence})
    confirmed = fx.convert("item", DAY, "KZT", Decimal("7133.00"), 1)
    assert confirmed["rub_if_line_total"] == Decimal("1318.41")
    assert confirmed["estimated_fx"] is False
    assert confirmed["source"] == evidence["source"]
    with pytest.raises(ValueError, match="matching buyer amount"):
        fx.convert("item", DAY, "KZT", Decimal("7134.00"), 1)
    native = fx.convert("rub", DAY, "RUB", Decimal("42.00"), 2)
    assert (native["nominal"], native["rate_rub"], native["rub_if_per_unit"]) == (1, 1, Decimal("84.00"))
    fetch.assert_not_called()


def test_unlisted_and_failed_or_future_rate_never_use_another_day(tmp_path):
    valid = BuyerFx(CbrRates(tmp_path / "ok", Mock(return_value=WEEKEND_XML)))
    assert valid.convert("item", DAY, "ZZZ", Decimal("12"), 1)["blocker"] == "cbr_currency_unlisted"
    future = BuyerFx(CbrRates(tmp_path / "future", Mock(return_value=WEEKEND_XML.replace(b"14.11", b"16.11"))))
    result = future.convert("item", DAY, "KZT", Decimal("12"), 1)
    assert result["rub_if_per_unit"] is None
    assert result["blocker"] == "cbr_rates_unavailable"
    failed_fetch = Mock(side_effect=OSError)
    failed = BuyerFx(CbrRates(tmp_path / "failed", failed_fetch))
    assert failed.convert("item", DAY, "KZT", Decimal("12"), 1)["blocker"] == "cbr_rates_unavailable"
    failed.convert("item", DAY, "USD", Decimal("12"), 1)
    failed_fetch.assert_called_once()
