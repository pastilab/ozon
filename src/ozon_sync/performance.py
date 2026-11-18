"""Read and archive the isolated SportBerry Performance API connection."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener, ProxyHandler
from uuid import UUID, uuid4

from .reporting_dates import moscow_date
from .seller import _NoRedirect, _retry_delay, _invalid_json_constant


HOST = "https://api-performance.ozon.ru"
_MAX_BODY = 32 * 1024 * 1024
_PREFIX = "OZON_SPORTBERRY_PERFORMANCE_"


class PerformanceError(ValueError):
    """A sanitized Performance API or archive failure."""


def reporting_window(start, end, *, now=None):
    if type(start) is not date or type(end) is not date or not 0 < (end - start).days <= 62:
        raise PerformanceError("Select an ordered period of at most 62 Moscow days")
    if end > moscow_date(now):
        raise PerformanceError("Performance reporting includes only completed Moscow days")


class PerformanceClient:
    def __init__(self, client_id, client_secret, *, opener=None, sleep=time.sleep, clock=time.monotonic):
        if any(not isinstance(value, str) or not value or any(ord(c) < 33 for c in value)
               for value in (client_id, client_secret)):
            raise PerformanceError("Configure the SportBerry Performance Client ID and Client Secret")
        self._client_id = client_id
        self._client_secret = client_secret
        self._open = opener or build_opener(ProxyHandler({}), _NoRedirect()).open
        self._sleep = sleep
        self._clock = clock
        self._token = None
        self._expires = 0
        self.account_fingerprint = sha256(client_id.encode("utf-8")).hexdigest()

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ
        return cls(env.get(_PREFIX + "CLIENT_ID"), env.get(_PREFIX + "CLIENT_SECRET"))

    def _request(self, method, path, *, payload=None, query=None, token=None):
        url = HOST + path
        if query:
            url += "?" + urlencode(query, doseq=True)
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        for attempt in range(3):
            try:
                request = Request(url, data=body, headers=headers, method=method)
                with self._open(request, timeout=30) as response:
                    raw = response.read(_MAX_BODY + 1)
                    if len(raw) > _MAX_BODY:
                        raise PerformanceError("Performance response exceeds the local size limit")
                    return raw
            except HTTPError as error:
                status = error.code
                delay = _retry_delay(error.headers.get("Retry-After"), attempt)
                error.close()
                if status != 429 and not (method == "GET" and 500 <= status < 600):
                    raise PerformanceError(f"Performance API returned HTTP {status}") from None
                message = f"Performance API returned HTTP {status}"
            except (URLError, OSError):
                message = "Performance API connection failed"
                delay = _retry_delay(None, attempt)
                if method != "GET":
                    raise PerformanceError(message) from None
            if attempt < 2 and delay <= 30:
                self._sleep(delay)
            else:
                break
        raise PerformanceError(message)

    @staticmethod
    def _json(raw):
        try:
            return json.loads(raw, parse_float=Decimal, parse_constant=_invalid_json_constant)
        except (ValueError, RecursionError):
            raise PerformanceError("Performance API returned invalid JSON") from None

    def _access_token(self):
        if self._token is None or self._clock() >= self._expires:
            response = self._json(self._request("POST", "/api/client/token", payload={
                "client_id": self._client_id, "client_secret": self._client_secret,
                "grant_type": "client_credentials",
            }))
            token = response.get("access_token")
            expiry = response.get("expires_in")
            if (
                not isinstance(token, str) or not token or any(ord(c) < 33 for c in token)
                or type(expiry) is not int or expiry <= 0
                or response.get("token_type", "").lower() != "bearer"
            ):
                raise PerformanceError("Invalid Performance authorization response")
            self._token = token
            self._expires = self._clock() + max(0, expiry - 30)
        return self._token

    def campaigns(self, observer, *, page_size=100, max_pages=1000):
        campaigns = {}
        for page in range(1, max_pages + 1):
            raw = self._request("GET", "/api/client/campaign", token=self._access_token(),
                                query={"page": page, "pageSize": page_size, "state": "CAMPAIGN_STATE_UNKNOWN"})
            response = self._json(raw)
            items = response.get("list")
            if not isinstance(items, list) or len(items) > page_size:
                raise PerformanceError("Invalid campaign listing")
            observer(f"campaigns-{page:04}.json", raw, "/api/client/campaign")
            for item in items:
                identity = str(item.get("id", ""))
                if not identity.isascii() or not identity.isdecimal() or identity in campaigns:
                    raise PerformanceError("Campaign listing contains an invalid or duplicate ID")
                campaigns[identity] = item
            if len(items) < page_size:
                return campaigns
        raise PerformanceError("Campaign pagination did not reach its final page")

    def daily(self, start, end):
        reporting_window(start, end)
        return self._request("GET", "/api/client/statistics/daily", token=self._access_token(), query={
            "dateFrom": start.isoformat(), "dateTo": (end - timedelta(days=1)).isoformat(),
        })

    def expense(self, start, end):
        reporting_window(start, end)
        return self._request("GET", "/api/client/statistics/expense", token=self._access_token(), query={
            "dateFrom": start.isoformat(), "dateTo": (end - timedelta(days=1)).isoformat(),
        })

    def cpc_day(self, day):
        reporting_window(day, day + timedelta(days=1))
        return self._request("GET", "/api/client/statistics/campaign/product", token=self._access_token(), query={
            "dateFrom": day.isoformat(), "dateTo": day.isoformat(),
        })

    def campaign_report(self, campaign_ids, start, end, observer, *, resume_uuid=None, polls=30):
        reporting_window(start, end)
        if not 1 <= len(campaign_ids) <= 10 or any(not str(x).isdecimal() for x in campaign_ids):
            raise PerformanceError("Select between one and ten campaign IDs")
        job = resume_uuid
        if job is None:
            raw = self._request("POST", "/api/client/statistics", token=self._access_token(), payload={
                "campaigns": campaign_ids, "dateFrom": start.isoformat(),
                "dateTo": (end - timedelta(days=1)).isoformat(), "groupBy": "DATE",
            })
            job = self._json(raw).get("UUID")
            observer("report-request.json", raw, "/api/client/statistics")
        try:
            job = str(UUID(job))
        except (ValueError, TypeError, AttributeError):
            raise PerformanceError("Invalid Performance report UUID") from None
        for attempt in range(polls):
            raw = self._request("GET", "/api/client/statistics/" + job, token=self._access_token())
            status = self._json(raw)
            observer(f"report-status-{attempt:04}.json", raw, "/api/client/statistics/" + job)
            if status.get("UUID") != job:
                raise PerformanceError("Performance report UUID changed")
            if status.get("state") == "OK":
                raw = self._request("GET", "/api/client/statistics/report", token=self._access_token(),
                                    query={"UUID": job})
                observer("report-body.bin", raw, "/api/client/statistics/report")
                return {"uuid": job, "state": "OK", "raw": raw}
            if status.get("state") not in ("NOT_STARTED", "IN_PROGRESS"):
                raise PerformanceError("Performance report failed")
            if attempt + 1 < polls:
                self._sleep(2)
        return {"uuid": job, "state": "IN_PROGRESS", "raw": None}


def capture_performance(client, start, end, data_dir, *, include_controls=False):
    reporting_window(start, end)
    root = Path(data_dir) / "stores" / "sportberry" / "performance"
    if any(path.is_symlink() for path in (Path(data_dir), root.parent.parent, root.parent, root)):
        raise PerformanceError("Performance archive must use local directories")
    root.mkdir(parents=True, exist_ok=True)
    binding = root / "account.sha256"
    try:
        with binding.open("x", encoding="ascii") as file:
            file.write(client.account_fingerprint)
    except FileExistsError:
        if binding.read_text(encoding="ascii") != client.account_fingerprint:
            raise PerformanceError("Performance credentials belong to a different bound account")
    snapshot_id = uuid4().hex
    with TemporaryDirectory(dir=root, prefix=".pending-") as temporary:
        folder = Path(temporary)
        sources = []

        def save(name, raw, endpoint):
            with (folder / name).open("xb") as file:
                file.write(raw)
            sources.append({"path": name, "sha256": sha256(raw).hexdigest(), "endpoint": endpoint})

        campaigns = client.campaigns(save)
        daily = client.daily(start, end)
        if not daily.strip() or daily.lstrip().startswith(b"<"):
            raise PerformanceError("Performance daily report is empty or is not a data report")
        save("daily.csv", daily, "/api/client/statistics/daily")
        if include_controls:
            save("expense.csv", client.expense(start, end), "/api/client/statistics/expense")
            for offset in range((end - start).days):
                day = start + timedelta(days=offset)
                save(f"cpc-{day}.csv", client.cpc_day(day), "/api/client/statistics/campaign/product")
        manifest = {
            "schema_version": 1, "store_id": "sportberry", "snapshot_id": snapshot_id,
            "account_fingerprint": client.account_fingerprint, "fetched_at": datetime.now(timezone.utc).isoformat(),
            "moscow_start": start.isoformat(), "moscow_end_exclusive": end.isoformat(),
            "campaigns": campaigns, "sources": sources, "transport_complete": True,
            "coverage_status": "pending_schema_and_ui_verification",
        }
        (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, default=str), encoding="utf-8")
        folder.rename(root / snapshot_id)
    return manifest
