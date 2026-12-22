from __future__ import annotations

import tempfile
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import requests
from helpers import session
from test_client import FakeResponse
from test_outbound import Transport
from utmail_tool.errors import UsageError
from utmail_tool.selftest import SELF_ADDRESS, SelfTestClient, SelfTestOutbox


class SelfTransport(Transport):
    def __init__(self):
        super().__init__()
        self.deletes = []
        self.delete_timeout = False

    def get(self, url, **kwargs):
        if url.endswith("/me"):
            return FakeResponse(200, {"EmailAddress": SELF_ADDRESS})
        if url.endswith("/mailfolders/deleteditems"):
            return FakeResponse(200, {"Id": "deleted-folder"})
        if "/mailfolders/inbox/messages" in url:
            return FakeResponse(200, {"value": [{**row, "Id": "received-id", "ReceivedDateTime": "fixture-time"}
                                               for row in self.sent]})
        return super().get(url, **kwargs)

    def delete(self, url, **kwargs):
        self.deletes.append((url, kwargs))
        if self.delete_timeout:
            raise requests.Timeout
        self.row["ParentFolderId"] = "deleted-folder"
        return FakeResponse(204, b"")


class SelfTestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        guard = patch("requests.Session", side_effect=AssertionError("LIVE NETWORK FORBIDDEN"))
        guard.start()
        self.addCleanup(guard.stop)
        self.transport = SelfTransport()
        self.directory = Path(self.tmp.name) / "outbox"
        self.session = replace(session(), mailbox=SELF_ADDRESS)

    def box(self, role="delivery", operation=None):
        operation = operation or str(uuid.uuid4())
        client = SelfTestClient(self.session, operation=operation, role=role, transport=self.transport)
        return SelfTestOutbox(client, directory=self.directory), operation

    def ready(self, box, operation):
        box.prepare(operation)
        view = box.inspect(operation)
        return box.approve(operation, view["reviewHash"], 120, no_concurrent_editing=True)["confirmation"]

    def test_wrong_sender_is_blocked_before_transport(self):
        with self.assertRaises(UsageError):
            SelfTestClient(session(), operation=str(uuid.uuid4()), role="delivery", transport=self.transport)
        self.assertEqual(self.transport.posts, [])

    def test_only_one_operation_per_campaign_role(self):
        box, op = self.box()
        box.prepare(op)
        box.prepare(op)
        other, other_op = self.box()
        with self.assertRaises(UsageError):
            other.prepare(other_op)
        self.assertEqual(len(self.transport.posts), 1)

    def test_fixed_self_recipient_cc_bcc_and_label(self):
        box, op = self.box()
        box.prepare(op)
        p = self.transport.posts[0][1]["json"]
        self.assertEqual(p["ToRecipients"], [{"EmailAddress": {"Address": SELF_ADDRESS}}])
        self.assertEqual(p["CcRecipients"], [])
        self.assertEqual(p["BccRecipients"], [])
        self.assertTrue(p["Subject"].startswith("[UTMAIL CONTROLLED SELF-TEST]"))
        self.assertIn(op, p["Subject"])

    def test_sacrificial_cleanup_is_one_exact_delete_verified_in_deleted(self):
        box, op = self.box("sacrificial")
        box.prepare(op)
        self.assertEqual(box.discard(op)["state"], "discarded")
        box.discard(op)
        self.assertEqual(len(self.transport.deletes), 1)
        self.assertFalse(self.transport.deletes[0][1]["allow_redirects"])

    def test_cleanup_timeout_is_not_retried(self):
        box, op = self.box("sacrificial")
        box.prepare(op)
        self.transport.delete_timeout = True
        self.assertEqual(box.discard(op)["state"], "discard_pending")
        box.discard(op)
        box.verify(op)
        self.assertEqual(len(self.transport.deletes), 1)

    def test_changed_sacrificial_is_left_untouched(self):
        box, op = self.box("sacrificial")
        box.prepare(op)
        self.transport.row["Subject"] = "Owner edited"
        with self.assertRaises(UsageError):
            box.discard(op)
        self.assertEqual(self.transport.deletes, [])

    def test_delivery_cleanup_and_sacrificial_send_are_forbidden(self):
        box, op = self.box()
        box.prepare(op)
        with self.assertRaises(UsageError):
            box.discard(op)
        sacrificial, sid = self.box("sacrificial")
        token = self.ready(sacrificial, sid)
        with self.assertRaises(UsageError):
            sacrificial.send(sid, token)
        self.assertFalse(any(url.endswith("/send") for url, _ in self.transport.posts))

    def test_one_delivery_and_no_resend_after_timeout(self):
        box, op = self.box()
        confirmation = self.ready(box, op)
        self.transport.send_timeout = True
        self.assertEqual(box.send(op, confirmation)["state"], "sent")
        box.send(op, confirmation)
        box.verify(op)
        self.assertEqual(sum(url.endswith("/send") for url, _ in self.transport.posts), 1)

    def test_changed_recipient_blocked_before_send(self):
        box, op = self.box()
        confirmation = self.ready(box, op)
        self.transport.row["ToRecipients"][0]["EmailAddress"]["Address"] = "other@example.org"
        with self.assertRaises(UsageError):
            box.send(op, confirmation)
        self.assertFalse(any(url.endswith("/send") for url, _ in self.transport.posts))

    def test_approval_requires_no_concurrent_editing_ack(self):
        box, op = self.box()
        box.prepare(op)
        view = box.inspect(op)
        with self.assertRaisesRegex(UsageError, "no-concurrent-editing"):
            box.approve(op, view["reviewHash"], 120)

    def test_sent_and_inbox_evidence_are_read_only(self):
        box, op = self.box()
        confirmation = self.ready(box, op)
        box.send(op, confirmation)
        self.transport.sent[0]["InternetMessageId"] = "<controlled@example.org>"
        before = len(self.transport.posts)
        result = box.evidence(op)
        self.assertEqual(result["sentMarkerMatches"], 1)
        self.assertEqual(result["receivedId"], "received-id")
        self.assertEqual(result["inboxMatches"], 1)
        self.assertEqual(len(self.transport.posts), before)
        self.assertEqual(self.transport.deletes, [])

    def test_unknown_send_prevents_replacement_test_operation(self):
        box, op = self.box()
        confirmation = self.ready(box, op)
        self.transport.deliver = False
        self.transport.send_timeout = True
        self.assertEqual(box.send(op, confirmation)["state"], "send_pending")
        box.send(op, confirmation)
        other, other_op = self.box()
        with self.assertRaises(UsageError):
            other.prepare(other_op)
        self.assertEqual(sum(url.endswith("/send") for url, _ in self.transport.posts), 1)

    def test_sacrificial_evidence_does_not_repeat_cleanup(self):
        box, op = self.box("sacrificial")
        box.prepare(op)
        box.discard(op)
        result = box.evidence(op)
        self.assertEqual(result["sentMarkerMatches"], 0)
        self.assertEqual(len(self.transport.deletes), 1)

    def test_cli_has_no_recipient_or_payload_override(self):
        from utmail_tool.cli import command_self_test, parser
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            parser().parse_args(["self-test", "prepare", "--operation-id", str(uuid.uuid4()),
                                 "--role", "delivery", "--to", "other@example.org"])
        args = parser().parse_args(["self-test", "prepare", "--operation-id", str(uuid.uuid4()), "--role", "delivery"])
        with patch("utmail_tool.cli.load_or_refresh_session", side_effect=AssertionError("AUTH FORBIDDEN")), self.assertRaises(UsageError):
            command_self_test(args)
