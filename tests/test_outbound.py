"""Controlled fixtures only: never authenticate, open browser, or reach network."""
from __future__ import annotations

import copy
import io
import json
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import requests
from helpers import session
from test_client import FakeResponse
from utmail_tool.client import OwaClient
from utmail_tool.errors import NetworkError, UsageError
from utmail_tool.outbound import OutboundClient, Outbox, message
from utmail_tool.storage import read_private_json


class Transport:
    def __init__(self):
        self.row = None
        self.sent = []
        self.posts = []
        self.gets = []
        self.create_timeout = False
        self.send_timeout = False
        self.send_status = 202
        self.deliver = True
        self.attachments = []
        self.read_failure = False

    def get(self, url, **kwargs):
        self.gets.append((url, kwargs))
        if self.read_failure:
            return FakeResponse(500, {"error": {"message": "sensitive-upstream-data"}})
        if url.endswith("/me"):
            return FakeResponse(200, {"EmailAddress": session().mailbox})
        if url.endswith("/attachments"):
            return FakeResponse(200, {"value": self.attachments})
        if "mailfolders/sentitems/messages" in url:
            return FakeResponse(200, {"value": copy.deepcopy(self.sent)})
        if url.endswith("/messages"):
            return FakeResponse(200, {"value": [copy.deepcopy(self.row)] if self.row else []})
        return FakeResponse(200, copy.deepcopy(self.row))

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        if url.endswith("/send"):
            if self.deliver and self.send_status == 202:
                row = copy.deepcopy(self.row)
                row.update(IsDraft=False, SentDateTime="2026-09-11T12:00:00Z")
                self.sent = [row]
            if self.send_timeout:
                raise requests.Timeout("sensitive-upstream-data")
            return FakeResponse(self.send_status, b"")
        self.row = copy.deepcopy(kwargs["json"])
        self.row.update(Id="immutable/id", IsDraft=True, ChangeKey="c1",
                        HasAttachments=False, ReplyTo=[], **{"@odata.etag": 'W/"c1"'})
        if self.create_timeout:
            raise requests.Timeout("sensitive-upstream-data")
        return FakeResponse(201, self.row)


class OutboundTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # A test bug must fail rather than touch a real service or launch auth.
        self.guard = patch("requests.Session", side_effect=AssertionError("LIVE NETWORK FORBIDDEN"))
        self.guard.start()
        self.addCleanup(self.guard.stop)
        # This unlock is test-local and never changes installed code or state.
        gate = patch.object(OutboundClient, "LIVE_SEND_VERIFIED", True)
        gate.start()
        self.addCleanup(gate.stop)
        self.transport = Transport()
        self.client = OutboundClient(session(), transport=self.transport, sleeper=lambda _: None)
        self.now = 1000
        self.box = Outbox(self.client, directory=Path(self.tmp.name) / "outbound", clock=lambda: self.now)
        self.op = str(uuid.uuid4())
        self.review = message(session().mailbox, ["recipient@example.org"], ["cc@example.org"],
                              ["bcc@example.org"], "Controlled fixture", "  Exact café\r\nline\n\n")

    def ready(self):
        self.box.draft(self.op, self.review)
        inspected = self.box.inspect(self.op)
        return self.box.approve(self.op, inspected["reviewHash"], 120, no_concurrent_editing=True)["confirmation"]

    def test_unverified_live_send_contract_is_fail_closed(self):
        confirmation = self.ready()
        with patch.object(OutboundClient, "LIVE_SEND_VERIFIED", False):
            with self.assertRaisesRegex(UsageError, "live send disabled"):
                self.box.send(self.op, confirmation)
            with self.assertRaisesRegex(UsageError, "live send disabled"):
                self.client.send_draft("immutable/id", 'W/"c1"')
        self.assertEqual(len(self.transport.posts), 1)
        self.assertEqual(read_private_json(self.box._path(self.op))["state"], "approved")

    def test_exact_review_and_sent_verified_not_just_202(self):
        confirmation = self.ready()
        self.assertEqual(read_private_json(self.box._path(self.op))["review"], self.review)
        result = self.box.send(self.op, confirmation)
        self.assertEqual(result["state"], "sent")
        self.assertEqual(result["sentId"], "immutable/id")
        self.assertEqual(len(self.transport.posts), 2)
        _, args = self.transport.posts[-1]
        self.assertEqual(args["headers"]["If-Match"], 'W/"c1"')
        self.assertNotIn("body-content-type", args["headers"]["Prefer"])
        self.assertFalse(args["allow_redirects"])
        self.assertEqual(self.transport.posts[0][1]["json"]["Body"]["Content"], self.review["body"])
        self.box.send(self.op, confirmation)
        self.box.verify(self.op)
        self.assertEqual(len(self.transport.posts), 2)

    def test_no_approval_no_send(self):
        self.box.draft(self.op, self.review)
        with self.assertRaises(UsageError):
            self.box.send(self.op, "yes")
        self.assertEqual(len(self.transport.posts), 1)

    def test_wrong_confirmation_consumes_approval(self):
        confirmation = self.ready()
        with self.assertRaises(UsageError):
            self.box.send(self.op, "wrong")
        with self.assertRaises(UsageError):
            self.box.send(self.op, confirmation)
        self.assertEqual(len(self.transport.posts), 1)

    def test_expired_approval_and_clock_rollback(self):
        for now in (999, 1120):
            with self.subTest(now=now):
                self.now = 1000
                confirmation = self.ready()
                self.now = now
                with self.assertRaises(UsageError):
                    self.box.send(self.op, confirmation)
        self.assertEqual(len(self.transport.posts), 1)

    def test_review_expiry_and_bounds(self):
        self.box.draft(self.op, self.review)
        inspected = self.box.inspect(self.op)
        for seconds in (0, 301):
            with self.assertRaises(UsageError):
                self.box.approve(self.op, inspected["reviewHash"], seconds, no_concurrent_editing=True)
        self.now += 301
        with self.assertRaises(UsageError):
            self.box.approve(self.op, inspected["reviewHash"], 120, no_concurrent_editing=True)

    def test_any_draft_mutation_invalidates_confirmation(self):
        mutations = [lambda r: r["Body"].update(Content="modified"),
                     lambda r: r.update(Subject="modified"),
                     lambda r: r["ToRecipients"][0]["EmailAddress"].update(Address="other@example.org"),
                     lambda r: r["BccRecipients"][0]["EmailAddress"].update(Address="other@example.org"),
                     lambda r: r.update(ChangeKey="c2"),
                     lambda r: r.update(**{"@odata.etag": 'W/"c2"'}),
                     lambda r: r.update(HasAttachments=True),
                     lambda r: r["Body"].update(ContentType="HTML"),
                     lambda r: r.update(IsDraft=False),
                     lambda r: r.update(SingleValueExtendedProperties=[])]
        original = None
        for mutate in mutations:
            if original:
                self.transport.row = copy.deepcopy(original)
            confirmation = self.ready()
            original = copy.deepcopy(self.transport.row)
            mutate(self.transport.row)
            with self.assertRaises(UsageError):
                self.box.send(self.op, confirmation)
            self.assertNotIn("approval", read_private_json(self.box._path(self.op)))
        self.assertEqual(len(self.transport.posts), 1)

    def test_change_before_approve_requires_new_inspection(self):
        self.box.draft(self.op, self.review)
        inspected = self.box.inspect(self.op)
        self.transport.row["Body"]["Content"] = "changed"
        with self.assertRaises(UsageError):
            self.box.approve(self.op, inspected["reviewHash"], 120, no_concurrent_editing=True)
        self.assertEqual(read_private_json(self.box._path(self.op))["state"], "draft")

    def test_reinspection_revokes_confirmation(self):
        confirmation = self.ready()
        self.box.inspect(self.op)
        with self.assertRaises(UsageError):
            self.box.send(self.op, confirmation)

    def test_hidden_attachment_blocks_send(self):
        confirmation = self.ready()
        self.transport.attachments = [{"Id": "hidden-inline"}]
        with self.assertRaises(UsageError):
            self.box.send(self.op, confirmation)

    def test_timeout_after_delivery_reconciles_without_resending(self):
        confirmation = self.ready()
        self.transport.send_timeout = True
        self.assertEqual(self.box.send(self.op, confirmation)["state"], "sent")
        self.assertEqual(len(self.transport.posts), 2)

    def test_202_and_timeout_without_sent_remain_pending_across_restart(self):
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                self.op = str(uuid.uuid4())
                self.review["subject"] = str(timeout)
                confirmation = self.ready()
                self.transport.deliver = False
                self.transport.send_timeout = timeout
                self.assertEqual(self.box.send(self.op, confirmation)["state"], "send_pending")
                restarted = Outbox(self.client, directory=self.box.directory, clock=lambda: self.now)
                before = len(self.transport.posts)
                restarted.send(self.op, confirmation)
                restarted.verify(self.op)
                self.assertEqual(len(self.transport.posts), before)

    def test_http_errors_and_redirects_never_retry_writes(self):
        for status in (301, 401, 403, 412, 429, 500, 502, 503, 504):
            self.op = str(uuid.uuid4())
            self.review["subject"] = str(status)
            confirmation = self.ready()
            self.transport.send_status = status
            before = len(self.transport.posts)
            self.assertEqual(self.box.send(self.op, confirmation)["state"], "send_pending")
            self.box.send(self.op, confirmation)
            self.assertEqual(len(self.transport.posts), before + 1)

    def test_create_timeout_reconciles_draft_without_second_create(self):
        self.transport.create_timeout = True
        self.assertEqual(self.box.draft(self.op, self.review)["state"], "draft_pending")
        self.box.draft(self.op, self.review)
        self.assertEqual(self.box.verify(self.op)["state"], "draft")
        self.assertEqual(len(self.transport.posts), 1)

    def test_create_timeout_no_evidence_stays_pending(self):
        self.transport.create_timeout = True
        self.box.draft(self.op, self.review)
        self.transport.row = None
        self.assertEqual(self.box.verify(self.op)["state"], "draft_pending")
        with self.assertRaises(UsageError):
            self.box.send(self.op, "anything")
        self.assertEqual(self.box.draft(self.op, self.review)["state"], "draft_pending")
        self.assertEqual(len(self.transport.posts), 1)

    def test_durable_write_ahead_barrier_on_process_interruption(self):
        confirmation = self.ready()
        with (patch.object(self.client, "send_draft", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.box.send(self.op, confirmation)
        self.assertEqual(self.box.send(self.op, confirmation)["state"], "send_pending")
        self.assertEqual(len(self.transport.posts), 1)

    def test_duplicate_op_and_duplicate_content_guard(self):
        self.box.draft(self.op, self.review)
        self.box.draft(self.op, self.review)
        with self.assertRaises(UsageError):
            self.box.draft(str(uuid.uuid4()), self.review)
        with self.assertRaises(UsageError):
            self.box.draft(str(uuid.uuid4()), {**self.review, "sender": self.review["sender"].upper()})
        with self.assertRaises(UsageError):
            self.box.draft(self.op, {**self.review, "body": "different"})
        self.assertEqual(len(self.transport.posts), 1)

    def test_concurrent_send_is_one_attempt(self):
        confirmation = self.ready()
        with ThreadPoolExecutor(max_workers=2) as pool:
            states = list(pool.map(lambda _: self.box.send(self.op, confirmation)["state"], range(2)))
        self.assertEqual(states, ["sent", "sent"])
        self.assertEqual(len(self.transport.posts), 2)

    def test_wrong_sent_content_or_duplicate_evidence_not_sent(self):
        confirmation = self.ready()
        self.transport.deliver = False
        self.box.send(self.op, confirmation)
        row = copy.deepcopy(self.transport.row)
        row.update(IsDraft=False, SentDateTime="2026-09-11T12:00:00Z")
        row["Body"]["Content"] = "wrong body"
        self.transport.sent = [row]
        self.assertEqual(self.box.verify(self.op)["state"], "send_pending")
        self.transport.sent = [row, row]
        self.assertEqual(self.box.verify(self.op)["state"], "send_pending")
        self.box.send(self.op, confirmation)
        self.assertEqual(len(self.transport.posts), 2)

    def test_late_sent_visibility_reconciles(self):
        confirmation = self.ready()
        self.transport.deliver = False
        self.box.send(self.op, confirmation)
        row = copy.deepcopy(self.transport.row)
        row.update(IsDraft=False, SentDateTime="2026-09-11T12:00:00Z")
        self.transport.sent = [row]
        self.assertEqual(self.box.verify(self.op)["state"], "sent")
        query = [args["params"] for url, args in self.transport.gets if "sentitems" in url][-1]
        self.assertIn(self.op, query["$filter"])
        self.assertEqual(query["$top"], 2)
        self.assertNotIn("$search", query)

    def test_private_state_and_sanitized_errors(self):
        self.box.draft(self.op, self.review)
        self.assertEqual(self.box.directory.stat().st_mode & 0o777, 0o700)
        for path in self.box.directory.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(session().access_token, path.read_text())
        self.transport.read_failure = True
        with self.assertRaises(NetworkError) as caught:
            self.box.inspect(self.op)
        self.assertNotIn("sensitive-upstream-data", str(caught.exception))

    def test_validation_before_mutation(self):
        for invalid in ("../escape", "not-a-uuid"):
            with self.assertRaises(UsageError):
                self.box.draft(invalid, self.review)
        with self.assertRaises(UsageError):
            self.box.draft(self.op, {**self.review, "sender": "wrong@example.org"})
        for body in ("", "a" * 24001, "\x00"):
            with self.assertRaises(UsageError):
                message(session().mailbox, ["recipient@example.org"], [], [], "subject", body)
        self.assertEqual(self.transport.posts, [])

    def test_existing_scans_have_no_mutation_methods(self):
        for name in ("create_draft", "send_draft", "_post_once"):
            self.assertFalse(hasattr(OwaClient, name))

    def test_expiry_during_preflight_blocks_post(self):
        confirmation = self.ready()
        original = self.client.fetch
        def delayed_fetch(message_id):
            self.now += 121
            return original(message_id)
        with patch.object(self.client, "fetch", side_effect=delayed_fetch), self.assertRaises(UsageError):
            self.box.send(self.op, confirmation)
        self.assertEqual(len(self.transport.posts), 1)

    def test_remote_edit_cannot_bypass_duplicate_content_claim(self):
        self.box.draft(self.op, self.review)
        other = str(uuid.uuid4())
        self.box.draft(other, {**self.review, "subject": "different"})
        self.transport.row["Subject"] = self.review["subject"]
        inspected = self.box.inspect(other)
        with self.assertRaises(UsageError):
            self.box.approve(other, inspected["reviewHash"], 120, no_concurrent_editing=True)

    def test_cli_exact_stdin_json_and_pending_exit(self):
        from utmail_tool.cli import command_outbound, parser
        args = parser().parse_args(["draft", "--operation-id", self.op,
                                   "--sender", session().mailbox, "--to", "recipient@example.org",
                                   "--subject", "fixture"])
        body = "  café\\n literal\r\n\n".encode()
        with (patch("utmail_tool.cli.load_or_refresh_session", return_value=session()),
              patch("utmail_tool.cli.OutboundClient", return_value=self.client),
              patch("utmail_tool.cli.Outbox", return_value=self.box),
              patch("sys.stdin", io.TextIOWrapper(io.BytesIO(body), encoding="utf-8")),
              patch("sys.stdout", new_callable=io.StringIO) as output):
            command_outbound(args)
        self.assertEqual(json.loads(output.getvalue())["data"]["state"], "draft")
        self.assertEqual(self.transport.row["Body"]["Content"].encode(), body)
        self.transport.row = None
        op = read_private_json(self.box._path(self.op))
        op["state"] = "send_pending"
        self.box._save(self.box._path(self.op), op)
        args = parser().parse_args(["verify", "--operation-id", self.op])
        with (patch("utmail_tool.cli.load_or_refresh_session", return_value=session()),
              patch("utmail_tool.cli.OutboundClient", return_value=self.client),
              patch("utmail_tool.cli.Outbox", return_value=self.box),
              patch("sys.stdout", new_callable=io.StringIO) as output,
              self.assertRaises(SystemExit) as caught):
            command_outbound(args)
        self.assertEqual(caught.exception.code, 8)
        self.assertEqual(json.loads(output.getvalue())["data"]["state"], "send_pending")

    def test_confirmation_cli_requires_explicit_approval_flag(self):
        from utmail_tool.cli import parser
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            parser().parse_args(["approve", "--operation-id", self.op, "--review-hash", "hash"])
        args = parser().parse_args(["approve", "--operation-id", self.op, "--review-hash", "hash", "--approve-send", "--no-concurrent-editing"])
        self.assertTrue(args.approve_send)


if __name__ == "__main__":
    unittest.main()
