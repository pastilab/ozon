from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import json
import traceback
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from ozon_sync.seller import SellerAPIError, SellerClient, main


MOSCOW = timezone(timedelta(hours=3))
SINCE = datetime(2026, 11, 1, tzinfo=MOSCOW)
TO = SINCE + timedelta(days=2)


def posting(number, **fields):
    return {
        "posting_number": number,
        "order_number": "order-1",
        "products": [{"sku": 1, "quantity": 2, "price": "100.00"}],
        **fields,
    }


def page(*postings, cursor="", has_next=False):
    return {"postings": list(postings), "cursor": cursor, "has_next": has_next}


class FakeOpener:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    def __call__(self, request, *, timeout):
        self.requests.append((request, timeout))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        if not isinstance(response, bytes):
            response = json.dumps(response).encode()
        return BytesIO(response)


class SellerClientTests(unittest.TestCase):
    def test_posting_pages_keep_distinct_split_postings_and_collapse_exact_repeats(self):
        paths = (("FBO", "/v3/posting/fbo/list"), ("FBS", "/v4/posting/fbs/list"))
        for scheme, path in paths:
            with self.subTest(scheme=scheme):
                first = posting("part-1")
                split = posting("part-2", parent_posting_number="part-1")
                opener = FakeOpener(
                    page(first, cursor="next", has_next=True), page(first, split)
                )
                client = SellerClient.from_env(
                    {"OZON_CLIENT_ID": "test-client", "OZON_API_KEY": "test-key"}, opener=opener
                )

                self.assertEqual(
                    client.list_postings(scheme, SINCE, TO, limit=2), (first, split)
                )
                requests = [request for request, _ in opener.requests]
                for request in requests:
                    self.assertEqual(request.full_url, f"https://api-seller.ozon.ru{path}")
                    self.assertEqual(request.get_method(), "POST")
                    self.assertEqual(request.get_header("Api-key"), "test-key")
                    self.assertEqual(request.get_header("Client-id"), "test-client")
                first_body, next_body = [json.loads(request.data) for request in requests]
                self.assertEqual(first_body.get("cursor", ""), "")
                self.assertEqual(next_body, {**first_body, "cursor": "next"})
                self.assertEqual(first_body["limit"], 2)
                self.assertEqual(datetime.fromisoformat(first_body["filter"]["since"]), SINCE)
                self.assertEqual(datetime.fromisoformat(first_body["filter"]["to"]), TO)

    def test_repeat_is_independent_of_prior_calls(self):
        item = posting("same")
        opener = FakeOpener(page(item), page(item), page())
        client = SellerClient("test-client", "test-key", opener=opener)

        self.assertEqual(client.list_postings("FBO", SINCE, TO), (item,))
        self.assertEqual(client.list_postings("FBO", SINCE, TO), (item,))
        self.assertEqual(client.list_postings("FBO", SINCE, TO), ())

    def test_incomplete_or_invalid_second_page_never_returns_partial_postings(self):
        responses = (
            page(cursor="next", has_next=True),
            page(has_next=True),
            page(posting("valid", status="changed")),
            page({"posting_number": "broken", "products": [None]}),
            {"postings": []},
            b"not JSON",
            TimeoutError("internal transport detail"),
        )
        for second_page in responses:
            with self.subTest(second_page=second_page):
                opener = FakeOpener(
                    page(posting("valid"), cursor="next", has_next=True), second_page
                )
                client = SellerClient("test-client", "test-key", opener=opener, attempts=1)

                with self.assertRaises(SellerAPIError):
                    client.list_postings("FBS", SINCE, TO)

                self.assertEqual(len(opener.requests), 2)

    def test_page_budget_is_not_silent_truncation(self):
        opener = FakeOpener(page(posting("valid"), cursor="next", has_next=True))
        client = SellerClient("test-client", "test-key", opener=opener)

        with self.assertRaises(SellerAPIError):
            client.list_postings("FBO", SINCE, TO, max_pages=1)

        self.assertEqual(len(opener.requests), 1)

    def test_transient_errors_retry_same_page(self):
        throttled = HTTPError(
            "https://api-seller.ozon.ru", 429, "throttled", {"Retry-After": "4"}, BytesIO()
        )
        item = posting("valid")
        opener = FakeOpener(throttled, TimeoutError(), page(item))
        delays = []
        client = SellerClient("test-client", "test-key", opener=opener, sleep=delays.append)

        self.assertEqual(client.list_postings("FBO", SINCE, TO), (item,))
        self.assertEqual(len(delays), 2)
        self.assertEqual(delays[0], 4)
        self.assertTrue(all(delay >= 0 for delay in delays))
        self.assertEqual(len({request.data for request, _ in opener.requests}), 1)

    def test_permanent_http_error_hides_credentials_and_response_details(self):
        token = "private-key-sentinel"
        client_id = "private-client-sentinel"
        body = "private-response-sentinel"
        error = HTTPError(
            f"https://api-seller.ozon.ru/{client_id}",
            403,
            token,
            {},
            BytesIO(body.encode()),
        )
        opener = FakeOpener(error)
        client = SellerClient(client_id, token, opener=opener)

        with self.assertRaises(SellerAPIError) as failure:
            client.list_postings("FBO", SINCE, TO)

        rendered_traceback = "".join(traceback.format_exception(failure.exception))
        for value in (client_id, token, body):
            self.assertNotIn(value, repr(client))
            self.assertNotIn(value, rendered_traceback)
        self.assertEqual(len(opener.requests), 1)

    def test_missing_ozon_configuration_mentions_names_only(self):
        with self.assertRaisesRegex(ValueError, "OZON_API_KEY") as failure:
            SellerClient.from_env({"OZON_CLIENT_ID": "private-client-sentinel"})

        self.assertNotIn("private-client-sentinel", str(failure.exception))

    def test_cli_reports_counts_without_printing_posting_data(self):
        private_value = "private-posting-sentinel"
        item = posting(private_value)
        opener = FakeOpener(page(item), page())
        client = SellerClient("test-client", "test-key", opener=opener)
        stdout = StringIO()

        with patch.object(SellerClient, "from_env", return_value=client):
            with redirect_stdout(stdout):
                self.assertEqual(main(["2026-11-01", "2026-11-03"]), 0)

        self.assertNotIn(private_value, stdout.getvalue())
        summary = json.loads(stdout.getvalue())
        self.assertEqual(summary["FBO"]["postings"], 1)
        self.assertEqual(summary["FBS"]["postings"], 0)
        self.assertEqual(summary["FBO"]["product_rows_with_field"]["price"], 1)
        for request, _ in opener.requests:
            bounds = json.loads(request.data)["filter"]
            self.assertEqual(bounds["since"], "2026-10-31T21:00:00Z")
            self.assertEqual(bounds["to"], "2026-11-02T21:00:00Z")

    def test_cli_omits_summary_when_second_scheme_fails(self):
        opener = FakeOpener(page(posting("valid")), b"invalid")
        client = SellerClient("test-client", "test-key", opener=opener)
        stdout, stderr = StringIO(), StringIO()

        with patch.object(SellerClient, "from_env", return_value=client):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertEqual(main(["2026-11-01", "2026-11-03"]), 1)

        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("FBS", stderr.getvalue())
