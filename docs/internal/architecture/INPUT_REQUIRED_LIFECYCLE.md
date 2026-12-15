# Neutral `INPUT_REQUIRED` lifecycle

This document defines one universal nonterminal transfer condition for work that
cannot continue until a user supplies transient input. Its reasons include
`AUTH_REQUIRED`. A generic browser interaction consumes that contract; it does not
change the transfer-state model.

`INPUT_REQUIRED` is not a provider state, executor state, retry state, failure,
cancellation, or pause. The transfer remains the same logical DownloadPulse
transfer: its top-level ID, accepted requests, artifacts, destination ownership,
and applicable attempt history remain intact while progress is suspended.
Authentication refusal is translated to this neutral contract at an integration
boundary. The universal engine and browser do not branch on native authentication
codes.

## Challenge contract

A current challenge identifies what input is needed without containing the input
itself. The durable record contains only:

- `transfer_id`
- `challenge_id`
- `generation`
- `reason`
- `origin`
- `integration_id`
- `operation_id`
- `request_id`
- `artifact_id`
- `methods`
- `created_at`
- `updated_at`

`challenge_id` plus `generation` identifies the currently authorized response.
Replacing a rejected challenge creates a new identity/generation; a delayed
response to an older challenge is rejected. Native provider or executor IDs are
not used as the authorization token.

`origin` tells the engine which operation is eligible to continue. `methods` is
descriptor metadata only. Each method lists the exact allowed fields and whether
each field is required.

The current contract defines exactly two methods:

| Method | Fields |
| --- | --- |
| `username_password` | `username` required; `password` required |
| `username_private_key` | `username` required; `private_key` required; `passphrase` optional |

A passphrase is **not** an authentication method. It is an optional sensitive
field belonging to `username_private_key`, so an unencrypted private key is valid
without one.

### Credential recipient (AUDIT-1.0.16 R2-1)

The public descriptor (`input_required.public_challenge`) also carries
`recipient` and `binding`. Both are derived on each read and never stored.

`recipient` is the server an answer is used to sign in to. DownloadPulse
receives the answer and uses it there. `challenge_recipient` reads the recipient
from the challenge's bound authentication target:

- the challenge's own `authority`, if it has one;
- otherwise the address its subject resolves to now:
  - for `executor`, the artifact's selected candidate;
  - for `evidence`, the operation's resolved candidate;
  - for `provider`, the request's resolvable.

That address is reduced to a bare safe origin by `safe_route_endpoint`, with no
path, query, fragment, userinfo or signed material. A redirect, re-resolution
or replacement challenge therefore names the target current at that moment.
When no target can be established, `recipient` is `""`.

`binding` (`challenge_binding`) is a digest of everything a decision is about:
id, generation, recipient, reason, methods and fields, and the server-identity
fingerprint. A client echoes the binding of the presentation the person
decided on. `submit_input` accepts the answer only while that binding is still
the question's current one (`InputChallengeChanged`). This holds even when the
id and generation are unchanged, for example when a recipient derived from a
subject has moved. The browser route requires a binding. The app's route sends
one whenever its modal shows the question. The binding is checked up to
acceptance. Once an answer is accepted, the broker holds it by challenge id,
with the demand it was authorized against and the recipient it was accepted
for (`challenge_recipient` at `submit_input`, when one was established). The
authentication scope is derived again when the answer is consumed.

**Recipient checked at consumption** (AUDIT-1.0.16 R2-2, operator decision
D-R1). The one consumer, `_take_input`, names the recipient it is about to
deliver the answer to: `safe_route_endpoint` of the challenge's `authority`,
or else of the address that continuation is about to use. The broker's `take`
compares it with the recipient retained with the answer. An answer accepted for
one recipient and about to be delivered to another is destroyed unused
(`SubmittedInput.discard`), never delivered, and the question stays current, to
be answered again for its present recipient. So a same-id, same-generation
recipient change between acceptance and consumption can no longer carry an
answer to a server the person was not shown. An answer accepted with no
recipient established (confirming a server's identity, or an engine-internal
answer) is taken as before.

Credentials (every method but `server_identity`) are accepted only for a
question whose recipient can be established (`InputRecipientUnknown`). The
application's input command enforces this; it is the one way a person's answer
reaches the engine, from the app or from a browser. Engine-internal callers
answer without this check, as before.

Confirming a server's identity hands over no credential. It needs no recipient
and is asked and answered as before, in the app and in the extension. Neither
shows the credential disclosure for it. The credential presentations, in the
app's dialog and in the extension's window:

- name the affected download and the recipient;
- say that DownloadPulse uses what is entered there to authenticate with that
  server, and that the person enters that server's credentials, not their
  DownloadPulse account's;
- show no fields when the recipient is unknown.

## Generic browser interaction

The browser observes canonical transfer presentation. When a transfer presents
`INPUT_REQUIRED` with reason `AUTH_REQUIRED`, it opens the shared generic
**Authentication Required** interaction. The browser does not infer authentication
requirements from URL schemes, hostnames, transfer sources, provider IDs,
executor IDs, filenames, native errors, or protocol parsing.

The backend challenge is authoritative:

- `username_password` supplies Username + Password.
- `username_private_key` supplies Username + private-key material and an optional
  Passphrase.
- `Select Keyfile` exists only when the current challenge advertises
  `username_private_key`.
- If both methods are advertised, the interaction begins in password mode.
- Selecting a locally accepted key switches Password to Passphrase; the key
  control itself is the method switch, so no protocol-specific tabs or selectors
  are required.

`Select Keyfile` invokes the browser-native file picker. The browser reads the
chosen file and keeps the resulting key material only in the current modal
session. Basic local ingestion rejects unreadable, empty, oversized, or
structurally unrecognized private-key material before any remote authentication
submission. Local acceptance does not claim that the remote side will accept the
key, that it belongs to the username, or that a passphrase is correct.

A locally accepted key gives the control a green, textual **Key supplied** state.
Green means only that private-key material was supplied to DownloadPulse for this
attempt. It does **not** mean authenticated, authorized, verified, or remotely
accepted. Clicking the selected-key control reopens the native picker so the key
can be replaced. A failed replacement does not silently replace a previously
accepted key.

## Submission and success semantics

`Continue` submits the selected canonical method against the same logical
transfer and the current challenge identity. The modal remains visible and busy
while the authentication attempt is pending; duplicate Continue submissions and
key replacement are disabled during that interval. An HTTP success response only
acknowledges submission and does not close the modal.

The browser closes the modal when backend presentation confirms that the current
`AUTH_REQUIRED` challenge has been resolved and the same logical transfer has
left `INPUT_REQUIRED`. Active downloading is **not** required. The transfer may
legitimately remain queued, paused, globally paused, ready, or waiting for
capacity after authentication succeeds.

If the backend regenerates the challenge after rejected credentials, the modal
stays open, adopts the new challenge identity, re-renders the advertised methods,
and never resubmits against the stale identity. Username/password/key/passphrase
values that remain valid for the new challenge stay available only in the current
browser session so the operator can correct the rejected input. If key auth is
removed by the new challenge, selected-key and passphrase state is cleared.

Local key-ingestion failure and remote authentication rejection are deliberately
different classes. A local key failure creates no remote request. A remote
rejection produces a sanitized inline authentication failure and permits another
Continue without closing/reopening the dialog or creating a replacement transfer.

## Cancellation and multiple challenges

Cancel resolves the canonical pending interaction through the existing transfer
cancel lifecycle; it is not a frontend-only hide operation. Escape and overlay
dismissal use that same canonical cancellation path when dismissal is allowed.
During an in-flight submission those dismissal paths are disabled, preventing a
hidden unresolved challenge.

Only one secret-bearing authentication dialog is shown at a time. Simultaneous
`AUTH_REQUIRED` transfers are presented through a deterministic queue. Challenge
identity and transient values remain bound to their transfer, and closing or
cancelling one interaction cannot resolve or populate another.

## Sensitive input boundary

The submitted bundle is transient sensitive input. That classification covers
all of `username`, `password`, `private_key`, and `passphrase`; a username is not
made durable merely because it may be less secret than the other fields.

Submitted values are accepted only for the current transfer/challenge and the
selected advertised method. Undeclared fields, missing required fields, stale
challenge identities, duplicate pending submissions, and cross-transfer use are
rejected before an integration receives the bundle.

The transient backend broker is process-local and bounded. An accepted bundle is
consumed once for the authorized continuation, discarded after use or expiry, and
cleared on challenge invalidation. Provider continuation reacquires normal
resolution capacity before taking the bundle; executor continuation checks normal
execution capacity before taking it. A credential response therefore does not
bypass ordinary concurrency policy.

The browser likewise implements no credential cache, `remember me`, saved
credential profile, or persistent key state. Username/password/key/passphrase are
not written to localStorage, sessionStorage, IndexedDB, cookies, settings,
telemetry, URLs/history, or browser console output. Reloading the page discards
all browser-side secret material.

Credential values must never be written to transfer/request serialization,
resolution or execution attempts, transfer outcomes, controls, application or
activity events, notifications, diagnostics, tracebacks, provenance, settings,
the integration runtime-state store, database backups, migration payloads,
URLs/query strings, logs, object representations, or API responses. The challenge
table and runtime-state table are separate non-secret persistence domains; neither
is a credential store.

The application deliberately makes no claim of cryptographic memory erasure in
Python or JavaScript-managed memory. Cleanup drops retained references and clears
owned value containers; it does not promise that interpreter/browser-managed
memory has been physically overwritten.

## Restart behavior

Non-secret challenge metadata is durable. After process or browser restart, the
same transfer can still present `INPUT_REQUIRED`, `AUTH_REQUIRED`, the current
challenge identity/generation, its origin, and its accepted methods/field
descriptors.

Submitted responses are intentionally not durable. After browser reload, the
modal is rediscovered from backend presentation but its prior username, password,
private key, and passphrase are gone. If the backend process exits after receiving
a bundle but before authorized continuation consumes it, that bundle is also lost
and fresh user input is required. These are expected security properties, not
permission to persist credentials.

## Provider and executor continuation

Providers may return an `InputRequirement` from resolution and, if they support
that path, implement `resolve_with_input(request, submitted)`. Executors may
return an `InputRequirement` from `prepare` before external mutation or execution
begins and implement `prepare_with_input(request, submitted)`.

Provider credentials are delivered only to the provider that issued the provider
challenge. Executor credentials are delivered only to the executor that issued
the executor challenge. There is no shared credential repository and neither
integration family reaches into the other's settings or submitted values.

A rejected credential may cause the integration to return another
`AUTH_REQUIRED` requirement. The engine replaces the old challenge, discards the
old bundle, and leaves the transfer nonterminal. It does not automatically retry
credentials, consume the ordinary retry budget merely because input was missing,
or cycle mirrors/candidates as a substitute for authentication.

An internal bug while processing a challenge remains an ordinary normalized
failure. `INPUT_REQUIRED` is not used to hide adapter/programming failures.

## Scheduling and controls

A current challenge blocks **new** provider/executor work for the affected
transfer. It does not pretend already-started external work stopped: existing
sibling execution handles continue to be observed and reconciled. A safely
suspended pre-execution auth wait therefore releases ordinary capacity while
preserving durable ownership and path reservations.

The block is per transfer, not per root: while one root's challenge is current,
no other request of the same transfer is admitted to resolution either. An
operator provider switch of another root of that transfer still commits (its
pinned route opens and the root's earlier download is stopped), but that root
resolves and downloads on the chosen provider only after the challenge is
answered; until then it waits with nothing running. A switch of the challenged root itself is refused as busy. Other
transfers are unaffected. This serialization is deliberate.

Submitting input resolves only the missing-input condition. It does not override:

- global pause;
- per-transfer pause intent;
- cancellation or deletion;
- execution/resolution capacity;
- integration enablement or availability;
- destination ownership and security checks;
- normal scheduler admission.

Pause intent can coexist with `INPUT_REQUIRED`; pause/resume does not overwrite the
challenge. Cancellation and deletion invalidate the challenge and clear pending
in-memory input. `cancelled`, `completed`, and `deleted` transfers are terminal
for input submission and excluded from scheduler admission.

## API

The transfer read model exposes only public challenge descriptors under
`input_required`. The neutral input command is:

`POST /api/torrents/{transfer_id}/input`

The request body contains the public `challenge_id`, selected `method`, and only
the fields allowed for that method. The response acknowledges the accepted
challenge without echoing submitted values. Rejections use generic HTTP errors
that do not include credential material.

The existing canonical cancellation command resolves an abandoned pending auth
interaction rather than leaving an invisible challenge:

`POST /api/torrents/{transfer_id}/cancel`

## The browser extension (1.0.16)

The browser that sent a download may show and answer that download's current
challenge (`BROWSER_CLIENT.md`, `/api/browser/v1/jobs/{id}/input`): the same
public descriptor, answered through the same `submit_input` command, fenced by
the challenge's id and generation and by the job's own demand being the
transfer's only one. It adds no method, field, store or lifetime; its window
holds the typed values only while it is open.

The extension shows the download as waiting with a Sign in control, and opens
its window only from that deliberate control. Monitoring, page-placed sends,
link sends and browser-download capture never open it (AUDIT-1.0.16 R2-1).

The window belongs to the connection, and to the token, it opened under. Every
step and request re-checks that binding immediately before dispatch, and a
removed or re-paired connection closes the window (R2-2).

A decision-bearing replacement re-arms the window's controls before an answer
can be given. A replacement is a change of binding, id, generation,
fingerprint, recipient or method. An answer names only the presentation it was
armed for (its `binding`), and core refuses any other (R2-4).

That demand authority travels with the answer. The broker retains it with the
pending answer (`EphemeralInputBroker.submit(authority=)`), and the one consumer,
`_take_input` (provider, evidence and executor continuations alike), takes the
answer only while the retained demand is still exactly the transfer's
outstanding demand: checked and taken in one write transaction
(`repository.under_sole_demand`) that writes nothing and performs no I/O beyond
the read, so a demand admitted, consolidated or withdrawn commits either before
the check or after the answer was taken. An answer whose authority no longer
holds is destroyed unused (`discard`): it never becomes lineage material, a
confirmed identity, leased input or proven access, and the challenge stays
current for whoever may answer it now. The application's own answers carry no
authority and are consumed exactly as before. The recipient check (D-R1,
above) applies to every answer, the application's and a browser's alike, in
the same `take`.

**Sealed browser answers** (AUDIT-1.0.16 AC-01). From a connection secured
with DownloadPulse on this computer (`BROWSER_CLIENT.md` §2c–§2d), the
extension sends the answer sealed: one AES-256-GCM envelope under the
connection's trust key, a single-use nonce DownloadPulse issued, and bound to
the route, the connection, its epoch and this question's
`challenge_id|generation`. The browser input route opens it (any failure is one
refusal, and nothing reaches the broker), requires the opened answer's own
challenge id and generation to be the ones it was sealed to, and hands the
unchanged answer to the same `submit_input`: the same generation, binding,
recipient and demand fences, the same broker, the same single use. Opening adds
no store and no lifetime; the route clears the opened body when it returns. The
question the extension shows, and the verdict on its answer, come back
authenticated (MAC) under the same key, bound to the extension's own request
nonce; they are not encrypted. A loopback connection that is not secured is
sent no answer at all (the window says "This connection can't carry a sign-in
safely. Sign in for this download in DownloadPulse."); over HTTPS the answer
travels as before, and over plain HTTP on a network never.

The demand fence governs a browser's answer up to its consumption and nothing
after it. Once taken, the answer is the transfer's sign-in material, like an
answer given in DownloadPulse: it is a lineage root and is reused or lent
within the established scope by the same adoption and proof-lease rules
(`adopted_input`, `lease_for_proof`). The browser path adds no separate
non-lendable class, and it does not promise that no other download is ever
served by material a person supplied.

## Current production use and limits

The neutral lifecycle is consumed by the network sources that ask for input: the General HTTP & HTTPS path for conventional username/password authentication, and the SSH-based sources (SFTP through aria2; SCP and rsync through the rsync executor) for username/password sign-in and confirmation of the server's identity. The rsync executor also advertises the neutral `username_private_key` method, with an optional passphrase, which the browser implements protocol-neutrally.

Not implemented are saved credentials, credential profiles/discovery, filesystem key discovery, SSH-agent integration, browser credential storage, persistent passphrases and a vault. Any integration that needs transient input must consume this same challenge contract rather than add protocol-specific authentication UI or move secrets into durable storage.
