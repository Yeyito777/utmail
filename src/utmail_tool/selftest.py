"""Owner-authorized single-recipient live-validation campaign.

No caller-provided payload/recipient; at most one sacrificial and one delivery
operation can be reserved. A send intent is irreversible, even on timeout.
"""
from __future__ import annotations

import os
from urllib.parse import quote

import requests

from .errors import NetworkError, UsageError
from .outbound import OutboundClient, Outbox, message, project
from .storage import exclusive_lock, read_private_json

# The one mailbox the campaign may use, set in config/local.env.
SELF_ADDRESS = os.environ.get("UTMAIL_SELF_ADDRESS", "owner@example.org").casefold()
CAMPAIGN = "owner-approved-utmail-validation-2026-09-11"


def self_message(operation: str, role: str) -> dict:
    if role not in ("sacrificial", "delivery"):
        raise UsageError("self-test role must be sacrificial or delivery")
    return message(SELF_ADDRESS, [SELF_ADDRESS], [], [],
                   f"[UTMAIL CONTROLLED SELF-TEST] {role} {operation}",
                   "Owner-authorized UTmail tooling validation.\n"
                   "This clearly labelled test is addressed only to my own UofT inbox.\n"
                   "No action is needed. This is only a test.\n"
                   f"Validation operation: {operation}\n")


class SelfTestClient(OutboundClient):
    """An explicitly scoped validation route, not a general capability bypass."""
    def __init__(self, session, *, operation: str, role: str, **kwargs):
        if session.mailbox.casefold() != SELF_ADDRESS:
            raise UsageError("self-test requires the explicitly authorized own UofT mailbox")
        self.operation = operation
        self.role = role
        self.expected = self_message(operation, role)
        super().__init__(session, **kwargs)

    def require_send_contract(self) -> None:
        if self.role != "delivery":
            raise UsageError("sacrificial validation draft must never be sent")

    def send_draft(self, message_id: str, etag: str) -> None:
        self.require_send_contract()
        row = self.fetch(message_id)
        if (project(row, self.operation) != self.expected or row.get("IsDraft") is not True
                or row.get("@odata.etag") != etag or not self.no_attachments(message_id)):
            raise UsageError("self-test changed: sender/recipient/payload/version must exactly match the fixed plan")
        self._post_once("/api/v2.0/me/messages/" + quote(message_id, safe="") + "/send", {}, etag=etag)

    def discard_once(self, message_id: str, etag: str) -> None:
        if self.role != "sacrificial":
            raise UsageError("cleanup is restricted to the exact sacrificial test draft")
        try:
            response = self.transport.delete(
                self.validate_url("/api/v2.0/me/messages/" + quote(message_id, safe="")),
                headers={**self._headers(), "If-Match": etag}, timeout=(10, 30),
                allow_redirects=False, stream=True)
            try:
                if response.status_code != 204:
                    raise NetworkError("test-draft cleanup outcome unresolved; never retry deletion")
            finally:
                response.close()
        except requests.RequestException:
            raise NetworkError("test-draft cleanup outcome ambiguous; verify only") from None


class SelfTestOutbox(Outbox):
    def _plan_path(self):
        return self.directory / (CAMPAIGN + ".json")

    def _plan(self) -> dict:
        try:
            value = read_private_json(self._plan_path())
        except FileNotFoundError:
            return {"campaign": CAMPAIGN, "recipient": SELF_ADDRESS}
        if (not isinstance(value, dict) or value.get("campaign") != CAMPAIGN
                or value.get("recipient") != SELF_ADDRESS):
            raise UsageError("invalid validation campaign ledger; no mutation allowed")
        return value

    def _assert_reserved(self, operation: str) -> dict:
        plan = self._plan()
        if plan.get(self.client.role) != operation:
            raise UsageError("operation is not the one reserved for this validation role")
        return plan

    def prepare(self, operation: str) -> dict:
        self._path(operation)
        with exclusive_lock(self.directory / "outbound.lock"):
            plan = self._plan()
            reserved = plan.get(self.client.role)
            if reserved is not None and reserved != operation:
                raise UsageError("this validation role already has an operation; no additional test drafts permitted")
            plan[self.client.role] = operation
            self._save(self._plan_path(), plan)
        return self.draft(operation, self.client.expected)

    def send(self, operation: str, confirmation: str) -> dict:
        path = self._path(operation)
        with exclusive_lock(self.directory / "outbound.lock"):
            plan = self._assert_reserved(operation)
            self.client.require_send_contract()
            op = self._load(path)
            if op.get("requested") != self.client.expected or op.get("review") != self.client.expected:
                raise UsageError("self-test sender, sole recipient and message must exactly match the fixed reviewed plan")
            if plan.get("sendOperationId") not in (None, operation):
                raise UsageError("the sole allowed validation send is already reserved; STOP SENDS")
            # Reserve globally before base send. A failed approval can be renewed
            # only on this same operation; the normal send_pending barrier remains.
            plan["sendOperationId"] = operation
            self._save(self._plan_path(), plan)
        return super().send(operation, confirmation)

    def evidence(self, operation: str) -> dict:
        with exclusive_lock(self.directory / "outbound.lock"):
            self._assert_reserved(operation)
            op = self._load(self._path(operation))
            result = self.summary(op)
            sent = self.client.locate(operation, sent=True)
            result["sentMarkerMatches"] = len(sent)
            if op["state"] == "discarded":
                result["mailboxMarkerMatches"] = len(self.client.locate(operation))
                return result
            if op["state"] != "sent" or len(sent) != 1:
                return {**result, "proof": "unresolved; no sending permitted"}
            row = sent[0]
            if project(row, operation) != self.client.expected or row.get("IsDraft") is not False:
                raise UsageError("fresh Sent evidence differs from the fixed self-test; do not send again")
            result.update(proof="exact marked message in Sent", sentAt=row.get("SentDateTime"),
                          etag=row.get("@odata.etag"), changeKey=row.get("ChangeKey"),
                          bodyType=row["Body"]["ContentType"], hasAttachments=row.get("HasAttachments"),
                          internetMessageId=row.get("InternetMessageId"))
            internet_id = row.get("InternetMessageId")
            if isinstance(internet_id, str) and internet_id:
                inbox = self.client.collect("/api/v2.0/me/mailfolders/inbox/messages", params={
                    "$filter": "InternetMessageId eq '" + internet_id.replace("'", "''") + "'",
                    "$select": "Id,From,ToRecipients,CcRecipients,BccRecipients,Subject,ReceivedDateTime,IsDraft",
                    "$top": 2}, limit=2)
                def exact_headers(item):
                    try:
                        return (item["From"]["EmailAddress"]["Address"].casefold() == SELF_ADDRESS
                                and [x["EmailAddress"]["Address"].casefold() for x in item["ToRecipients"]] == [SELF_ADDRESS]
                                and not item["CcRecipients"] and not item["BccRecipients"]
                                and item["Subject"] == self.client.expected["subject"] and item["IsDraft"] is False)
                    except (KeyError, TypeError, AttributeError):
                        return False
                result["inboxMatches"] = len(inbox)
                if len(inbox) == 1 and exact_headers(inbox[0]):
                    result.update(receivedId=inbox[0]["Id"], receivedAt=inbox[0].get("ReceivedDateTime"),
                                  inboxProof="same InternetMessageId and exact self-test sender/recipients/subject; left untouched")
            return result

    def discard(self, operation: str) -> dict:
        path = self._path(operation)
        with exclusive_lock(self.directory / "outbound.lock"):
            self._assert_reserved(operation)
            if self.client.role != "sacrificial":
                raise UsageError("only sacrificial draft cleanup is authorized; leave delivery and Sent proof intact")
            op = self._load(path)
            if op["state"] in ("discard_pending", "discarded"):
                return self.summary(op)
            if op["state"] not in ("draft", "inspected"):
                raise UsageError("cleanup requires the owned unsent, unapproved sacrificial draft")
            review, _, etag = self._review(op)
            if review != self.client.expected:
                raise UsageError("sacrificial draft was edited; leave it untouched")
            op.update(state="discard_pending", reason="exact sacrificial-draft discard intent recorded")
            self._save(path, op)
            try:
                self.client.discard_once(op["draftId"], etag)
            except NetworkError:
                op["reason"] = "cleanup outcome ambiguous; verify only, never delete again"
            self._save(path, op)
            return self._verify_locked(path, op)
