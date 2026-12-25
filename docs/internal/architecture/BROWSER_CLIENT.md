# Browser client: pairing, browser tokens and downloads (`downloadpulse.browser/1`)

A person connects a browser extension to their own account: the extension
asks, the person approves on this server, and the extension receives its own
**browser token**. That token can do what a browser client needs and nothing
else; its owner, or an Admin, can disconnect it at any time.

On the desktop application (1.0.16, AUDIT-1.0.16 AC-01) the approval is made
only in the application's own window, after the person has compared three
numbers there with the extension's, and the connection is **secured**: the two
sides hold a trust key that never travels, and everything sensitive the
extension sends is sealed with it (§1, §2c–§2g).

Owners in the code:

- `backend/auth/browser_pairing.py`: pending pairings (in memory only), the
  secure pairing and the in-place upgrade (1.0.16).
- `backend/auth/browser_trust.py`: the secured connection's cryptography
  (Matrix `m.sas.v1` enrollment, sealing, authenticated answers, identity v2)
  and the in-memory single-use nonces (1.0.16).
- `backend/auth/accounts.py`: browser tokens (`kind = browser` in
  `account_tokens`), their issuance, resolution and revocation.
- `backend/auth/permissions.py`: the `browsers.own` and `browser.client`
  capabilities, and the fence (`capabilities`).
- `backend/auth/middleware.py`: extension origins under `/api/browser/v1/`.
- `backend/api/browser_routes.py`: the HTTP routes.
- `backend/api/routes.py` (`/api/desktop/window/session`,
  `/api/desktop/browser-pairings…`), `backend/application/desktop_control.py`
  (the window ticket and credential), `backend/application/desktop_listener.py`
  (`window_request`, `window_session_request`, `peer_owner_uid`),
  `backend/application/desktop_serve.py` and `desktop/supervisor.py`
  (`bind_window_socket`, `shell_argv`): the desktop window's authenticity (§2f).
- `backend/services/backup.py` (`scrub_trust`, `_sqlite_backup`,
  `_scrub_staged`): no trust key in any backup or restored copy (§2c).
- `backend/auth/browser_trust.py` (`wrap_trust`, `unwrap_trust`,
  `wrapping_key`): trust keys at rest, wrapped under the installation's
  wrapping key file (B2, §2c).
- `frontend/static/ui-browser-pairing.js`: the "Connect a browser" dialog, in
  a tab on a server installation and in the window on the desktop application.
- `frontend/static/auth.js`: My Account › Connected browsers.
- `frontend/static/ui-settings-page.js`: Account Details › Connected browsers
  (an Admin's view).

## 1. Pairing

A device-authorization flow, after RFC 8628.

| Step | Who | Route | Answer |
|---|---|---|---|
| Start | the extension, no credential | `POST /api/browser/v1/pairings` `{client_name}` | `{protocol, device_code, user_code, verification_path, expires_in, interval}` |
| Ask | the person, signed in | opens `verification_path` (`/?connect-browser=<user_code>`); `GET /api/account/browser-pairings/{user_code}` | `{user_code, client_name, requested_at, expires_in}` |
| Answer | the person (session + CSRF) | `POST …/{user_code}/approve` `{label}` or `POST …/{user_code}/deny` | `{ok, browser: {id, label}}` / `{ok}` |
| Collect | the extension, holding `device_code` | `POST /api/browser/v1/pairings/poll` `{device_code}` | `{status}`: `pending`, `slow_down`, `denied`, `expired`, or `approved` with `{token, token_id, label}` |

- **Lifetime.** A pairing lives 10 minutes in this process's memory. A restart
  cancels it; the extension connects again. At most 64 are pending.
- **Secrets.** The `device_code` (256 bits) is the only proof that collects the
  token. It is held as a SHA-256 key, never raw, and never shown to the person.
  The `user_code` (`XXXX-XXXX`, from an unambiguous alphabet) only identifies
  the request to the approving person, who sees it beside the code the
  extension shows.
- **Exactly once.** The token is issued at approval, in the same transaction
  as its journal event, and handed to the first poll that follows. The pairing
  is then deleted, and a later poll answers `expired`. A token approved but
  never collected is revoked when its pairing expires. A code that never
  existed and one that expired answer alike.
- **Pace.** Polls closer than `interval` (2 s) answer `slow_down`.
- **Limits.**
  - Starting: 10 per peer and 64 installation-wide per 10 minutes.
  - Viewing and answering: 30 per person per 10 minutes.
  - Over a limit: `429`, `browser.pairing.rate_limited`.
- **On the desktop application** the Ask and Answer rows above are refused in a
  browser tab: `GET /api/account/browser-pairings/{user_code}` and its
  `approve`/`deny` answer `409 browser.pairing.approve_in_window` ("Approve
  this browser in the DownloadPulse window."). A pairing started this way (an
  older extension, or a forced legacy pairing) is listed in the window with its
  `XXXX-XXXX` code and approved or denied there (§2f); its token is still
  collected by `poll`, in the clear, and the connection is **unsecured**.

### Secure pairing with the desktop application (1.0.16, AUDIT-1.0.16 AC-01)

When the extension's start carries `enroll` and this is the desktop
application with Local Port listening (`trust_origin()` is not `None`), the
pairing is a Matrix `m.sas.v1` key verification (decimal SAS) instead. The
extension is Matrix's *start* sender, DownloadPulse the *accept* sender (the
committer). A server installation, or a desktop application without Local
Port, ignores `enroll` and pairs as in the table above.

| Step | Who | Route | Answer |
|---|---|---|---|
| Start | the extension, no credential | `POST /api/browser/v1/pairings` `{client_name, enroll}`; `enroll` = the Matrix start content `{v: 1, method: "m.sas.v1", key_agreement_protocols, hashes, message_authentication_codes, short_authentication_string, transaction_id, from_device}` (lists must include `curve25519-hkdf-sha256`, `sha256`, `hkdf-hmac-sha256.v2`, `decimal`; ids are 22 URL-safe characters) | `{protocol, device_code, enroll: {trust: 1, transaction_id, from_device, commitment}, expires_in, interval}`: no `user_code`, no page to open. Malformed `enroll`: `422 browser.trust.unsupported` |
| Keys | the extension | `POST /api/browser/v1/pairings/key` `{device_code, key}` | `{key}`: DownloadPulse's ephemeral X25519 key, which the extension checks against `commitment`. Both sides now derive the numbers; DownloadPulse brings its window forward. A second key, or an invalid one, ends the exchange (`failed`) |
| Compare and approve | the person | the extension shows three numbers; the window (`GET /api/desktop/browser-pairings`) shows the same; the person chooses **Codes match** in the extension and **Connect** (or **Deny**) in the window (`POST /api/desktop/browser-pairings/{ref}/approve` `{label}` / `…/deny`, §2f) | the window's `{ok, status}` |
| Confirm | the extension, holding `device_code` | `POST /api/browser/v1/pairings/confirm` `{device_code, mac}` (its key MAC, sent only after **Codes match**), repeated at `interval` | `pending`, `slow_down`, `denied`, `expired`, `failed`, or `approved` with `{mac, epoch, token_id, label, token: {iv, ct}, complete}` |
| Cancel | the extension | `POST /api/browser/v1/pairings/cancel` `{device_code}` | `{ok}`; the window's prompt goes with it |

- **Order.** DownloadPulse commits to its key before it sees the extension's,
  and reveals it only after; the extension sends its MAC only after its person
  chose **Codes match**; DownloadPulse computes its own MAC and issues the token
  only once the window approved **and** the extension's MAC verified. A wrong
  MAC ends the exchange (`failed`, terminal). `poll` never answers a secure
  pairing (`expired`), and never carries its token in the clear.
- **Completion** (`browser_pairing._complete`): the token row, its trust
  (`trust_epoch`, `trust_key`, `trust_enrolled_at`) and its journal event
  (`administration.browser_connected`) are written in one statement and
  transaction. The answer carries DownloadPulse's key MAC (`mac`), the
  completion MAC over what was established (`complete`, below) and the raw
  token sealed to this exchange (`token`, the token-release key, used once).
  The extension keeps nothing until DownloadPulse's MAC and the completion MAC
  (with the `token_id` the answer names) verify and the token opens; it keeps
  the trust before it first uses the token.
- **A lost answer.** `confirm` is repeatable with the same MAC until the
  pairing expires and returns the same result. A secure pairing approved but
  whose answer was never received is revoked at expiry only if its token was
  never used (`last_seen_at` empty).
- **Numbers.** Three 13-bit values + 1000 (39 bits), each between 1000 and 9191.
  A man in the middle who runs both legs cannot choose its key after seeing the
  other's, so it matches only by chance; pairing starts stay limited as above.
- **Approval.** On the desktop application only in the window (§2f), never in
  a tab. Approving a new pairing issues the token for the window's signed-in
  account, under the name typed there.

**Securing an existing connection** (the one-time, in-place upgrade):
`POST /api/browser/v1/trust/start` `{enroll}` (the browser token) →
`{protocol, trust: 1, transaction_id, from_device, commitment, expires_in}`;
then `POST /api/browser/v1/trust/key` `{key}`, `POST /api/browser/v1/trust/confirm`
`{mac}` and `POST /api/browser/v1/trust/cancel`, as above but keyed by the
token, with no device code. The window shows **Secure a connected browser**
with the same numbers and a **Secure** button. Completion
(`accounts.secure_browser`) replaces the row's trust in one conditional
`UPDATE` at a **new epoch**, journals `administration.browser_secured`, and
forgets the token's outstanding nonces; the token, its name and its work are
unchanged. The answer is `{status: approved, mac, epoch, token_id, label,
complete}`, and the extension verifies `complete` against **its own** stored
`token_id`, so a relay that swapped in another token is refused (review S2).
- One upgrade pending per token: a new start supersedes the pending one, and
  its window prompt goes with it. Starts: 5 per token per 10 minutes
  (`429 browser.trust.rate_limited`). Only the desktop application with Local
  Port secures connections; elsewhere `409 browser.trust.unavailable`.
- The extension keeps the exchange in progress (its ephemeral key pair and the
  agreed secret as non-extractable WebCrypto keys, and the numbers) in its own
  IndexedDB, so a comparison survives the background being stopped (review S3).

**Derivations** (`auth/browser_trust.py`, the extension's `src/shared/trust.ts`;
`canon` frames each item as its 4-byte big-endian length and its bytes;
`b64` is unpadded base64):

| Value | Derivation |
|---|---|
| commitment | `b64(SHA-256(accept_key_b64 ‖ canonical_json(start content)))` (Matrix) |
| shared secret `Z` | X25519 of the two ephemeral keys; a key that is not 32 bytes, or an all-zero `Z` (RFC 7748 §6.1), ends the exchange |
| SAS | HKDF-SHA-256(`Z`, no salt, info `"DOWNLOADPULSE_BROWSER_SAS|browser|" + e_dev + "|" + e_key + "|downloadpulse|" + d_dev + "|" + d_key + "|" + T`), 6 bytes → three 13-bit numbers + 1000 |
| key MACs | HMAC-SHA-256 under HKDF(`Z`, info `"DOWNLOADPULSE_BROWSER_MAC" + ownerUser + ownerDevice + otherUser + otherDevice + T + keyId`), over the sender's own ephemeral key (key id `x25519:<own device>`) and over the key-id list (`KEY_IDS`); ids are fixed 22-character strings |
| trust key `K_root` | HKDF(`Z`, info `"DOWNLOADPULSE_BROWSER_TRUST_ROOT|" + e_dev + "|" + e_key + "|" + d_dev + "|" + d_key + "|" + T`), 32 bytes |
| subkeys | HKDF(`K_root`, info `"DOWNLOADPULSE_BROWSER/1|" + purpose`): `token-release|T` (AES-256-GCM, AAD `canon("dp-token-release-1", T, origin, token_id, epoch)`), `enroll-complete|T` (HMAC over `canon("dp-enroll-complete-1", T, origin, token_id, epoch, label, kind)`), `identity`, `d2e`, and `seal` (with a fresh 16-byte salt per message) |

`origin` in every AAD and MAC is the one canonical form
`http://127.0.0.1:<Local Port>`, however the connection is saved (`localhost`
too): `trust_origin()` on DownloadPulse's side, `trustOrigin()` on the
extension's (review S1). A change of Local Port therefore fails every secured
connection closed until it is secured again. The departures from Matrix are
the domain-separation prefixes, the ephemeral keys MAC'd in place of device
keys, `K_root`, the token release and the completion MAC; Matrix's own
assurances do not cover them by themselves (GATE2-DESIGN §18.5).

## 2. Browser tokens and their fence

- **Who.** Only an active Admin or User account holds a browser token
  (`BROWSER_ROLES`). ReadOnly and Integration accounts may not approve a pairing.
- **Authority.** A browser token's principal holds exactly one capability,
  `browser.client`, **whatever its account's role**: a browser on an Admin
  account is still only a browser client. No role holds `browser.client`, so no
  session reaches the browser-client API, and no browser token reaches
  anything else (`403`). The download-client dialects refuse a browser token
  as an unknown key.
- **Re-checked on every request.** `resolve_token` re-reads the account, so a
  person demoted to ReadOnly, deactivated, merged or removed stops every browser
  of theirs at once.
- **Provenance.** A browser token is its own client (`client_id` = its own id),
  attributed to its person and its name.
- **The first route.** `GET /api/browser/v1/session` →
  `{protocol: "downloadpulse.browser/1", token: {id, label}, account: {display_name,
  correspondence}}` (`correspondence` and its capability
  `account_correspondence: 1` since 1.0.17, §2h).
  It is how the extension verifies its pairing and the server's protocol, and it
  names what this server offers a browser: `capabilities: {sources, controls,
  withdraw, estimate}`, with each later field the version it came with names
  (among them `resource_naming: 1` since 1.0.17: `resource_addresses`, §2a). On the desktop application with Local Port it also
  says `trust: 1` (this DownloadPulse secures connections) and `secured`
  (whether this token's connection is secured now) -- never a reason for the
  extension to send anything in the clear.
- **The person's appearance.** The same answer carries `appearance: {mode,
  dark_palette, light_palette}`: the token's person's own choice, read from its
  one owner (`services.account_appearance.load`; a retired palette reads as its
  mode's native one), as palette IDs. The extension draws its own pages in it
  and carries the palettes' colours itself; an ID it does not know is drawn as
  that mode's native palette. A change in DownloadPulse is the extension's next
  read.

## 2a. A browser's downloads

A browser's submission is that person's own download, admitted exactly as
Quick Add admits it: same core paths, same demand attribution (the person
and this browser's token), into their normal Downloads. Its job belongs to
the one external-client owner (`external/service.py`), as a **browser** job
(`external_jobs.kind`). It has no category, delivery profile, delivery or
acknowledgement. Everything else is the external protocol's, unchanged:
client-scoped idempotency, the change-cursor listing, isolation, demand-only
withdrawal and the per-client limits. Its pause and resume are its person's own (below), not the advisory hold an Integration gets.

| Route | Does |
|---|---|
| `POST /api/browser/v1/jobs` `{idempotency_key, source, display_name?, client_reference?, cookies?, referrer?, acquisition_scopes?, grouping?, resource_addresses?}` | Submit. `201` new, `200` the same key and intent again; another intent under that key is `409 idempotency_conflict`. `cookies` and `referrer` (links only) are the submission's request context (below); neither is part of the intent. `resource_addresses` (links only, 1.0.17) is naming context (below), not part of the intent either. From a secured connection (1.0.16) the whole body arrives sealed (`jobs.submit`, §2d) and the job view comes back as an authenticated `jobs.submit-receipt`. |
| `POST /api/browser/v1/links/intent` `{links}` | The choices DownloadPulse would offer for these links, before anything is admitted (1.0.15): `{members, links: [{index, choices: [{scope, label}]}], collections: [index], groupings: ["grouped", "individual"]}`. Reads only. Route capability `browser.client`; the session advertises `capabilities.submission_intent: 1`, and an older server, without it, is never asked. From a secured connection (1.0.16) `{links}` arrives sealed (`links.intent`, §2d; review B3); its answer is not authenticated. |
| `GET /api/browser/v1/jobs?after&limit&phase` | This browser's jobs by change cursor. |
| `GET /api/browser/v1/jobs/{id}` | One of them; another client's is `404`. |
| `GET /api/browser/v1/telemetry` | The live figures of this browser's jobs that are downloading now (1.0.15, below). Read-only. |
| `POST /api/browser/v1/jobs/{id}/withdraw` | Remove: withdraw this browser's request. The download stops only if nobody else needs it; finished files are kept. |
| `POST /api/browser/v1/jobs/{id}/controls` `{kind: pause\|resume, request_key}` | The person's own Pause and Resume of the download this job is served by (a joined job's shared transfer), as in DownloadPulse: honoured whoever else's request shares it and whoever paused it (operator, 2026-11-22). Declined only while everything is paused (`globally_paused`), once settled (`already_settled`) or withdrawn (`job_withdrawn`). The pause is an operator pause, not a client hold; `paused_by` is `client` while the standing pause is still the one this browser applied. |
| `GET /api/browser/v1/jobs/{id}/selection` | The playlist choice DownloadPulse holds the job at (its Select entries for a collection of independent members), or `{awaiting: false}`: `{awaiting, decidable, manifest_id, title, entries: [{entry_id, name, size_bytes}], selected_entry_ids, source_truncated, source_total}`. Only the dialog's public facts; never a path, a member address or internal provenance. While it waits, the job's projection says `reason: selection_required`, `actionability: operator` (B3-3, operator 2026-12-12). |
| `POST /api/browser/v1/jobs/{id}/selection` `{manifest_id, entry_ids}` | Answers that choice exactly as the dialog's Confirm does (`ApplicationService.confirm_file_selection`, fenced by the job's own demand), with DownloadPulse's own entry ids only. `decidable` (and accepted) only while this job's request is the transfer's one demand and the person's role may choose files (`TRANSFERS_DESTROY`, as the dialog requires); otherwise `selection_elsewhere` (409), and it is chosen in DownloadPulse. `selection_not_pending` (409) once decided anywhere; `client_job_limit` (429) / `selection_refused` (409) when the hand-off is refused, nothing recorded. Cancel is the job's own withdraw. The extension asks in a window it opens by itself (`src/confirm/choose.ts`), so that window starts on Close, and its Confirm and Cancel Transfer answer only once it has been in front for 600 ms; they disarm when it loses focus and wait again when it regains focus (`src/confirm/armed.ts`, the confirm window's one rule; AUDIT-1.0.15 R2-1). A keystroke or click meant for another window therefore never answers it. |

| `GET /api/browser/v1/jobs/{id}/input` | The sign-in DownloadPulse holds the job at (1.0.16, WS2.1), or `{awaiting: false}`: `{awaiting, decidable, challenge?}`. `challenge` is the public descriptor the application shows (`input_required.public_challenge`: `id`, `generation`, `subject`, `reason` -- `auth_required` or `server_identity_required` --, `methods` with their fields, `facts`, `authority`, `recipient`, `binding`), included only when `decidable`: this job's request is the transfer's one outstanding demand and the person's role may answer input (`TRANSFERS_OPERATE`, as the application's input route requires). Otherwise it is answered in DownloadPulse, and nothing of the question but that is shown. The job's projection already says `reason: input_required`, `actionability: operator`. `recipient` (AUDIT-1.0.16 R2-1) is the server DownloadPulse signs in to with an answer (DownloadPulse receives the answer and uses it there): `input_required.challenge_recipient` reads it from the question's bound authentication target, which is the challenge's own `authority`, or else the address its subject resolves to now (the executor's selected candidate, the evidence operation's resolved candidate, or the provider request's resolvable). It is reduced to a bare safe origin by `safe_route_endpoint`, with no path, query, fragment or userinfo. It is `""` when that cannot be established; then the extension offers nothing to type, and DownloadPulse accepts no credentials for it (G9-R F5). Confirming a server's identity carries no credential and needs no recipient (G9-R F7). `binding` (`input_required.challenge_binding`) is a digest of what the decision is about: id, generation, recipient, reason, methods and fields, and server-identity fingerprint (G9-R F3). The extension opens its sign-in window only from the person's own Sign in on the row, never from monitoring, a page or a capture. The window shows the download and this recipient, and its requests are fenced to the connection and token it opened under. To a secured connection (1.0.16) the answer is an authenticated `input-challenge` (§2d), and the extension shows nothing it cannot verify DownloadPulse asked. |
| `POST /api/browser/v1/jobs/{id}/input` `{challenge_id, generation, binding, method, username?, password?, private_key?, passphrase?}` | Answers that question through the application's own input command (`ApplicationService.submit_input`), with the generation and this job's demand as fences the engine checks again before the broker receives anything. `{accepted: true}` acknowledges receipt only: the question closes when DownloadPulse says so (the job leaves `input_required`); a refused sign-in is the next generation of the same question. Read as raw bytes (512 KiB at most), as the application's input route reads them; nothing submitted is echoed, kept or logged. `binding` is required: the binding of the presentation the person decided on. Refusals: `input_not_pending`, `input_stale` (another id, generation or binding -- the question changed under the same id, such as a new recipient), `input_elsewhere` (not decidable), `input_not_accepted` (a field outside the method, missing input, a duplicate pending answer, credentials for a question with no recipient, or the demand changed: the broker received nothing), `job_withdrawn` (409); `job_not_found` (404). Cancel is the job's own withdraw. The extension sends an answer only over HTTPS, or to DownloadPulse on this computer over its secured connection (1.0.16, §2c–§2d) -- never over plain HTTP on a network, and never to a loopback DownloadPulse that cannot secure the connection. From a secured connection the answer arrives sealed to this very question (`jobs.input`, resource `challenge_id|generation`), is opened by the route and handed unchanged to the same `submit_input`; the read limit is doubled for the envelope, and the verdict comes back as an authenticated `input-verdict`. |
| `GET /api/browser/v1/queue` | This browser's downloads its person may place (1.0.16, WS2.2), first first: `{jobs: [id]}` -- its own jobs whose transfer is still in DownloadPulse's queue and does not hold the operator's queue promotion, and whose one outstanding demand is the job's own, while the person's role may change the queue (`TRANSFERS_OPERATE`). Others' downloads, downloads someone else also needs, and a promoted download are never named. |
| `POST /api/browser/v1/queue` `{order, expected}` | Rearranges exactly those downloads (`expected`: the order it was shown) within the places they already hold in the queue (`manual_queue_move.rearrange_own`): every other download keeps its place and nothing is promoted. A promoted download is never moved. A rearrangement is refused (`queue_changed`) when it could change what any existing promotion displaces (`manual_queue_move.widens_promoted_displacement`, AUDIT-1.0.16 R1-2). The rule does not predict the displacement planner: it refuses any rearrangement that changes an input the planner reads from the queue order. For every promotion, two things must stay the same: the set of the person's own downloads ranked above it, and the sequence in which the writers below it would yield (`yield_order`, the order `displaced` takes them in). Given identical inputs, the planner's displacement is identical whatever the runtime state: demand, finalizing writers, free slots, writers already being released, and each promotion's confirmed restarts. So the person may reorder their own downloads above every promotion, and their own downloads with no writer within the same stretch between promotions. They may not move one past a promotion, or change the order in which writers below a promotion would yield. The rule is conservative: a refused rearrangement might in fact have displaced no one. The person is not told why a rearrangement was refused. The browser's rearrangement itself displaces or restarts nothing: admission serves the queue in its new order. Committed under the execution-admission lock in one transaction that re-checks the whole queue and each transfer's demand; `queue_changed` (409) with nothing written when anything moved since, and the extension reads the order again. Answers the order now. |

- **Sources.** `links` (1–100), `magnet`, `nzb_link`, `nzb`, `torrent`,
  `metalink` (a `.meta4` file, as DownloadPulse's own upload takes it).
  - A media page is a link: core's routing decides, as for Quick Add.
  - A link that needs an item-or-collection answer is refused
    (`acquisition_scope_required`).
  - `acquisition_scopes` (links only, 1.0.15): an object mapping each
    submitted link to `"item"` or `"collection"`, no more entries than links:
    the answer the intent route asked for.
  - `grouping` (links only, 1.0.15): `"grouped"` (the same as leaving it out)
    or `"individual"`, which needs exactly one link per job. A collection
    sent `individual` is handed off at Confirm: each selected video becomes a
    transfer of its own with a browser job of its own (`source.handed_off_from`
    the parent job), and the parent job shows `withdrawn` / `handed_off`
    (UNIVERSAL_TRANSFER_CORE.md, "Individual playlist handoff"). Both fields
    are part of the idempotency digest.
- **Private-LAN links** follow the installation's **Local Network Connections**
  and **Skip Local Connection Confirmation** settings, exactly as for any
  submitter that cannot answer the confirmation. Otherwise they are refused
  (`local_network_confirmation_required`). A browser never consents.
- **Request context (1.0.2).** A links submission may carry `cookies` (the browser's
  cookies for the links' own site, each `{name, value, domain, path, secure, http_only,
  host_only, expires}`) and `referrer` (the page the download was started from). Core holds
  them for that job and hands each integration only what applies to the address it fetches
  (UNIVERSAL_TRANSFER_CORE.md, "Submission request context"): a file behind a sign-in, a
  host that checks the referrer and a video only its signed-in viewer can watch all work the
  same way. The session's `capabilities.cookies` and `capabilities.referrer` say they are
  taken (`sources: ["links"]`, with their bounds); a cookie for any other site, a non-links
  source or a malformed value is `422 invalid_request` naming the field, never a value. Too
  many jobs holding context at once is `503 cookie_capacity` (retryable).
- **Naming context (1.0.17, F; AUDIT-1.0.17 R2-D2/R2-D3).** A links submission may carry
  `resource_addresses`: `{<submitted link>: <address>}`, for a link that is where its
  resource was led to (a browser download's redirected address), the address the
  resource was asked for at. The session advertises it as `capabilities.resource_naming: 1`.
  - **Contract** (`external/service.py`): an object of at most one entry per submitted
    link; every key a submitted link; every address a string of at most
    `MAX_RESOURCE_ADDRESS` (8192) characters that `normalize_direct_links` accepts (a
    direct-link scheme, a host, a valid port). Any violation refuses the **whole job**
    `422 invalid_request` (nothing admitted). A server before 1.0.17 refuses the field
    itself as unknown, the same way.
  - **Use:** naming only (`transfers.requests.naming_address`): the address names the
    job's provisional file only when the acquired link's own path names nothing, and
    the link is still what is acquired. Never fetched and never part of the idempotency
    digest; only the name derived from it is kept.
  - **The extension (1.0.19)** sends it only from browser-download capture (Chromium:
    the captured link is `DownloadItem.finalUrl` and the address sent beside it
    `DownloadItem.url`; Firefox gives no `finalUrl`, so the two are the same and it is never sent), for the
    one captured link, only to a server whose session advertises `resource_naming`, and
    only when the address is http(s), at most 8192 characters, has a host and a valid
    port, and is already in its serialized form (`resourceAddress`); otherwise the link
    goes alone, never truncated or rewritten. Its own send identity (`sent-keys.ts`
    `keyFor`) leaves it out, as the server's digest does. A refusal `invalid_request` of a
    send that carried it makes the extension read the session again once; if the server no
    longer advertises `resource_naming` (rolled back), the same send goes once more without
    it, under the same idempotency key. No other refusal or failure is resent for it.
  - Plaintext on a plain-HTTP server connection, as every field of a submission; sealed
    with the rest of the submission on a secured connection (§2d). Like the file's own
    address, it may carry a signed or time-limited key a site put in it.
- **The job view:** `id`, `revision`, `cursor`, the timestamps, `display_name`,
  `client_reference`, `name` (the transfer's title as DownloadPulse shows it:
  the Downloads list's derived display name, so a media download's resolved
  title replaces its link's placeholder; a change moves the cursor),
  `name_pending` (while that title is provisional -- "YouTube Download (Name
  Pending)", the title of its link or links not read yet, one link or a
  group -- `{site}`, the site's name or `null` for none, so the extension
  says the title in its own language; otherwise absent or `null`; `name`
  keeps the English title for older extensions; added in 1.0.12),
  `name_unavailable` (in its place once reading that title has definitively
  stopped without one -- "YouTube Download (Name Unavailable)" -- `{site}`
  likewise; a Retry that reads it again makes it `name_pending` again; an
  extension that predates it shows `name`, which already says Unavailable;
  added in 1.0.15), `source`
  (a summary without query, credentials or payload), `phase`, `reason`, `actionability`, `paused_by`, `error`,
  `progress`, `estimate`, `control`, `pause_discards_progress` (a Pause would
  discard the progress made and the download starts over: the extension's Pause
  is Stop and asks first, as the Downloads row does) and `resume_restarts` (the
  paused download's Resume starts over: its Resume reads Restart) -- both the
  engine owners' facts (`TransferEngine.pause_restart_ids` / `resume_restart_ids`)
  for the transfer the job's controls act on, derived into the job's projection
  like `name`, so a change of either moves the cursor; `false` without an engine,
  and for a job not refreshed since; older extensions ignore them; added in
  1.0.12), and `bytes_per_second` (the download's current speed, an integer
  number of bytes per second: the figure the Downloads row shows, read with
  `estimate` from the same owner, `TransferEngine.acquisition_progress`, at
  view time; `null` unless downloading, without an engine, or while the
  owner has no figure; for a consolidated job, the transfer it follows now, as
  `estimate` is too; like `estimate` the figure is never in the projection, so a
  figure changing while it moves writes nothing and a listing carries the figure
  as of that listing; only the figure's class -- moving, a measured 0, or no
  figure (the projection's `rate_state`, from the same owner) -- is derived into
  the projection while downloading, so a stall, its end or a lapse moves the
  cursor once and the next listing shows the owner's 0 or `null`; older
  extensions ignore it; added in 1.0.13). A completed download is settled.
- **Live telemetry (1.0.15).** `GET /api/browser/v1/telemetry` answers `{jobs: [{id, progress,
  estimate, bytes_per_second}]}` for this browser's own jobs (its accounts' only, as the
  listing) whose projection says they are downloading (`reason`): every one, bounded only by the
  client's active-job limit (2000), never by transfer concurrency (one transfer may serve any
  number of a client's jobs). Each figure is the job view's own, from the same owners, read now:
  `progress` the projection's with its `effective` read again (the figure the live sampler
  persists every 0.5 s; `null` where the view has none), `estimate` and `bytes_per_second` from
  one `TransferEngine.acquisition_progress` call. Its work follows the distinct serving
  transfers, not the jobs: one query for the jobs and their transfers, then each serving
  transfer's answer, facts and progress once, shared by every job it serves. It refreshes no job, writes
  nothing and moves no cursor: status changes are still the listing's. The session's
  `capabilities.telemetry` (`1`) says it is answered; the extension's open popup reads it every
  500 ms while one of its downloads is downloading, and an older server, without the
  capability, is never asked.

## 2b. Open DownloadPulse (the desktop application)
`POST /api/browser/v1/application/show` (a browser token; nothing else is
admitted). On the installed desktop application it asks its supervisor to bring
the window forward -- exactly the tray's Open: a window closed to the tray is
shown again, a minimized one asked back, a shown one raised, and a released one
launched again -- and answers `{"desktop": true}`. On Linux, where the tray is
the supervisor's own, a window hidden in the tray for ten minutes is released
(its native shell ended to free its memory) once its own page answers that
nothing would be lost; Open then launches it again within about a second, back
at its size, its page, the state it held and still signed in (a run-scoped
cookie store), with a note of what happened while it was away. A relaunch that
fails says so in a notification and leaves DownloadPulse running; the next Open
tries again. On Windows and macOS, whose tray is the native shell's own, the shell stays: the released window's page leaves for an empty parked page instead (freeing what the application's page held), and Open sends it back to the same state, with the same note. The request is a flag on the backend's private control
channel (`application.desktop_control`, op `show`), which the supervisor reads
every half second; asked twice before it looks is shown once. Whether the
window may take the focus is the operating system's decision (Windows and some
Wayland desktops may flash the taskbar instead). A server has no window: it
answers `{"desktop": false}` and changes nothing, and the extension opens the
page in a tab, as it does for an older DownloadPulse (`404`).

## 2c. The server's identity and the secured connection (1.0.8; 1.0.16, AUDIT-1.0.16 AC-01)

Whatever listens at the address an extension knows (another program on
`127.0.0.1:8095` while DownloadPulse is stopped, on a shared computer, or one
relaying to the real DownloadPulse) would otherwise receive the browser token
and, for a video, a captured download or a sign-in question, the person's
sign-in. Two mechanisms answer this, by connection:

- an **unsecured** connection proves the server's identity with the token's
  own digest (identity v1, 1.0.8). This authenticates the server to the
  extension; it gives **no confidentiality**: anything that relays the check to
  the real server passes it, and then reads what follows (known limits below);
- a **secured** connection (the desktop application, 1.0.16) holds a trust key
  agreed at pairing (§1) that never travels. Its identity proof (v2) is made
  with that key, and everything sensitive travels sealed under it (§2d).

### Identity v1 (1.0.8): unsecured connections only

A server that advertises `capabilities.identity: 1` in its session answer
proves it is the one that issued the token, before the extension sends the
token again:

`POST /api/browser/v1/identity` `{token_id, nonce, origin}` (no credential) →
`{protocol, identity: 1, proof}`, where

```
proof = hex(HMAC-SHA256(key = SHA-256(raw token), message =
        "downloadpulse.browser/identity/1" "\n" nonce "\n" origin))
```

- `nonce`: 22-128 characters of `A-Z a-z 0-9 _ -`, fresh for every check (the
  extension sends 128 random bits). `origin`: the server's address exactly as the
  extension knows it (`http://127.0.0.1:8095`), no path.
- **The key** is the token's own digest -- the `verifier` this server already
  keeps (`accounts.browser_identity_proof`). The verifier never leaves the
  server; the token is never sent for the check. Any holder of the token can
  compute the same proof, so a program that has read the token can answer
  it: this proof is never the protection of a secured connection, and it is
  **never answered for a secured connection's token** (1.0.16:
  `browser_identity_proof` returns nothing for a row with a trust key).
- **Answers.** `404 browser.identity.unknown` for no such browser token (an
  Integration token's ID too). A secured connection's token is answered only
  with identity v2 (below), or `404` when the origin is not the current Local
  Port's. A revoked
  browser token is still proven: the extension then sends the token and hears
  its own `401`, as before. `422 browser.identity.invalid` for a malformed nonce
  or origin.
- **Limits** (`429 browser.identity.rate_limited`). Proofs: 600 per browser token
  per 10 minutes, counted for that token alone. Refusals (malformed, unknown token
  ID): 60 per peer and 6000 installation-wide per 10 minutes. Behind a reverse
  proxy, or through the desktop's Local Port, every browser shares one peer, so a
  stranger's flood is never counted against a real browser's proofs: refusing one
  needs its token ID, a random UUID.
- **What the extension does** (1.0.8): once a session answer said
  `identity: 1`, it checks before the first request carrying that token every
  30 seconds or after any failed request, and again before every send carrying
  a sign-in. A failed check sends nothing (the server counts as unreachable).
  An extension that does not know the route never calls it; a server that
  never advertised it keeps working as before. 1.0.16: the extension sends no
  sign-in (cookies or typed answers) to a loopback DownloadPulse over an
  unsecured connection at all, proven or not (D-T2, D-T8); the extension keeps
  its `identity@<origin>` record for a secured connection too, so an older
  build put back still asks for v1 and is refused (review S7).
- **What it does not cover.** On a server installation the origin is the
  extension's claim: the server does not check it against its own address (a
  reverse proxy or a container's port mapping would make that wrong). Over HTTPS
  the certificate already proves the server; the check matters for plain HTTP,
  above all on this computer. The desktop application does check it (below).
- **Known limits** (accepted for unsecured connections). *Relay:* a listener on
  the extension's configured address that can itself reach the real server can
  pass the extension's `{token_id, nonce, origin}` on and hand back the real
  server's proof, so the check passes and the extension then sends it the token.
  On the desktop application this no longer reaches a sign-in: since 1.0.16 a
  sign-in goes to DownloadPulse on this computer only over a secured
  connection. The desktop application does not always hold the extension's
  address (1.0.9, AUDIT-1.0.9 R1-1): Local Port may have been taken before it
  started (it then runs on its internal port only), a changed Local Port gives
  the old one up, and it listens on `127.0.0.1` only, where Chromium tries
  `localhost` at `[::1]` first. So, on the desktop application, every
  `/api/browser/v1/` route answers only a request that came through Local
  Port's relay (`desktop_listener.browser_request`: decided by the connection
  the request arrived on), and the proof is answered only for an `origin` that
  is plain HTTP on a loopback host and the port Local Port listens on now
  (`local_port_origin`). The extension reaches a connection saved as
  `localhost` at `127.0.0.1` (`reachedAt`: its requests, its approval page,
  Open DownloadPulse), so a listener on `[::1]` never sees its traffic. It
  remains for a server whose
  address can be shadowed, for example a container published on a wildcard bind
  (`0.0.0.0:8095`) that another program shadows with a more specific loopback
  bind (`127.0.0.1:8095`) and relays to the container. *Proof budget:* anyone
  who learns one browser token's ID (it is not secret: it travels with every
  check) can spend that token's 600 proofs per 10 minutes, so that browser's
  checks fail -- and it sends nothing -- until the window passes. Other tokens'
  budgets are untouched, and no proof reveals the token.

### Identity v2 and the secured connection (1.0.16)

For a token whose row holds a trust key, and an `origin` that names the
current Local Port, the same route answers
`{protocol, identity: 2, epoch, proof}`, where
`proof = b64(HMAC-SHA256(HKDF(K_root, "DOWNLOADPULSE_BROWSER/1|identity"),
canon("dp-identity-2", origin_c, token_id, epoch, nonce)))` and `origin_c` is
the canonical `http://127.0.0.1:<Local Port>` (§1). The same per-token limit
applies. The extension holding that connection's trust accepts only this
proof, at its own epoch:

- **proven** -- the connection is secured now, and sealed operations may go;
- **a correct v1 proof instead** -- this DownloadPulse no longer holds the
  connection's trust (restored from a backup, its key unrecoverable -- B2 --
  or rolled back to an older version): the extension marks it *trust lost*,
  ordinary operations continue, nothing that would be sealed is sent, and the
  popup says so (`popupSecureLost`) and offers **Secure connection** again
  where DownloadPulse advertises `trust`. DownloadPulse answers v1 for such a
  connection only because its key is unrecoverable
  (`accounts.browser_identity_proof`), and refuses it every sealed operation,
  plaintext too (`409 browser.trust.lost`, `browser_routes._secured`): a
  connection once secured is never taken as unsecured;
- **any other v2 answer** (another epoch, or a proof that is not this trust
  key's) -- `trust_failed`: something answers as a secured DownloadPulse but
  cannot prove this connection. Nothing is sent, and the popup shows it as
  **Secure connection can't be verified** (red; never "unreachable") with
  **Connect again**, which forgets the connection here without sending its
  token and starts a new secure pairing; the old entry is removed in
  **My Account › Connected browsers**;
- **anything else** (no answer, not DownloadPulse) -- unreachable; nothing is sent.

The popup's four states for a connection to DownloadPulse on this computer:
unreachable (no answer); awaiting secure enrollment (**Secure connection**,
`popupSecureOffer`); trust invalid or unavailable (lost: **Secure connection**
again, `popupSecureLost`; unverifiable: **Connect again**, `popupTrustInvalid`);
removed or revoked (the token refused: forgotten here, and said so).

**No plaintext fallback.** Once the extension holds a trust key for a
connection, every submission, links intent and sign-in answer to it goes
sealed or not at all (`securedConnection` throws `not_secured`; the send is
reported as "Not sent: this connection to DownloadPulse needs securing again.
Open the extension's popup to secure it."). A forced legacy pairing (a relay
stripping `enroll`) can only create a new, unsecured connection, to which no
sign-in goes; it cannot downgrade one already secured.

**Where the key lives.**
- *DownloadPulse:* `account_tokens.trust_epoch`, `trust_key` and
  `trust_enrolled_at`, on the browser token's own row in the 0600 database.
  `trust_key` is `K_root` **wrapped** (B2, operator option A):
  `w1.<b64 iv>.<b64 AES-256-GCM(W, K_root, aad=canon("dp-trust-wrap-1",
  token_id, epoch))>`, where `W` is the installation's 32-byte wrapping key in
  `browser-trust.key` beside the database (the data root): created on the first
  secured connection, written whole to a private scratch file (`O_EXCL`, 0600,
  fsync) and linked to its name, which never replaces an existing file, so
  concurrent first enrollments agree on one key; read with `O_NOFOLLOW` and
  refused unless owned by the running account with no group/other access
  (POSIX) and exactly its magic and 32 bytes. Missing, corrupt, loosened,
  linked or another installation's (`InvalidTag`) -- or no `trust_key` at all
  while `trust_epoch` is set (a restore) -- is `TrustUnavailable`: the
  connection stays secured and is refused everything sensitive until secured
  again (in place, `/trust/start`, or by connecting again). A transient read
  failure (EMFILE, ENFILE, EINTR, EAGAIN, ENOMEM, EBUSY, EIO) is `TrustBusy`
  instead: `503 browser.trust.busy` with `Retry-After`, never trust lost and never the
  v1 proof (corrective review F-3); a scratch copy a crash left is removed once
  a minute old. A wrapping key that
  cannot be made refuses the pairing (`account.browser_trust_unavailable`),
  never stores a key bare. Revocation nulls the columns in the same `UPDATE`
  that revokes. No route returns the key or `W`; the journal names the token's
  id and name only.
- *Extension:* `trust@<origin>` in the extension origin's IndexedDB:
  `{tokenDigest, tokenId, epoch, root}`, `root` a non-extractable WebCrypto key;
  deleted when the connection is removed.
- *Backups* (`services/backup.py`): a restore point never holds a trust key.
  `_sqlite_backup` copies the live database into a private scratch file in the
  data root (never the Backup Folder, whose permissions an Admin chooses),
  scrubs it there with `PRAGMA secure_delete=ON` (`scrub_trust`: `trust_key`
  set to `NULL`, wrapped or not; the epoch kept), writes the restore point's database from it with
  `VACUUM INTO` (a fresh file built from live rows only) and deletes the
  scratch files (review B1). A restore's staged copy is scrubbed the same way
  before it is activated (`_scrub_staged`), so a crafted upload can never install
  a trust key. After any restore, every secured connection is *trust lost*
  (its epoch without a key): refused every sealed operation, plaintext too,
  until its person secures it again (D-T6 as conditioned; B2). No backup -- of
  this version, or of an older one after a rollback -- holds `browser-trust.key`:
  v1.0.15's backup copies the database, `config.json` and `avatar.<ext>` by
  name, its Save Backup packages exactly the restore point's members, and no
  1.0.15 route reads a file from the data root (traced: GATE2-DESIGN.md
  §18.11; proven by running v1.0.15's own code, relay proof Q5).

**What the secured connection does not cover** (residuals, stated as such):

- **D-T7 (accepted, narrowed).** The browser token still travels in the
  `Authorization` header over plain HTTP on loopback, on every request. A
  program that reads it can use the ordinary, unsealed routes (§2d) as that
  browser: read its jobs' metadata (display names, source summaries without
  query or credentials), pause, resume, withdraw, answer a playlist selection,
  reorder its queue, disconnect it. The token alone cannot submit to a secured
  connection (a plain body is `409 browser.trust.sealed_required`), cannot
  open a sealed envelope, cannot answer a sign-in, and cannot forge an
  authenticated answer or an identity v2 proof.
- **Upgrade prompts a person did not start.** A token holder can start an
  upgrade (`/trust/start`), superseding a pending one (5 per token per 10
  minutes: denial of service only). If the person approves a **Secure a
  connected browser** dialog they did not start, that holder gains the
  connection's sealed authority. The person's own extension then fails closed:
  DownloadPulse now proves the connection at an epoch the extension does not
  hold, so the extension can't prove it and sends nothing more; its popup shows
  **Secure connection can't be verified** with **Connect again**. It does not
  secure that connection again in place, because `/trust/start` is itself
  behind the connection's proof. **Connect again** forgets it here and pairs
  anew; removing the old one in **Connected browsers** also ends the other
  holder's use. The same applies if an
  upgrade's commit answer is lost and not collected before the upgrade expires.
  The window says "Only connect a browser you started this from yourself,
  just now."
- **D-T9 (recorded).** Plain-HTTP servers on the person's network (after the
  extension's insecure-connection consent) are not secured. The extension never
  sends them a sign-in -- cookies (`signInMayTravel`) or typed answers
  (`signInMaySend`) -- but links, captured files and the token cross the
  network unencrypted, unprotected by the sealed channel.
- **D-T1 / D-T4 (ended in core 1.0.20).** Up to 1.0.19 the desktop application
  accepted plaintext `cookies` in a submission from an **unsecured** token (an
  older extension). From 1.0.20 it takes cookies only over a secured
  connection. A submission that brings any in the clear is refused before
  anything is admitted (409 `browser.trust.not_secured`), and an unsecured
  connection's session no longer names the `cookies` capability.
  - **What changes for whom.** Extensions 1.0.17 and earlier, connected to
    the desktop application. Those from 1.0.18 on already send no cookies to
    this computer over an unsecured connection.
  - **What an older extension does.** It reads the capability before it sends,
    so it sends the link without the sign-in and says so. One that still
    remembers the capability has its first send refused, forgets it, and
    works on the next. Links, files, controls and the listing are unchanged.
  - **What its person is told.** The older extension says that the download
    went without the sign-in; DownloadPulse's window says, when such an
    extension connects, that website cookies are not accepted and to update it.
  - **Order of updates.** Either side may be updated first. Extension 1.0.18
    or later with **Secure connection** brings sign-ins back.
  - **What remains.** A server installation cannot secure a connection and
    cannot see whether HTTPS ends in front of it, so it takes cookies as
    before; an extension older than 1.0.18 can therefore still send them in
    the clear to a loopback server installation (D-T8). An unsecured older
    extension's *typed* sign-in answers are still taken by the desktop
    application, in the clear: D-T4 covered cookies only.

  How it was scheduled: **Store condition met** (AUDIT-1.0.18 R2-D1, recorded 2026-12-18):
  the secure-pairing extension (1.0.18) is in both stores -- AMO approved it on
  2026-12-16 (`release-archive/release-1.0.16/STATE.md:204`) and it went live on
  the Chrome Web Store on 2026-12-16 (`release-archive/release-1.0.17/STATE.md:126-128`);
  the former reason "no store approval of 1.0.18" no longer holds. The former
  trigger, "the next minor release", has no meaning under 1.0.x numbering and is
  replaced: **the D-T4 legacy-cookie sunset is scheduled for core release
  1.0.20** (operator decision, 2026-12-22, AUDIT-1.0.19 A-D1; first scheduled
  for 1.0.19 on 2026-12-18). The current extension releases (1.0.20 onward) send
  cookies over the encrypted transport, which 1.0.18 introduced, on a secured
  connection; older clients are given more time to leave use
  naturally. Core 1.0.19 and earlier keep the legacy acceptance.
- **B2 (closed: operator option A).** A rollback of the desktop application
  to 1.0.15 keeps the `trust_*` columns, and 1.0.15's backup copies the database
  without scrubbing them -- but the trust key there is wrapped, and the wrapping
  key file is in no 1.0.15 backup or package. Trust survives the rollback and a
  re-upgrade on the same installation. Residual (out of scope, as below): a
  program running as the same OS account can read both the database and the
  key file. Windows and macOS file protection of `browser-trust.key` is part of
  the release-blocking S1-W / S1-M proofs.
- **Out of scope.** Programs running as the same OS account, or as
  administrator/root, can read the extension's and DownloadPulse's storage and
  memory. The sealed channel protects data between the extension and
  DownloadPulse only; it says nothing about what DownloadPulse does with it
  afterwards (sign-ins and cookies are still held in memory for their download,
  as before). It is not end-to-end beyond DownloadPulse.

## 2d. Sealed operations and authenticated answers (1.0.16)

A request from a secured connection is recognised by its token
(`browser_routes._secured`): such a request must carry `X-DP-Nonce`, a fresh
22-character request nonce of the extension's, which DownloadPulse's
authenticated answer is bound to (`400 browser.trust.nonce_required`
otherwise).

**Nonces.** `POST /api/browser/v1/trust/nonce` (the browser token; secured
connections only, else `409 browser.trust.not_secured`) → `{nonce,
expires_in: 120}`. Each nonce is held **in memory** only
(`browser_trust.NonceStore`), bound to the token and epoch, for 120 s, at most 32
outstanding per token (the oldest dropped). Opening an envelope pops its nonce
first, whatever the outcome, so it is never tried twice. A restart empties the
store: every envelope sealed before it is refused (fail closed). A new epoch, a
revoked token or another connection's nonce is refused alike.

**Sealed request.** The body is exactly `{"sealed": {v: 1, epoch, nonce, salt,
iv, ct}}` (for `jobs.input` the `sealed` object also names `resource`), nothing
else; `v` must be 1 and `epoch` the row's. The plaintext is the complete ordinary request body; the route opens it
and hands it **unchanged** to the same owner, so admission and acceptance are
the ordinary ones.

```
key = HKDF-SHA256(K_root, salt = 16 random bytes, info = "DOWNLOADPULSE_BROWSER/1|seal")
ct  = AES-256-GCM(key, iv = 12 random bytes, plaintext = JSON body,
      aad = canon("dp-seal-1", op, origin_c, token_id, epoch, nonce, method_path, resource))
```

`method_path` is the HTTP method and the request's path (`POST
/api/browser/v1/jobs/<id>/input`). DownloadPulse supplies `origin_c`, the
authenticated `token_id`, the row's `epoch`, the issued `nonce` and the actual
`method_path`, so a change of route, job, connection, epoch or operation fails
the AEAD. Every failure is one refusal, `400 browser.trust.refused`, naming
nothing; a secured connection's plain body is `409 browser.trust.sealed_required`.

| `op` | Route | Plaintext | `resource` | Answer |
|---|---|---|---|---|
| `jobs.submit` | `POST /api/browser/v1/jobs` | the whole submission: `idempotency_key`, `source` (links, magnet, or the `.torrent`/`.nzb`/`.meta4` bytes), `display_name`, `client_reference`, `cookies`, `referrer`, `acquisition_scopes`, `grouping`, `resource_addresses` (1.0.17) | `""` | `jobs.submit-receipt` (the job view) |
| `links.intent` | `POST /api/browser/v1/links/intent` | `{links}` | `""` | `links.intent-answer` (the ordinary intent answer; LI-A) |
| `jobs.input` | `POST /api/browser/v1/jobs/{id}/input` | `{challenge_id, generation, binding, method, <fields>}` | `challenge_id|generation` as the extension was shown it; after opening, the plaintext's own `challenge_id|generation` must equal it | `input-verdict` |

The idempotency key inside a sealed submission keeps a resend within the
nonce's lifetime idempotent. A sealed sign-in answer is a sign-in answer like
any other once opened: `ExternalClients.answer_input` → `submit_input`, with
the generation, binding and demand fences, held only in memory for that download
(INPUT_REQUIRED_LIFECYCLE.md).

**Authenticated answers.** To a secured connection these answers are
`{payload: "<JSON>", auth: {v: 1, epoch, mac}}` (`Secured.answer`), with

```
mac = b64(HMAC-SHA256(HKDF(K_root, "DOWNLOADPULSE_BROWSER/1|d2e"),
      canon("dp-d2e-1", type, origin_c, token_id, epoch, request_nonce, method_path, payload)))
```

where `request_nonce` is the request's `X-DP-Nonce` and, for a sealed request,
`"<X-DP-Nonce>.<the envelope's issued nonce>"` (AC-01 LI-A): the issued nonce is
inside the seal's AAD and used once, so an answer to one sealed request never
verifies for another spliced under its header.

| `type` | Route |
|---|---|
| `jobs.submit-receipt` | `POST /api/browser/v1/jobs` |
| `input-challenge` | `GET /api/browser/v1/jobs/{id}/input` (the complete public challenge: id, generation, reason, recipient, methods and fields, fingerprint, binding) |
| `input-verdict` | `POST /api/browser/v1/jobs/{id}/input` |
| `links.intent-answer` | `POST /api/browser/v1/links/intent` (LI-A) |

They are authenticated, **not encrypted**. The extension believes a receipt,
question, verdict or links intent only once its MAC verifies under the request
nonce it sent (and the issued nonce it sealed under); otherwise the send counts
as failed, the question is not shown, and nothing is sent after an intent.

**Ordinary (unsealed) routes**, for a secured connection as for any other,
with the bearer token and no authenticated answer (the D-T7 residual, §2c):
`GET`/`DELETE /api/browser/v1/session`, `POST /api/browser/v1/identity`,
`POST /api/browser/v1/application/show`, `GET /api/browser/v1/jobs`,
`GET /api/browser/v1/jobs/{id}`, `GET /api/browser/v1/telemetry`,
`POST …/jobs/{id}/withdraw`, `GET`/`POST …/jobs/{id}/selection`,
`POST …/jobs/{id}/controls`, `GET`/`POST /api/browser/v1/queue`, and the
pairing and `trust/*` routes themselves. None of them accepts or returns a
trust key, a typed credential, cookies or a submission's source body.

## 2e. What goes where (the extension's rule, 1.0.16)

| DownloadPulse reached | Connection | Submissions, links intent | Site cookies | Typed sign-in answers |
|---|---|---|---|---|
| desktop application on this computer, 1.0.16+ | secured | sealed | sealed | sealed |
| the same | unsecured (made before) | in the clear, as before | not sent | not sent |
| the same | trust lost (restored, or its key unrecoverable) or unverifiable | not sent until secured again; DownloadPulse refuses them (`browser.trust.lost`) | not sent | not sent |
| a loopback server installation, or a desktop application before 1.0.16 | unsecured (cannot be secured) | in the clear, as before | not sent (D-T2, D-T8) | not sent |
| a server over HTTPS | -- | over HTTPS, unchanged | over HTTPS | over HTTPS |
| a plain-HTTP server on the person's network (after consent) | -- | in the clear, unchanged (D-T9) | never sent | never sent |

The popup says, for a loopback connection that cannot be secured: "Sign-ins
and cookies aren't sent to this DownloadPulse from this browser. Update
DownloadPulse on this computer, or connect over HTTPS." For one that can be
secured and is not, it offers **Secure connection**, never as a prompt (D-T3).
The extension's disclosure changed with this (`CONSENT_VERSION` 4), so every
connection asks the person's agreement once more.

## 2f. The desktop window: the one place a pairing is approved (1.0.16)

A browser connecting to DownloadPulse on this computer is approved only in
the native window the supervisor launched, never in a browser tab, which
anything listening on this computer could serve or open.

- **The window's port is held for the whole run.** `supervisor.bind_window_socket`
  binds the window's `127.0.0.1` port (the remembered one if free, else any)
  before the backend starts -- `SO_EXCLUSIVEADDRUSE` on Windows, no
  `SO_REUSEPORT` on POSIX -- and the supervisor keeps its own copy of the
  listening socket until the run ends. The backend inherits it
  (`DOWNLOADPULSE_DESKTOP_SOCKET`; `desktop_serve` runs uvicorn on it). From the
  first moment the window could load anything to the run's end, no other
  program can bind that port: a window whose backend is gone waits on a socket
  nobody answers, never on another listener.
- **A single-use ticket per shell launch.** The supervisor draws a 128-bit
  ticket, gives it to the backend on its private control channel (op
  `window_ticket`), and launches the shell at
  `http://127.0.0.1:<port>/#dp-window=<ticket>` (`shell_argv`; the fragment is
  never sent to a server). The page reads it, removes it from the address
  (`history.replaceState`) and redeems it: `POST /api/desktop/window/session`
  `{ticket}` → `{credential}` (`Cache-Control: no-store`). The ticket is good
  for 60 s (`WINDOW_TICKET_SECONDS`) and for one redemption; redeeming it
  issues a fresh 256-bit credential. A wrong ticket consumes nothing; a new
  launch's ticket ends the previous credential. Refused: `403
  desktop.window_credential`.
- **Redemption admission** (`desktop_listener.window_session_request`; its
  header checks before the ticket is looked at; review S6): a direct request to the window's
  own address, not through Local Port's relay and without forwarding headers
  (`window_request`); `Host` exactly `127.0.0.1:<window port>`; `Origin`, when
  sent, exactly `http://127.0.0.1:<window port>`; `Sec-Fetch-Site`, when sent,
  `same-origin`; and on Linux and macOS the peer check below. A page the person has open
  elsewhere, rebinding a name to `127.0.0.1`, names another `Host` or `Origin`.
- **The credential** lives only in the window origin's `sessionStorage` (the
  origin includes the port) and is sent only as the `X-DP-Window` header of the
  window's own same-origin `fetch` calls, with `redirect: "error"` -- never a
  cookie (cookies are not port-isolated), a URL, a form or an event-stream
  address.
- **Window-only routes** (`_require_window_credential`: `window_request` and a
  valid `X-DP-Window`): `GET /api/desktop/browser-pairings` (`{pairings: [{ref,
  kind: pairing|upgrade|legacy, client_name, numbers | code, requested_at}]}`:
  never a device code, key or token), `POST /api/desktop/browser-pairings/{ref}/approve`
  `{label}` and `…/deny`. The window polls the list every 2 s and asks about
  each pairing in turn: numbers for a secure pairing or upgrade, the code for a
  legacy one.
- **Linux: the peer's account.** Another account can read the shell's command
  line, ticket included (`/proc/<pid>/cmdline`). So the redemption also
  requires that the connection's client end belongs to this backend's account:
  `peer_owner_uid` reads `/proc/net/tcp` and `/proc/net/tcp6` for the one
  ESTABLISHED row whose local address is the request's client and whose remote
  address is this server (the client's socket; DownloadPulse's own accepted
  socket is the reverse row and is never matched -- review S4). Zero rows,
  several, or an unreadable table refuse; the row's UID must equal the
  backend's own.
- **macOS: the peer's account too (S1-M, 2026-12-15).** `/bin/ps` is setuid
  root, so every account reads every other's command lines, ticket included
  (shown on macOS 27.2.1). `darwin_peer_is_own_account` runs `/usr/sbin/lsof`
  (not setuid: as this account it inspects only this account's processes;
  `-a -u <own uid>` besides) for the client's port and requires the socket
  listed exactly as `client->server` (DownloadPulse's accepted socket is the
  reverse and never matched). WKWebView's connections come from its
  `com.apple.WebKit.Networking` process, which runs as the same account.
  Nothing listed, lsof missing, failing or past its 5 s limit refuse.
- **Windows: the command-line premise holds (2026-12-15; the rest of S1-W is separate).** `window_peer_is_own_account`
  returns true there: a non-admin account cannot open another account's
  process for `PROCESS_QUERY_INFORMATION | PROCESS_VM_READ`, which reading a
  command line needs (shown on Windows NT 10.0.26100: 4 of 101 processes
  openable, all its own). An administrator can, as on every platform.
- **Order.** The route checks the headers, then that the ticket is the
  outstanding one (without redeeming it), and only then the peer's account, in
  a thread: no caller without the ticket makes the backend run lsof.
- **Not covered.** A general TCP relay this account runs (`ssh -L`, a local
  proxy) passes the peer check, as any same-account program does.
  A process of the same account can read the ticket and
  redeem it first; the window then holds no credential and asks nothing
  (fail closed). There is no fallback to an unauthenticated approval anywhere.

## 2g. Mixed versions (1.0.16)

| Extension / DownloadPulse | Existing connections | New connections |
|---|---|---|
| new / new desktop | work; sign-ins and cookies withheld until **Secure connection** (once, in place, same token, new epoch) | secure pairing (§1) |
| older (1.0.17 and earlier) / new desktop | work as before: identity v1 answered (unsecured tokens only); from core 1.0.20 no cookies are taken from them (D-T4, §2c): the link goes without the sign-in, and the extension says so | the older extension opens a tab, which refuses approval ("Approve this browser in the DownloadPulse window."); the window shows a legacy dialog with the `XXXX-XXXX` code; the token is collected in the clear; the connection stays **unsecured**. An older extension cannot pair securely or secure a connection |
| new / older desktop (1.0.15 and earlier) | work; on loopback no cookies or typed sign-ins (D-T2); the popup says to update DownloadPulse | `enroll` is ignored: a legacy pairing, unsecured; "Secure connection" is offered once DownloadPulse is updated |
| extension rolled back (new → older) | the older extension still finds its `identity@` record and asks for a proof; for a secured token DownloadPulse answers only v2, which the older extension cannot check, so it counts the server as unreachable and sends nothing; remove and pair again (legacy) | legacy pairing |
| new / desktop rolled back to 1.0.15 | 1.0.15 answers only v1: the extension treats each secured connection as *trust lost*: ordinary operations continue, no submission, links intent, cookie or sign-in is sent; remove and pair again to send. See also B2 (§2c), open | legacy pairing, unsecured |
| new / loopback server installation | unsecured: ordinary use and submissions; no sign-ins (D-T8); use HTTPS | legacy tab pairing (the tab approves on a server), unsecured |
| new / server over HTTPS | unchanged | unchanged (tab) |
| new / plain-HTTP server on the network | unchanged (D-T9) | unchanged (tab) |

The extension needs Chromium 133 or later (X25519 in WebCrypto) from 1.0.16;
its Firefox minimum (140; Android 142) already covers Firefox's X25519 (130).

### Mixed versions: DownloadPulse 1.0.17 and extension 1.0.19

| Extension / DownloadPulse | Naming context (`resource_addresses`) | Kept history (§2h) |
|---|---|---|
| 1.0.19 / 1.0.17 | sent for a redirected browser download, when valid (§2a) | kept and restored by account correspondence |
| 1.0.19 / 1.0.16 and earlier | never sent: no `resource_naming` | none kept or restored: no correspondence |
| 1.0.19 / 1.0.17 rolled back to 1.0.16, capabilities read before | the first such send is refused (`invalid_request`, unknown field), the session read again, and the same send made once without it; later sends without it | the held correspondence is dropped at the next successful session read; nothing restored (§2h) |
| 1.0.18 and earlier / 1.0.17 | never sent (not known to it) | none: an older extension keeps no history |
| 1.0.19 / any, Firefox | never sent (no first address) | as for Chromium |

## 2h. Account correspondence and the extension's history (1.0.17, AUDIT-1.0.17 R2-1/R2-2)

The extension keeps, in its own storage, a removed connection's sent-download
history and shows it again when the same account of the same DownloadPulse is
connected again (extension 1.0.19). This section names what links the two.

- **What it is.** `accounts.correspondence`: each account row's own opaque
  value, 128 cryptographically random bits (`secrets.token_urlsafe(16)`, 22
  base64url characters). It is made once, by the account owner
  (`auth.accounts`), when the row is created. A row from before 1.0.17 gets its
  value once, from the schema pass's backfill (`_initialize_correspondence`).
  The value is never derived from a name, an id, a time, a credential or a key.
- **Lifetime.**
  - Unique (a partial unique index).
  - Fixed: a trigger refuses any change to a value once set, including
    clearing it.
  - It survives renames, username and password changes, token issue and
    renewal, re-pairing, restarts, merges into or out of other accounts, and
    anything else that keeps the same row.
  - A new row has a new value. That covers a deleted account created again, a
    newly initialized database, and the default accounts of another
    installation, or of the same installation initialized again.
- **Backups.**
  - A restored backup brings back its rows' own values.
  - A backup from before 1.0.17 carries none. Its accounts get new values on
    the restore's staged upgrade (`services.backup` `_UPGRADABLE_SCHEMAS`), and
    no value is taken over from the accounts being replaced.
  - A database wipe keeps the accounts, and so keeps their values.
- **Lineage, not uniqueness of copies.** The value is the durable identity
  lineage of an account row. A copy of a database, such as the same backup
  restored on two installations, carries the same values. Correspondence does
  not tell two copies of one backup apart, and nothing claims it does.
- **Projection.**
  - Only `GET /api/browser/v1/session` names it, as
    `account.correspondence`, and only for the token's own (effective) account,
    with `capabilities.account_correspondence: 1`.
  - The session answer is an ordinary, unsealed route on every connection,
    secured or not (§2d "Ordinary (unsealed) routes"). It carries no
    authenticated answer, so the value's integrity is only that of the
    bearer-authenticated request and its transport: HTTPS to a server, and
    loopback or plain HTTP otherwise (the D-T7 residual, §2c). Nothing about
    the sealed operations changes.
  - No other browser route, account listing or journal entry names it.
  - Admin backup packages carry every account's value, because they carry
    every account row (`GET /api/admin/backups/{id}/package`,
    `…/package/save`). That is what lets a restore preserve values.
  - An Admin restore installs the backup's values as restored state: the
    backup's own database file replaces the live one (`services.backup`, the
    staged swap), so the values are whatever that file holds. The restore's
    schema check (`_fingerprint`: table/column pairs and migration markers, plus
    `integrity_check`) does not cover indexes or triggers, and nothing compares
    the values with the database being replaced. The unique index and the
    fixed-value trigger are created at start-up only if absent (`IF NOT EXISTS`,
    `auth.accounts`), so a crafted file can carry its own objects of those names
    and defeat both; the trigger in any case only refuses later changes to a
    row and plays no part in a restore. An Admin who restores a crafted backup can therefore give an
    account another account's earlier value. A browser profile holding that
    earlier account's local history would then show it to the new account.
    This lies within the Admin's authority over the whole database, as any
    restored row does.
- **Not a credential.** It is not an authentication credential, a pairing
  proof or an authorization. No route takes it as proof of authority, and
  presenting it proves nothing (as a bearer it is `401`). Every
  authentication boundary is unchanged.
- **The extension.**
  - History is kept and restored only by origin plus correspondence (key
    `accountHistory@<origin>#<correspondence>`), never by display name.
  - It takes a correspondence only from a DownloadPulse that says
    `account_correspondence: 1`, and only in its 22-character form.
  - A DownloadPulse that names none (1.0.16 and earlier) gets no history kept
    or restored.
  - Each successful session answer to the connection's own token reconciles
    the value the connection holds. Each popup opening triggers one through
    the appearance refresh. An answer to a token the connection no longer
    holds changes nothing, and an unavailable answer is no evidence of
    anything.
    - A connection holding no value learns the one the answer establishes.
      This covers connections saved by an earlier build, or by a DownloadPulse
      updated since.
    - An answer that establishes none drops the held value: the capability is
      absent (DownloadPulse rolled back), or the value is not in its form.
      Nothing is then restored through a cached value, and the value is
      learnt again once it is named.
    - An answer that names another value is never adopted. A browser token
      keeps working across a restore, because only trust keys are scrubbed,
      while a backup from before 1.0.17 gives its accounts new values. In
      that case the held value is dropped and the connection is withheld: no
      history is kept, restored or learnt for it until it is paired again
      (pairing saves a new record).
    - History stays eligible until the first such answer.
  - History kept by an earlier 1.0.19 candidate, keyed by display name
    (`history@`), is never shown again, because nothing can tell whose it was.
    It only ages out under the bound on removed connections (three).
- **Renewing a saved address as another account (R2-2).**
  - The popup's Add server for an address already saved replaces that
    connection. When the new token's account is not provably the same one
    (both correspondences equal), the outgoing account's state leaves first.
    It is kept only as that account's own history, and its listed downloads,
    cursors, notifications seen, queue order, cleared marks and popup focus
    are dropped, exactly as a removal drops them.
  - Writes still under way for the outgoing token find the new token and write
    nothing. That includes a download notification from a listing read with
    the outgoing token: it is neither raised nor marked seen (the
    extension's `monitor.ts` `notify`).
  - A DownloadPulse that names no correspondence cannot vouch for the account,
    so its renewals are always handled as another account.
  - The same account renewed keeps its state.
- **Mixed versions.**

  | Extension / DownloadPulse | History |
  |---|---|
  | 1.0.19 / 1.0.17 | kept and restored by correspondence |
  | 1.0.19 / 1.0.16 and earlier | neither kept nor restored; the extension otherwise works as before |
  | older extension / 1.0.17 | ignores the new field and capability (the older extensions keep no history) |

## 3. Disconnecting

| Who | Route |
|---|---|
| The person, their own browsers | `GET /api/account/browsers`; `DELETE /api/account/browsers/{token_id}` |
| The browser itself (the extension's Disconnect) | `DELETE /api/browser/v1/session`: the token carrying the request is revoked, journaled as by its owner |
| An Admin, anyone's | `GET /api/accounts/{id}/tokens` (each row names its `kind`); `DELETE /api/accounts/{id}/tokens/{token_id}` |

Revocation is immediate (`401` on the next call). The work the browser sent is
untouched. A person's route finds only their own browser tokens: another
account's token, or an Integration token, is `404`. Nobody creates a browser
token for someone else; only the person's own approval does.

The journal records `administration.browser_connected` (account, token id and
name, requesting address) and `administration.browser_disconnected` (by its
owner or by an Admin), and (1.0.16) `administration.browser_secured` when an
existing connection is secured in place. No event holds a secret. Revoking a
browser token also clears its trust key (§2c).

## 4. Origins

An extension's background sends its own origin (`chrome-extension://…`,
`moz-extension://…`). The general web-security boundary admits such an origin
**only under `/api/browser/v1/`**, where no route accepts an ambient
credential. Pairing start and poll take no credential, and every other route
there admits only a browser token sent as `Authorization: Bearer`. A web
page cannot claim an extension origin, and outside this prefix an extension
origin is refused as any foreign origin is. The person-facing routes live
under `/api/account/` and keep every ordinary protection: session, CSRF and
same origin.

An extension must call this server with `credentials: "omit"`. If a session
cookie rides along, the session is what authenticates the request, and it is
refused here (`403`).
