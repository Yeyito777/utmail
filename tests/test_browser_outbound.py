"""Observed empty HTML + synthetic chips + mock browser transport; no live UI."""
from __future__ import annotations

import json
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import Mock, patch

from utmail_tool.browser_outbound import (
    BROWSER_SEND_VERIFIED,
    INSPECT_JS,
    inspect_compose,
)
from utmail_tool.errors import UsageError
from utmail_tool.vimbrowser import BrowserTab

FIXTURES = Path(__file__).parent / "fixtures"


class Witness(HTMLParser):
    """Test-only structural witness, not a browser/React execution emulator."""
    def __init__(self, html):
        super().__init__()
        self.stack = []
        self.wells = {}
        self.subjects = 0
        self.bodies = 0
        self.send_owners = 0
        self.from_fields = 0
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        label = attrs.get("aria-label")
        if tag == "div" and attrs.get("contenteditable") == "true" and label in ("To", "Cc", "Bcc"):
            self.wells[label] = []
        if tag == "span" and "_EType_RECIPIENT_ENTITY" in attrs.get("class", "").split():
            owner = next((a.get("aria-label") for _, a in reversed(self.stack)
                          if a.get("contenteditable") == "true"), None)
            if owner in self.wells:
                self.wells[owner].append(label)
        self.subjects += tag == "input" and label == "Subject"
        self.bodies += tag == "div" and label == "Message body" and attrs.get("role") == "textbox"
        self.send_owners += attrs.get("data-testid") == "ComposeSendButton"
        self.from_fields += label == "From"
        if tag not in ("input", "br", "img", "hr", "meta", "link"):
            self.stack.append((tag, attrs))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break


class BrowserOutboundTests(unittest.TestCase):
    def test_observed_empty_compose_before_and_after_bcc_reveal(self):
        for name, expected in (("outlook-empty-compose.html", {"To": [], "Cc": []}),
                               ("outlook-empty-compose-bcc.html", {"To": [], "Cc": [], "Bcc": []})):
            witness = Witness((FIXTURES / name).read_text())
            self.assertEqual(witness.wells, expected)
            self.assertEqual((witness.subjects, witness.bodies, witness.send_owners), (1, 1, 1))
            self.assertEqual(witness.from_fields, 0)

    def test_synthetic_exact_address_chips_are_owned_by_correct_wells(self):
        witness = Witness((FIXTURES / "outlook-synthetic-recipient-chips.html").read_text())
        self.assertEqual(witness.wells, {"To": ["to@example.org"], "Cc": ["cc@example.org"], "Bcc": ["bcc@example.org"]})
        self.assertEqual(witness.from_fields, 0)  # Do not invent a From contract.

    def test_probe_is_read_only_and_gates_are_separate(self):
        self.assertFalse(BROWSER_SEND_VERIFIED)
        for forbidden in (".click(", "dispatchEvent", "fetch(", "XMLHttpRequest", ".focus(", "localStorage", "cookie"):
            self.assertNotIn(forbidden, INSPECT_JS)
        self.assertIn("sender:null", INSPECT_JS)
        self.assertIn("draftIdentity:null", INSPECT_JS)

    def browser(self, context="utmail-helper", url="https://outlook.office.com/mail/"):
        browser = Mock()
        browser.tabs.return_value = (1, [BrowserTab(581, url, False, context)])
        browser._frame_id.return_value = "exact-main-frame"
        browser._frame_js.return_value = {"ok": True, "result": "fixture"}
        browser._js_object.return_value = {"state": "blocked", "sender": None, "draftIdentity": None}
        return browser

    def test_mock_exact_tab_frame_and_no_account_auth(self):
        browser = self.browser()
        with patch("subprocess.run", side_effect=AssertionError("live browser forbidden")):
            result = inspect_compose(581, browser=browser)
        browser._frame_js.assert_called_once_with(581, "exact-main-frame", INSPECT_JS)
        self.assertEqual(result["state"], "blocked")
        self.assertFalse(result["browserSendEnabled"])
        self.assertFalse(result["restFallbackAllowed"])
        self.assertTrue(result["inspectionOnly"])
        self.assertNotIn("confirmation", json.dumps(result))

    def test_wrong_context_or_origin_never_evaluates(self):
        for browser in (self.browser(context=None), self.browser(url="https://outlook.office.com.evil.example/mail/"),
                        self.browser(url="https://outlook.office.com/other")):
            with self.assertRaises(UsageError):
                inspect_compose(581, browser=browser)
            browser._frame_js.assert_not_called()

    def test_missing_exact_tab_is_not_replaced_by_active_tab(self):
        browser = self.browser()
        with self.assertRaises(UsageError):
            inspect_compose(582, browser=browser)
        browser._frame_js.assert_not_called()
