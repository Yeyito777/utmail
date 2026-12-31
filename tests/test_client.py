from __future__ import annotations

import json
import unittest

import requests
from helpers import session

from utmail_tool.client import OwaClient
from utmail_tool.errors import NetworkError, SessionRejectedError


class FakeResponse:
    def __init__(self, status: int, payload, *, headers=None):
        self.status_code = status
        self.headers = requests.structures.CaseInsensitiveDict(headers or {"Content-Type": "application/json"})
        self._content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()

    def iter_content(self, chunk_size=65536):
        yield self._content

    def close(self):
        pass


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


class InterruptedResponse(FakeResponse):
    def iter_content(self, chunk_size=65536):
        yield b"partial"
        raise requests.exceptions.ChunkedEncodingError("connection dropped at PRIVATE_URL")

    def close(self):
        self.closed = True


class ClientTests(unittest.TestCase):
    def test_interrupted_stream_is_a_clean_network_error_for_json_and_downloads(self):
        for method, path in (("get_json", "/api/v2.0/me/messages"), ("get_bytes", "/api/v2.0/me/messages/1/attachments/2/$value")):
            with self.subTest(method=method):
                response = InterruptedResponse(200, b"")
                transport = FakeTransport([response])
                client = OwaClient(session(), transport=transport)
                with self.assertRaises(NetworkError) as caught:
                    getattr(client, method)(path)
                self.assertNotIn("PRIVATE_URL", str(caught.exception))
                self.assertTrue(response.closed)
                self.assertEqual(len(transport.calls), 1)

    def test_get_is_bearer_authenticated_and_redirects_are_disabled(self):
        transport = FakeTransport([FakeResponse(200, {"value": []})])
        client = OwaClient(session(), transport=transport)
        client.get_json("/api/v2.0/me/messages")
        url, kwargs = transport.calls[0]
        self.assertEqual(url, "https://outlook.cloud.microsoft/api/v2.0/me/messages")
        self.assertTrue(kwargs["headers"]["Authorization"].startswith("Bearer "))
        self.assertFalse(kwargs["allow_redirects"])

    def test_outside_origin_and_pagination_are_rejected(self):
        client = OwaClient(session(), transport=FakeTransport([]))
        with self.assertRaises(NetworkError):
            client.validate_url("https://evil.example/api/v2.0/me/messages")
        transport = FakeTransport([FakeResponse(200, {"value": [], "@odata.nextLink": "https://evil.example/api/v2.0/x"})])
        with self.assertRaises(NetworkError):
            OwaClient(session(), transport=transport).collect("/api/v2.0/me/messages", limit=2)

    def test_rejected_session_has_actionable_error(self):
        transport = FakeTransport([FakeResponse(401, {})])
        with self.assertRaises(SessionRejectedError):
            OwaClient(session(), transport=transport).get_json("/api/v2.0/me")

    def test_missing_collection_is_not_a_successful_empty_inbox(self):
        client = OwaClient(session(), transport=FakeTransport([FakeResponse(200, {})]))
        with self.assertRaisesRegex(NetworkError, "invalid result collection"):
            client.collect("/api/v2.0/me/messages", limit=20)
        client = OwaClient(session(), transport=FakeTransport([FakeResponse(200, {"value": []})]))
        self.assertEqual(client.collect("/api/v2.0/me/messages", limit=20), [])

    def test_non_object_error_responses_still_report_the_http_status(self):
        for payload in ({"error": "bad_request"}, {"error": None}):
            with self.subTest(payload=payload):
                client = OwaClient(session(), transport=FakeTransport([FakeResponse(400, payload)]))
                with self.assertRaisesRegex(NetworkError, "Outlook returned HTTP 400"):
                    client.get_json("/api/v2.0/me/messages")

    def test_bounded_retry(self):
        transport = FakeTransport([
            FakeResponse(503, {}, headers={"Retry-After": "100"}),
            FakeResponse(200, {"value": []}),
        ])
        delays = []
        result = OwaClient(session(), transport=transport, sleeper=delays.append).get_json("/api/v2.0/me/messages")
        self.assertEqual(result, {"value": []})
        self.assertEqual(delays, [5.0])
