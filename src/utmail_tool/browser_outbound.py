"""Read-only compose inspection. Browser sending is independently fail-closed.

Selectors here are observed on the authorized EMPTY compose, plus the parent's
previously observed resolved-recipient chip contract. No send/fill/close code.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from .errors import UsageError
from .paths import vimbrowser_context
from .vimbrowser import VimbrowserDelegate

BROWSER_SEND_VERIFIED = False

INSPECT_JS = r"""
(() => {
  const allowed = ['https://outlook.office.com', 'https://outlook.cloud.microsoft'];
  if (!allowed.includes(location.origin) || !/^\/mail(?:\/|$)/.test(location.pathname))
    return JSON.stringify({state:'blocked', reason:'unexpected-origin'});
  const bodies = [...document.querySelectorAll('div[role="textbox"][aria-label="Message body"]')];
  if (bodies.length !== 1 || !bodies[0].getClientRects().length)
    return JSON.stringify({state:'blocked', reason:'require-one-visible-compose', composeCount:bodies.length});
  const body = bodies[0];
  let root = body;
  while (root && !root.querySelector('input[aria-label="Subject"]')) root = root.parentElement;
  if (!root || root.querySelectorAll('div[aria-label="Message body"]').length !== 1 ||
      root.querySelectorAll('input[aria-label="Subject"]').length !== 1 ||
      root.querySelectorAll('[data-testid="ComposeSendButton"] button[aria-label="Send"]').length !== 1)
    return JSON.stringify({state:'blocked', reason:'ambiguous-compose-ownership'});
  const recipients = {};
  for (const label of ['To','Cc','Bcc']) {
    const wells = [...root.querySelectorAll('div[contenteditable="true"]')]
      .filter(e => e.getAttribute('aria-label') === label);
    if (wells.length !== 1 || !wells[0].getClientRects().length) {
      recipients[label] = {state:'unobserved-or-collapsed'};
      continue;
    }
    const well = wells[0], clone = well.cloneNode(true);
    const chips = [...well.querySelectorAll('span._EType_RECIPIENT_ENTITY')];
    clone.querySelectorAll('span._EType_RECIPIENT_ENTITY').forEach(e => e.remove());
    recipients[label] = {state:'observed', addresses:chips.map(e=>e.getAttribute('aria-label')),
                        unresolvedText:clone.textContent};
  }
  return JSON.stringify({state:'blocked', reason:'sender-attachment-and-identity-contract-unverified',
    origin:location.origin, recipients, subject:root.querySelector('input[aria-label="Subject"]').value,
    bodyHtml:body.innerHTML, bodyText:body.innerText,
    sender:null, senderState:'unverified-do-not-infer-from-account',
    attachmentState:'unverified-do-not-infer-empty-from-absent-controls',
    draftIdentity:null,
    showFieldsDisabled:document.querySelector('button[aria-label="Show fields"]')?.getAttribute('aria-disabled') || null});
})()
""".strip()


def inspect_compose(tab_id: int, *, browser: VimbrowserDelegate | None = None) -> dict:
    if isinstance(tab_id, bool) or tab_id <= 0:
        raise UsageError("require an exact positive browser tab ID")
    browser = browser or VimbrowserDelegate()
    _, tabs = browser.tabs()
    matches = [tab for tab in tabs if tab.id == tab_id and tab.context == vimbrowser_context()]
    if len(matches) != 1:
        raise UsageError("exact tab must belong to the configured utmail-helper context")
    parsed = urlsplit(matches[0].url)
    if (parsed.scheme != "https" or parsed.hostname not in ("outlook.office.com", "outlook.cloud.microsoft")
            or parsed.port is not None or parsed.username or parsed.password
            or not (parsed.path == "/mail" or parsed.path.startswith("/mail/"))):
        raise UsageError("exact tab is not an allowed Outlook mail document")
    frame = browser._frame_id(tab_id)
    result = browser._js_object(browser._frame_js(tab_id, frame, INSPECT_JS))
    return {**result, "tabId": tab_id, "frameId": frame,
            "browserSendEnabled": BROWSER_SEND_VERIFIED,
            "restFallbackAllowed": False, "inspectionOnly": True}
