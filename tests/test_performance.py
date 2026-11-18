from datetime import date, datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from ozon_sync.performance import PerformanceClient, PerformanceError, capture_performance, reporting_window


class Response(BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def encoded(value):
    return json.dumps(value).encode()


TOKEN = {"access_token": "private-token", "expires_in": 1800, "token_type": "Bearer"}
START, END = date(2026, 10, 12), date(2026, 10, 14)


def client(responses, **kwargs):
    opener = Mock(side_effect=[Response(encoded(x)) if isinstance(x, dict) else x for x in responses])
    return PerformanceClient("performance-id", "private-secret", opener=opener, **kwargs), opener


def test_credentials_and_redaction(tmp_path):
    with pytest.raises(PerformanceError, match="Configure"):
        PerformanceClient.from_env({"OZON_CLIENT_ID": "seller-id", "OZON_API_KEY": "seller-secret"})
    performance, opener = client([
        TOKEN, {"list": [{"id": "1", "advObjectType": "SKU"}]}, Response(b"id;date;views\n1;2026-10-12;0\n"),
    ])
    manifest = capture_performance(performance, START, END, tmp_path)
    folder = tmp_path / "stores/sportberry/performance" / manifest["snapshot_id"]
    for entry in manifest["sources"]:
        raw = (folder / entry["path"]).read_bytes()
        assert sha256(raw).hexdigest() == entry["sha256"]
        assert b"private-token" not in raw and b"private-secret" not in raw
    assert manifest["coverage_status"] == "pending_schema_and_ui_verification"
    assert len(opener.call_args_list) == 3
    assert opener.call_args_list[-1].args[0].full_url.endswith("dateFrom=2026-10-12&dateTo=2026-10-13")


def test_pagination_duplicate_page_and_page_budget_fail():
    performance, _ = client([TOKEN, {"list": [{"id": "1"}]}, {"list": [{"id": "2"}]}, {"list": []}])
    assert set(performance.campaigns(Mock(), page_size=1)) == {"1", "2"}
    performance, _ = client([TOKEN, {"list": [{"id": "1"}]}, {"list": [{"id": "1"}]}])
    with pytest.raises(PerformanceError, match="duplicate"):
        performance.campaigns(Mock(), page_size=1)
    performance, _ = client([TOKEN, {"list": [{"id": "1"}]}])
    with pytest.raises(PerformanceError, match="final page"):
        performance.campaigns(Mock(), page_size=1, max_pages=1)


def test_429_retries_obey_retry_after_and_errors_do_not_echo_secrets():
    rate_limit = HTTPError("https://api-performance.ozon.ru", 429, "rate limit", {"Retry-After": "2"}, None)
    sleep = Mock()
    performance, _ = client([TOKEN, rate_limit, {"list": []}], sleep=sleep)
    assert performance.campaigns(Mock()) == {}
    sleep.assert_called_once_with(2)
    forbidden = HTTPError("https://api-performance.ozon.ru", 403, "private-secret", {}, BytesIO(b"private-secret"))
    performance, _ = client([TOKEN, forbidden])
    with pytest.raises(PerformanceError, match="HTTP 403") as error:
        performance.campaigns(Mock())
    assert "private-secret" not in str(error.value)


def test_async_pending_resume_and_failed_report():
    identity = "0c159c60-ab92-46d9-9a6b-d225dbf5c7b1"
    performance, opener = client([TOKEN, {"UUID": identity}, {"UUID": identity, "state": "IN_PROGRESS"}])
    result = performance.campaign_report(["1"], START, END, Mock(), polls=1)
    assert result == {"uuid": identity, "state": "IN_PROGRESS", "raw": None}
    performance, opener = client([TOKEN, {"UUID": identity, "state": "OK"}, Response(b"report")])
    assert performance.campaign_report(["1"], START, END, Mock(), resume_uuid=identity)["raw"] == b"report"
    assert all(call.args[0].get_method() == "GET" for call in opener.call_args_list[1:])
    performance, _ = client([TOKEN, {"UUID": identity}, {"UUID": identity, "state": "ERROR"}])
    with pytest.raises(PerformanceError, match="failed"):
        performance.campaign_report(["1"], START, END, Mock(), polls=1)


def test_empty_report_and_wrong_account_do_not_publish_snapshot(tmp_path):
    performance, _ = client([TOKEN, {"list": []}, Response(b"")])
    with pytest.raises(PerformanceError, match="empty"):
        capture_performance(performance, START, END, tmp_path)
    root = tmp_path / "stores/sportberry/performance"
    assert not [path for path in root.iterdir() if path.is_dir()]
    other = PerformanceClient("other-account", "other-secret")
    with pytest.raises(PerformanceError, match="different"):
        capture_performance(other, START, END, tmp_path)


def test_completed_days_are_checked_before_a_request():
    instant = datetime(2026, 11, 18, 20, 59, tzinfo=timezone.utc)
    reporting_window(date(2026, 11, 17), date(2026, 11, 18), now=instant)
    with pytest.raises(PerformanceError, match="completed"):
        reporting_window(date(2026, 11, 17), date(2026, 11, 19), now=instant)
    with pytest.raises(PerformanceError, match="62"):
        reporting_window(date(2026, 1, 1), date(2026, 11, 18), now=instant)


def test_expired_token_is_refreshed():
    performance, opener = client([
        TOKEN, {"list": []}, {**TOKEN, "access_token": "replacement-token"}, {"list": []},
    ], clock=Mock(side_effect=[0, 2000, 2000]))
    performance.campaigns(Mock())
    performance.campaigns(Mock())
    assert opener.call_args_list[1].args[0].headers["Authorization"] == "Bearer private-token"
    assert opener.call_args_list[3].args[0].headers["Authorization"] == "Bearer replacement-token"
