# UTmail persistent OWA-session security contract

`utmail` is an unofficial, user-session-authenticated client with read-only scans and a separately approved outbound lane for a user-owned University of Toronto Outlook Web mailbox.

## Authentication boundary

- The helper does not register an Entra application and does not use Microsoft Graph.
- The recommended `login --persistent` flow asks `vimbrowser-cli` to open Outlook in the named `utmail-helper` context (configurable with `UTMAIL_VIMBROWSER_CONTEXT`). The mailbox owner completes Microsoft/U of T sign-in there when required.
- vimbrowser owns that isolated persistent context and stores its Microsoft/Outlook cookies, MSAL cache entries, and other browser state. These credentials have the same broad practical sensitivity as a signed-in Outlook browser and may permit actions far beyond this CLI.
- The helper additionally stores the currently selected OWA access token and rotating first-party SPA refresh token in `session.json` so ordinary renewals use direct HTTPS without opening a browser tab.
- Microsoft gives SPA refresh tokens an approximately 24-hour hard refresh window. Rotating the token does not make that window permanent. After the hard window ends, the helper opens a transient exact Outlook tab in the same named context so Outlook can use its signed-in Microsoft cookies to obtain a new authorization grant, then closes only that tab.
- Continued unattended renewal is best-effort, not literally indefinite. Microsoft or U of T can require human reauthentication after password changes, MFA/Conditional Access events, explicit revocation, inactivity, or policy limits.
- `login --from-vimbrowser` and `login --token-stdin` remain short-lived compatibility modes. They do not enable automatic renewal or copy vimbrowser cookies.
- Credentials are never accepted in argv, printed, logged, included in errors, or emitted as JSON.
- Automatic re-login (`autologin.py`, owner-approved Oct 13 2026) runs only when renewal of an existing persistent session reaches U of T weblogin, at most once per 30 minutes. It reads `UOFT_UTORID`/`UOFT_UTORID_PASSWORD` through `secrets run` over a pipe, delivers them to the exact helper tab only in a frame script on vimbrowser's stdin, submits the password at most once, and approves Duo only through `duo own-login`, which binds approval to a ticket this tool opened, the code shown on its own Duo page, the expected account, an allowed service, and this machine's public IP, under a daily cap and audit log. `UTMAIL_AUTOLOGIN=0` disables it.
- Oversized U of T SSO cookies: if a helper tab shows HTTP 400/"Header Field Too Long" on exactly `sts.ad.utoronto.ca` or `idpz.utorauth.utoronto.ca`, the helper deletes that host's cookies in its named context once per attempt, but only names no other domain uses there, through the exact helper tab on that host. It then reloads. Before automatic re-login it does the same for ADFS cookies past a size threshold. Cookie values are never requested or logged; Microsoft/Outlook cookies are never deleted.
- `session.json` is protected by a mode `0700` parent directory, is mode `0600`, and is replaced atomically under a process lock. The state is not separately encrypted at rest, so compromise of the owner's Unix account can expose it. vimbrowser is independently responsible for protecting its context storage.
- `utmail logout` deletes only the helper-owned access/refresh-token state. The vimbrowser context remains and may still be signed in; logout neither revokes Microsoft server-side sessions nor signs out vimbrowser.
- Legacy releases stored browser state in `~/.local/state/utmail/browser-profile/`. Version 0.4 no longer reads or manages that Playwright profile; remove it after migration so obsolete signed-in state is not retained.

## Renewal network boundary

- Direct renewal uses a form-encoded HTTPS POST only to the exact tenant path under `https://login.microsoftonline.com/`.
- The request is fixed to Outlook Web's first-party client ID, `grant_type=refresh_token`, and `https://outlook.office.com/.default`; there is no generic OAuth or endpoint escape hatch.
- Redirects are disabled, response size is bounded, credentials remain in the request body, and OAuth response bodies are never echoed in errors.
- When the approximately 24-hour SPA refresh window ends, the named vimbrowser context may load Microsoft, U of T SSO, and Outlook pages. Outlook itself performs background authentication and application requests. The renewal path does not attempt intentional mail mutation, but the stored browser session is not server-side read-only.
- Persistent credential discovery is restricted to the exact new tab ID returned by `open-context`, its exact current main-frame ID, the exact HTTPS Outlook host/path, Outlook's first-party application ID, and one unambiguous MSAL home account. Subprocess time and output are bounded, and credential-bearing frame output is never included in errors.

## Mailbox network boundary

- All existing scan mailbox API requests remain HTTPS GET requests using the unchanged `OwaClient`.
- The only allowed mailbox API origin and prefix are `https://outlook.cloud.microsoft/api/v2.0/`.
- Redirects are disabled. Pagination links must remain under the same exact origin and prefix.
- Only the separate `OutboundClient` implements two fixed POSTs: create a marked draft and send its exact ID with `If-Match`. The REST route is enabled after one owner-authorized live self-test established exact roundtrip and marked Sent verification. The independent browser send gate remains disabled. There is no PATCH, PUT, general DELETE, generic mutation command, or scan-to-send escalation.
- The completed `self-test` campaign is separately hardcoded to the owner's own inbox, fixed labelled contents, one sacrificial operation and one delivery operation. Its only DELETE path discards the still-exact owned sacrificial draft once and reconciles without retry; it cannot delete delivery/Inbox/Sent proof. The campaign journal is permanent and must not be reset.
- `If-Match` enforcement on send is **not established** and is not an atomic safety claim. Explicit `--no-concurrent-editing` acknowledgement is required and stored in each approval. Preflight checks all observed contents/version fields; concurrent editing/sending from another client is unsupported.
- Explicit inspected-message approval expires within 300 seconds; any observed draft version/content change, failed preflight, or reinspection consumes it. An operation's send intent is fsynced before POST and never retried, including on 401/429/5xx, timeout, interruption, or unresolved Sent verification.
- Exact operation-marker queries in Sent Items, non-draft state, sent timestamp and approved message equality are required for `sent`; HTTP 202 alone stays pending. Details and upstream limitations: [OUTBOUND.md](OUTBOUND.md).
- Request count, pagination, retries, response bytes, attachment bytes, and timeouts are bounded.

## Local boundary

- UTmail session/config directories are mode `0700`; structured credential files are mode `0600` and replaced atomically. vimbrowser context storage is outside UTmail's ownership and must be protected according to vimbrowser's security guidance.
- Downloads are regular files with mode `0600`, reject symlink directories, refuse overwrite without `--force`, and have a fixed size ceiling.
- Inbox/search summaries omit bodies. Explicit `show`/`thread` and opt-in outbound review/reconciliation retrieve message bodies. Their optional link extraction and compact-body processing are local transformations; extracted links, including decoded Outlook SafeLink destinations, are never fetched or followed.
- Outbound records and content claims contain sensitive mail, not credentials; mode 0600 files under a mode 0700 directory are atomically replaced, fsynced and globally locked. They persist after logout. Never delete/roll back these records to resolve a pending operation: this destroys local duplicate protection.
- Approval is an explicit operator assertion, not an independently authenticated human signature. Neither it nor local idempotency protects against malicious same-user processes, a lost/rolled-back ledger, another host, or sending in Outlook itself.
- This design does not protect against malware or another process already running as the mailbox owner's Unix user.
- The optional `utmail notify` poller uses the same GET-only `OwaClient` (Inbox list, Internet headers, attachment metadata only) and renewal path as scans; it never marks, moves, or deletes mail and never attempts interactive login. Its cursor/pending-event state (message IDs, timestamps, and for undelivered events the summary fields) is stored mode 0600 in `notify-state.json` beside the session, and events are published only to the local Exocortex socket.

## Support and revocation limits

The Outlook REST/OWA endpoints and first-party SPA auth behavior are private and unsupported for this use. Microsoft or U of T may change or block them without notice. Use only with the owner's mailbox and at human-scale request rates. Local logout removes helper credentials but is not server-side revocation; use Microsoft's account/session controls for revocation after suspected compromise.
