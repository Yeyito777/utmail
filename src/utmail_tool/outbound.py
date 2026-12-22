"""Opt-in outbound lane. Existing OwaClient/scan commands remain GET-only.

A durable intent is recorded *before* every POST. Neither POST is retried,
including after crashes, timeouts, HTTP errors, or an apparently remaining draft.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from .client import MAX_JSON_BYTES, OwaClient
from .errors import NetworkError, SessionRejectedError, UsageError
from .paths import state_dir
from .storage import atomic_write_json, exclusive_lock, read_private_json

PROPERTY = "String {cda805b4-3258-46bf-bd87-e51b4a97f6bb} Name UtmailOperationId"
EXPAND = "SingleValueExtendedProperties($filter=PropertyId eq '" + PROPERTY + "')"
EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}")
TTL_MAX = 300


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def address(value: str) -> str:
    if not isinstance(value, str) or not EMAIL.fullmatch(value) or len(value) > 254:
        raise UsageError("use a bare, valid ASCII email address (no display names)")
    return value


def message(sender: str, to: list[str], cc: list[str], bcc: list[str], subject: str, body: str) -> dict:
    if not to or len(to + cc + bcc) > 20:
        raise UsageError("require at least one To address and at most 20 total recipients")
    recipients = [address(x).casefold() for x in to + cc + bcc]
    if len(set(recipients)) != len(recipients):
        raise UsageError("duplicate recipients are not allowed")
    if not subject or len(subject) > 500 or any(ord(x) < 32 for x in subject):
        raise UsageError("subject must be 1..500 characters without control characters")
    if not body or max(len(body.encode("utf-8")), len(json.dumps(body).encode())) > 24000 or "\x00" in body:
        raise UsageError("body must be nonempty UTF-8, at most 24000 bytes, without NUL")
    return {"sender": address(sender), "to": to, "cc": cc, "bcc": bcc,
            "subject": subject, "body": body, "bodyType": "Text"}


def payload(review: dict, operation: str) -> dict:
    def person(email: str) -> dict:
        return {"EmailAddress": {"Address": email}}
    return {"From": person(review["sender"]),
            "ToRecipients": [person(x) for x in review["to"]],
            "CcRecipients": [person(x) for x in review["cc"]],
            "BccRecipients": [person(x) for x in review["bcc"]],
            "Subject": review["subject"],
            "Body": {"ContentType": "Text", "Content": review["body"]},
            "SingleValueExtendedProperties": [{"PropertyId": PROPERTY, "Value": operation}]}


class OutboundClient(OwaClient):
    """Only two hardcoded writes; no generic mutation CLI or automatic retries."""

    # Live create/review/send/marked-Sent validation completed 2026-09-11.
    # This verifies the route, NOT atomic If-Match enforcement. Approval requires
    # exclusive editing; cross-client edits after preflight remain unsupported.
    LIVE_SEND_VERIFIED = True

    def require_send_contract(self) -> None:
        if not self.LIVE_SEND_VERIFIED:
            raise UsageError("live send disabled: transport route has not been validated; no POST attempted")

    def _headers(self) -> dict[str, str]:
        # Never request a lossy HTML-to-text rendering for outbound review.
        return {**super()._headers(), "Prefer": 'IdType="ImmutableId"'}

    def _request(self, *args, **kwargs):
        try:
            return super()._request(*args, **kwargs)
        except NetworkError:
            raise NetworkError("Outlook outbound read failed; state retained, no mutation retry") from None

    def _post_once(self, path: str, data: dict, *, etag: str | None = None) -> dict:
        headers = {**self._headers(), "Content-Type": "application/json"}
        if etag:
            headers["If-Match"] = etag
        try:
            response = self.transport.post(self.validate_url(path), json=data, headers=headers,
                                           timeout=(10, 30), allow_redirects=False, stream=True)
            try:
                # Do not echo upstream error bodies (they may contain sensitive data).
                if response.status_code not in (200, 201, 202, 204):
                    raise NetworkError("Outlook write was not acknowledged; reconcile, never retry")
                content = bytearray()
                for chunk in response.iter_content(chunk_size=65536):
                    content.extend(chunk)
                    if len(content) > MAX_JSON_BYTES:
                        raise NetworkError("Outlook write response exceeded the safety limit; reconcile")
                if not content:
                    return {}
                result = json.loads(content)
                if not isinstance(result, dict):
                    raise TypeError
                return result
            finally:
                response.close()
        except (requests.RequestException, ValueError, TypeError):
            raise NetworkError("Outlook write outcome is ambiguous; reconcile, never retry") from None

    def create_draft(self, review: dict, operation: str) -> dict:
        return self._post_once("/api/v2.0/me/messages", payload(review, operation))

    def send_draft(self, message_id: str, etag: str) -> None:
        self.require_send_contract()
        self._post_once("/api/v2.0/me/messages/" + quote(message_id, safe="") + "/send", {}, etag=etag)

    def fetch(self, message_id: str) -> dict:
        return self.get_json("/api/v2.0/me/messages/" + quote(message_id, safe=""),
                             params={"$expand": EXPAND})

    def locate(self, operation: str, *, sent: bool = False) -> list[dict]:
        path = "/api/v2.0/me/" + ("mailfolders/sentitems/messages" if sent else "messages")
        return self.collect(path, params={
            "$filter": "SingleValueExtendedProperties/Any(ep: ep/PropertyId eq '" + PROPERTY
                       + "' and ep/Value eq '" + operation + "')",
            "$expand": EXPAND, "$top": 2}, limit=2)

    def no_attachments(self, message_id: str) -> bool:
        result = self.get_json("/api/v2.0/me/messages/" + quote(message_id, safe="") + "/attachments",
                               params={"$top": 1, "$select": "Id"})
        return result.get("value") == [] and not result.get("@odata.nextLink")

    def deleted_folder_id(self) -> str:
        value = self.get_json("/api/v2.0/me/mailfolders/deleteditems", params={"$select": "Id"})
        return str(value.get("Id") or "")

    def account(self) -> str:
        result = self.get_json("/api/v2.0/me", params={"$select": "EmailAddress"})
        return str(result.get("EmailAddress") or "")


def project(row: dict, operation: str) -> dict:
    try:
        if not any(x.get("PropertyId") == PROPERTY and x.get("Value") == operation
                   for x in row["SingleValueExtendedProperties"]):
            raise ValueError
        sender = address(row["From"]["EmailAddress"]["Address"])
        actual_sender = row.get("Sender", {}).get("EmailAddress", {}).get("Address", sender)
        if actual_sender.casefold() != sender.casefold():
            raise ValueError
        if row.get("HasAttachments") is not False or row.get("ReplyTo"):
            raise ValueError
        body = row["Body"]
        if body["ContentType"] != "Text":
            raise ValueError
        fields = [[address(x["EmailAddress"]["Address"]) for x in row[k]]
                  for k in ("ToRecipients", "CcRecipients", "BccRecipients")]
        return message(sender, *fields, row["Subject"], body["Content"])
    except (KeyError, TypeError, ValueError, AttributeError):
        raise UsageError("remote message is unsupported or its operation marker is missing; sending blocked") from None


class Outbox:
    def __init__(self, client: OutboundClient, *, directory: Path | None = None, clock=time.time):
        self.client = client
        self.directory = directory or state_dir() / "outbound"
        self.clock = clock

    def _path(self, operation: str) -> Path:
        try:
            if str(uuid.UUID(operation)) != operation:
                raise ValueError
        except (ValueError, AttributeError):
            raise UsageError("operation ID must be a canonical lowercase UUID") from None
        return self.directory / (operation + ".json")

    def _save(self, path: Path, value: dict) -> None:
        atomic_write_json(path, value)
        # Atomic rename alone is not power-loss durability. Persist directory metadata too.
        for directory in (path.parent, path.parent.parent):
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def _load(self, path: Path) -> dict:
        try:
            value = read_private_json(path)
        except FileNotFoundError:
            raise UsageError("unknown outbound operation ID") from None
        if (not isinstance(value, dict) or value.get("version") != 1
                or value.get("operationId") != path.stem
                or value.get("state") not in ("draft_pending", "draft", "inspected", "approved", "send_pending", "sent", "discard_pending", "discarded")
                or not isinstance(value.get("mailbox"), str)):
            raise UsageError("invalid outbound ledger record; preserve it and reconcile manually; no retry")
        if value.get("mailbox", "").casefold() != self.client.owa_session.mailbox.casefold():
            raise UsageError("operation belongs to a different authenticated mailbox")
        return value

    @staticmethod
    def summary(op: dict) -> dict:
        return {k: op[k] for k in ("operationId", "state", "draftId", "sentId", "reason") if k in op}

    def _account(self, sender: str) -> None:
        mailbox = self.client.owa_session.mailbox.casefold()
        if sender.casefold() != mailbox or self.client.account().casefold() != mailbox:
            raise UsageError("sender must exactly identify the authenticated mailbox; aliases/delegation are unsupported")

    def _identity(self, review: dict) -> str:
        canonical = {**review, "sender": review["sender"].casefold(),
                     **{key: sorted(x.casefold() for x in review[key]) for key in ("to", "cc", "bcc")}}
        return digest({"mailbox": self.client.owa_session.mailbox.casefold(), "message": canonical})

    def _claim(self, operation: str, identity: str) -> None:
        claim = self.directory / ("content-" + identity + ".json")
        if claim.exists() and read_private_json(claim).get("operationId") != operation:
            raise UsageError("identical message already has an operation; use its original ID, never recreate")
        self._save(claim, {"operationId": operation})

    def draft(self, operation: str, review: dict) -> dict:
        path = self._path(operation)
        review = message(review["sender"], review["to"], review["cc"], review["bcc"], review["subject"], review["body"])
        self._account(review["sender"])
        with exclusive_lock(self.directory / "outbound.lock"):
            identity = self._identity(review)
            if path.exists():
                op = self._load(path)
                if op["initialHash"] != identity:
                    raise UsageError("operation ID already bound to different content")
                return self.summary(op)
            self._claim(operation, identity)
            op = {"version": 1, "operationId": operation, "mailbox": self.client.owa_session.mailbox,
                  "initialHash": identity, "requested": review, "state": "draft_pending"}
            self._save(path, op)  # write-ahead intent, including crash before/during POST
            try:
                row = self.client.create_draft(review, operation)
                if not isinstance(row.get("Id"), str) or not row["Id"]:
                    raise NetworkError("draft creation acknowledgement had no ID")
                op.update(state="draft", draftId=row["Id"])
            except NetworkError:
                op["reason"] = "draft outcome unknown; use verify; creation will not be retried"
            self._save(path, op)
            return self.summary(op)

    def _review(self, op: dict) -> tuple[dict, str, str]:
        row = self.client.fetch(op["draftId"])
        review = project(row, op["operationId"])
        etag = row.get("@odata.etag")
        change = row.get("ChangeKey")
        if (row.get("Id") != op["draftId"] or row.get("IsDraft") is not True
                or not isinstance(etag, str) or not etag or not isinstance(change, str) or not change
                or not self.client.no_attachments(op["draftId"])):
            raise UsageError("expected a versioned, attachment-free remote draft; sending blocked")
        self._account(review["sender"])
        fingerprint = digest({"operationId": op["operationId"], "draftId": op["draftId"],
                              "etag": etag, "changeKey": change, "message": review})
        return review, fingerprint, etag

    def inspect(self, operation: str) -> dict:
        path = self._path(operation)
        with exclusive_lock(self.directory / "outbound.lock"):
            op = self._load(path)
            if op["state"] not in ("draft", "inspected", "approved"):
                raise UsageError("operation is not an inspectable draft; use verify")
            # Even a failed inspection consumes old approval.
            op.pop("approval", None)
            op.update(state="draft")
            self._save(path, op)
            review, fingerprint, etag = self._review(op)
            op.update(state="inspected", review=review, reviewHash=fingerprint, inspectedAt=self.clock())
            self._save(path, op)
            return {**self.summary(op), "reviewHash": fingerprint, "message": review,
                    "approvalMaxSeconds": TTL_MAX, "liveSendEnabled": self.client.LIVE_SEND_VERIFIED,
                    "etag": etag, "attachmentsVerifiedEmpty": True, "operationMarkerVerified": True,
                    "concurrencyPolicy": "no concurrent editing; If-Match enforcement is not guaranteed"}

    def approve(self, operation: str, review_hash: str, seconds: int, *, no_concurrent_editing: bool = False) -> dict:
        if not no_concurrent_editing:
            raise UsageError("approval requires an explicit no-concurrent-editing acknowledgement")
        if not 1 <= seconds <= TTL_MAX:
            raise UsageError("approval lifetime must be 1..300 seconds")
        path = self._path(operation)
        with exclusive_lock(self.directory / "outbound.lock"):
            op = self._load(path)
            if (op["state"] != "inspected" or op.get("reviewHash") != review_hash
                    or not 0 <= self.clock() - op.get("inspectedAt", 0) <= TTL_MAX):
                raise UsageError("approval requires the exact, recent inspect review hash")
            # Invalidate inspection before any network error or remote mutation.
            op["state"] = "draft"
            self._save(path, op)
            review, current, _ = self._review(op)
            if current != review_hash:
                raise UsageError("draft changed; inspect and obtain new explicit approval")
            if not 0 <= self.clock() - op["inspectedAt"] <= TTL_MAX:
                raise UsageError("inspection expired during preflight; inspect again")
            self._claim(operation, self._identity(review))
            op.update(state="approved", review=review,
                      approval={"confirmation": str(uuid.uuid4()), "hash": current,
                                "createdAt": self.clock(), "expiresAt": self.clock() + seconds,
                                "noConcurrentEditing": True})
            self._save(path, op)
            return {**self.summary(op), **op["approval"]}

    def send(self, operation: str, confirmation: str) -> dict:
        path = self._path(operation)
        with exclusive_lock(self.directory / "outbound.lock"):
            op = self._load(path)
            if op["state"] in ("send_pending", "sent"):
                return self.summary(op)  # no second POST, regardless of supplied token
            self.client.require_send_contract()
            if op["state"] != "approved":
                raise UsageError("send requires a fresh explicit approval; current state is not approved")
            approval = op.pop("approval", {})
            if (approval.get("noConcurrentEditing") is not True or confirmation != approval.get("confirmation")
                    or not approval.get("createdAt", float("inf")) <= self.clock() < approval.get("expiresAt", 0)):
                op["state"] = "draft"
                self._save(path, op)
                raise UsageError("missing, incorrect, or expired send confirmation; inspect again")
            op["state"] = "draft"  # consume approval even if preflight fails
            self._save(path, op)
            review, fingerprint, etag = self._review(op)
            if fingerprint != approval["hash"]:
                raise UsageError("draft changed; confirmation invalidated; inspect again")
            if not approval["createdAt"] <= self.clock() < approval["expiresAt"]:
                raise UsageError("confirmation expired during preflight; inspect again")
            op.update(state="send_pending", approvedMessage=review, attemptedAt=self.clock())
            self._save(path, op)  # irrevocable one-attempt barrier, before network call
            try:
                self.client.send_draft(op["draftId"], etag)
                op["reason"] = "send accepted; Sent state not yet verified"
            except NetworkError:
                op["reason"] = "send outcome unknown; verify only; automatic resend permanently blocked"
            self._save(path, op)
            return self._verify_locked(path, op)

    def verify(self, operation: str) -> dict:
        path = self._path(operation)
        with exclusive_lock(self.directory / "outbound.lock"):
            return self._verify_locked(path, self._load(path))

    def _verify_locked(self, path: Path, op: dict) -> dict:
        if op["state"] in ("sent", "discarded"):
            return self.summary(op)
        try:
            sent = self.client.locate(op["operationId"], sent=True)
            if sent:
                # Any Sent evidence permanently blocks sending, even conflicting evidence.
                op.update(state="send_pending")
                op.pop("approval", None)
            if len(sent) > 1:
                raise UsageError("multiple Sent matches; manual reconciliation required")
            if sent:
                row = sent[0]
                actual = project(row, op["operationId"])
                if (row.get("IsDraft") is not False or not row.get("SentDateTime") or not row.get("Id")
                        or actual != op.get("approvedMessage") or not self.client.no_attachments(row["Id"])):
                    raise UsageError("Sent match differs from approved message; manual reconciliation required")
                op.update(state="sent", sentId=row["Id"], verifiedAt=self.clock(),
                          reason="exact operation and approved content verified in Sent Items")
                op.pop("approval", None)
            elif op["state"] == "draft_pending":
                rows = self.client.locate(op["operationId"])
                if len(rows) != 1 or rows[0].get("IsDraft") is not True or not rows[0].get("Id"):
                    raise UsageError("draft outcome unresolved; no creation retry permitted")
                if project(rows[0], op["operationId"]) != op["requested"]:
                    raise UsageError("reconciled draft differs from requested content; manual review required")
                op.update(state="draft", draftId=rows[0]["Id"], reason="draft reconciled; inspect before approval")
            elif op["state"] == "discard_pending":
                remaining = self.client.locate(op["operationId"])
                if not remaining:
                    op.update(state="discarded", reason="owned test draft absent from mailbox and Sent marker queries", verifiedAt=self.clock())
                elif (len(remaining) == 1 and remaining[0].get("IsDraft") is True
                      and project(remaining[0], op["operationId"]) == op.get("requested")
                      and remaining[0].get("ParentFolderId")
                      and remaining[0].get("ParentFolderId") == self.client.deleted_folder_id()):
                    op.update(state="discarded", reason="exact owned test draft verified in Deleted Items, not Sent", verifiedAt=self.clock())
                else:
                    op["reason"] = "cleanup unresolved; marked item still exists outside confirmed Deleted Items; never retry deletion"
            elif op["state"] == "send_pending":
                op["reason"] = "not found in bounded Sent query; still pending, never resend"
        except (NetworkError, SessionRejectedError, UsageError):
            op["reason"] = "verification unresolved or conflicting; manual reconciliation required; no retry"
        self._save(path, op)
        return self.summary(op)
