# Bounded outbound operations

## Do not execute examples as tests

Tool implementation approval is not authorization for any new email. `draft` is a real account mutation, not a preview. All automated tests use mock transport and controlled fixtures only, with no browser/auth prompts or live drafts/emails.

## Installed validated REST route

**Live REST sending is enabled in version 0.6.0** after one separately owner-authorized labelled self-email completed draft → inspect → approve → send → exact marked Sent verification. One sacrificial draft was also created and discarded. Both stages used durable fixed operation IDs; only one send POST occurred. Sent and received Inbox copies remain. The evidence stays on the owner's machine. The live-validation allowance is exhausted; do not send another test.

The browser-UI send route remains independently disabled, not an automatic fallback. REST `If-Match` enforcement was deliberately **not** claimed or tested: explicit `--no-concurrent-editing` acknowledgement is mandatory. The last exact version/content preflight is not atomic with a concurrent Outlook edit or the server. Do not edit or send the same draft elsewhere while the workflow is active.

## Interface

Use the established executable `helper-tools/utmail/utmail`. Every outbound result is full JSON (`schemaVersion: 1`), even without `--json`. Bodies are never compacted. These are command templates, not a batch script to run without review:

```text
utmail draft --operation-id UUID --sender ADDRESS --to ADDRESS [--to ADDRESS ...]
             [--cc ADDRESS ...] [--bcc ADDRESS ...] --subject SUBJECT < body.txt
utmail inspect --operation-id UUID
utmail approve --operation-id UUID --review-hash HASH --approve-send --no-concurrent-editing [--expires-in SECONDS]
utmail send --operation-id UUID --confirmation CONFIRMATION
utmail verify --operation-id UUID
```

1. Choose and retain one canonical lowercase UUID for the intended email. Use the same ID on every subsequent command, including after interruption. Do not generate a replacement to get around an error.
2. `draft` validates the authenticated account and exact sender; records durable creation intent and a duplicate-content claim; creates one plain-text draft with a private Outlook extended-property operation marker. Body stdin is exact UTF-8: spaces, CRLF, trailing newlines and literal backslashes are preserved, not stripped or interpreted. Maximum 24,000 UTF-8 bytes and 24,000 JSON-encoded bytes; subject 1–500 characters; at most 20 distinct bare ASCII recipients including Cc/Bcc. No attachments, HTML, aliases/delegation, reply-to, replies or bulk sending.
3. `inspect` fetches that exact remote draft, checks marker, version/ETag, sender account and empty attachments, and emits full sender, To/Cc/Bcc, subject and body plus `reviewHash`. It always invalidates old approval, even if the read fails. Human review must include Bcc and the full JSON-decoded body; the hash alone is not adequate review.
4. After **explicit owner authorization of those exact contents**, assert `--approve-send --no-concurrent-editing` with the exact review hash. The draft is read again; changes require another inspection. Inspection must be no older than 300 seconds. Approval defaults to 120 seconds and cannot exceed 300 seconds. The returned confirmation is bound to one operation, one version/content hash and one expiry, not blanket permission for a mailbox or recipient.
5. `send` consumes the confirmation before preflight. It reads the draft again, compares the complete review fingerprint and checks approval expiry again after network reads. A change (even a ChangeKey-only change), wrong/expired confirmation, failure or reinspection invalidates approval. Before the sole send POST, it durably records `send_pending`. It supplies `If-Match` and never retries the POST. It then performs read-only Sent reconciliation.
6. If pending, run only `verify` with the same ID. The marker query is bounded to two matches (enough to detect ambiguity), not subject/body fuzzy matching. Success requires exactly one marked item in Sent Items, `IsDraft=false`, a sent timestamp, no attachments and exact equality with the approved sender/recipients/subject/body. This verifies Sent storage, **not recipient delivery**.

No draft-update command is exposed. If a person edits the remote draft in Outlook, reinspection and new explicit approval are mandatory. Never edit or send the same draft concurrently in another client.

## States, exits, and idempotency

| State | Meaning | Allowed recovery |
| --- | --- | --- |
| `draft_pending` | Creation may have happened | `verify`; never recreate |
| `draft` | Known remote draft, not approved | `inspect` |
| `inspected` | Exact recent review available | Explicit `approve` |
| `approved` | One time-limited confirmation | `send`, or `inspect` to revoke |
| `send_pending` | Attempt recorded, or conflicting Sent evidence | `verify` only; no retry |
| `sent` | Exact Sent evidence was verified | Repeated commands return recorded outcome; never resend |

Pending JSON exits **8**, distinct from errors (2–7), and is never reported as sent. HTTP 202 alone is not sent. HTTP errors, timeout, connection loss, crash, delayed Sent visibility, duplicate marker matches, a remaining draft, or missing marker/content all fail closed. Even a crash immediately before the actual POST permanently reserves the attempt: this may strand an unsent message, deliberately favoring duplicate prevention. A repeated `send` on pending does no I/O; use `verify` to reconcile. Once sent, `verify` returns recorded proof, not a new claim that the item remains in Sent forever.

Private local records live in `${XDG_STATE_HOME:-~/.local/state}/utmail/outbound/`: one UUID JSON record, durable content-claim JSON records and a global flock. Files are 0600, directory 0700. Atomic replacements, file and directory fsync, and write-ahead intent protect restart/concurrent-call idempotency. Exact content is claimed across operations at creation and approval (email-address case and recipient order normalized only for deduplication, never for body review). There is no force/reset/retry escape hatch. Logout does not remove records. Keep them private and retain them; changing state roots, restoring stale backups, deleting records or another host defeats this local boundary. The helper cannot detect an equivalent email previously sent outside its ledger; check external history before starting.

Approval is an operator assertion, not a separately authenticated human signature. Another process running as the same Unix user can alter local state. Do not treat confirmations or ledger files as an adversarial security boundary.

## Browser alternative investigation

A working browser send route is **not implemented or enabled**. After separately authorized inspection of one empty compose (no typing, saving, upload or sending, then exact still-empty cleanup), To/Cc/Bcc, Subject, body and Send ownership were captured. From was absent and Show fields explicitly disabled; attachment/upload ownership and draft identity remained unverified. `browser-inspect --tab TAB --json` is installed as a strictly read-only diagnostic, not approval or sending. No guessed From, empty-attachment inference, or forced disabled control was installed.

## Upstream validation limitations

During implementation, read-only vimbrowser inspection of an existing `utmail-helper` Outlook tab confirmed a signed-in Outlook page and its New mail control. The initial inspection activated no controls; the later separately authorized empty-compose inspection is described above. No mailbox write requests were captured/replayed and no new auth prompt was opened. The helper continues to use its established direct OWA transport; no new browser-lane interface is required.

The initial implementation was fail-closed because live mutation testing was not authorized. The owner subsequently authorized one narrowly scoped self-test: the REST create/send adapter, preserved extended-property filtering, actual ETags/ChangeKeys, byte-exact Text body roundtrip, empty attachment enumeration, unchanged immutable draft→Sent ID, and exact Sent verification were observed successfully. This validated the usable REST route; it does not prove all Outlook variants or future behavior.

Server enforcement of `If-Match` on send remains **unverified**, and it must not be represented as atomic protection. No intentional stale-Etag send was attempted. Require no concurrent editing; version/body changes detected during preflight consume approval. Missing/changed response fields block approval or leave reconciliation pending. Do not weaken checks or retry an ambiguous operation to work around an upstream mismatch. A successful send can remain briefly pending until Sent indexing catches up; the actual self-test exercised this and resolved solely through read-only `verify`.

There is no standalone `astra` executable on PATH. The parent confirmed the daemon model is `gpt-6-astra` with `high` reasoning; that daemon availability is distinct from a standalone CLI. Tests use Python unittest and service inspection used vimbrowser-cli.

## Restricted completed self-test campaign

`utmail self-test {prepare,inspect,send,verify,discard,evidence} --operation-id UUID --role {sacrificial,delivery} [--owner-authorized --no-concurrent-editing] [--confirmation TOKEN] [--json]` is a strictly fixed-recipient/payload validation tool, not an arbitrary send escape hatch. Mutation commands require both acknowledgements. The sole delivery operation also requires ordinary exact approval first. A campaign ledger allows only one operation per role; only the sacrificial draft may be discarded, with durable `discard_pending` and read-only confirmation of absence/Deleted Items. Normal scan clients still have no DELETE. `self-test evidence` is read-only and can recheck exact Sent marker/contents and an Inbox copy by InternetMessageId. The campaign is **completed**: do not prepare new operations or attempt another test send; use evidence only.

## Read-only diagnosis

October 1, 2026 recovery maintenance: browser-backed renewal now honors the saved `vimbrowser-context:NAME` session source rather than always reopening the default context. This preserves an explicitly authorized fresh-context recovery without clearing the old browser's cookies. Legacy unnamed sources retain the configured default; context syntax and renewed-account identity validation remain enforced. Named-context/legacy regression tests added; all109 controlled tests passed. Normal inbox reading was independently verified after recovery; no additional send test was performed.

`utmail diagnose --json` preserves the existing saved-local-session plus `vimbrowser-cli protocol` behavior. Optional `utmail diagnose --tab TAB --json` instead consumes the browser lane's `vimbrowser-cli diagnose TAB --expected-origin https://outlook.office.com`, which separates independent `ipc.sock.health` daemon responsiveness from UI-queue metadata. UTmail invokes it once with an eight-second outer deadline; no fallback or retry is initiated by UTmail. Without `--tab`, the existing five-second protocol deadline is unchanged.

The optional `browserDiagnostics` object projects only fixed enums/booleans: `daemonSocket`, `uiQueue`, `rendererReadiness`, `targetExists`, `browserPresent`, `mainFrameValid`, `shellBuild`, `controlBackendBuild`, and `authenticationEvidence`. No raw URLs/origins, titles, mailbox addresses, build strings, exception text, stdout or stderr are forwarded. Build strings are summarized only as `unknown`, `unavailable`, or `reported_not_validated`; a reported build is not proof that its backend works. Missing/malformed/unknown-version responses, timeouts and nonzero exits remain unknown. Target-dependent evidence requires the exact requested tab ID and a responsive UI queue. `browserIpc` reflects the UI queue, never a daemon-only success.

Neither mode renews, opens tabs, prompts, reads page content or contacts Outlook. `authentication=expired` reports local token expiry, whereas `browserIpc=unknown` means transport health could not be established; these can coexist and must not be conflated. Browser `authenticationEvidence` is only the shared helper's allowlisted host-based observation, not proof of expired credentials. A locally current token is not proof of server acceptance. The original September 11 incident's root cause remains **unknown**; current observations do not establish historical cause.

The shared-diagnostics integration was initially installed/tested only against controlled subprocess fixtures while the parent/browser lane recovered the tab-restore cap; no live access occurred during that recovery. After the parent explicitly reported readiness and authorized the one self-test, the existing browser context and saved session were checked and used. This does not establish the original incident's historical cause.

## Installation and controlled tests

From the helper directory, the established local installation is:

```text
uv sync --locked
./utmail --help
uv run --locked python -m unittest discover -s tests -v
```

The wrapper uses only its own `.venv`, and `exo-manifest.json` retains the UTmail display. No daemon/browser restart, commit or push is required. Tests include mocked create/send timeouts, all retry-class HTTP failures, crash-before-POST, concurrency, duplicate operation/content claims, changed drafts, confirmation/inspection expiry, exact stdin, hidden attachments, pending exit status and late/conflicting Sent evidence. Existing GET-only scan tests remain in the full suite.
