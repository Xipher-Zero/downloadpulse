# AllDebrid Dynamic Supported-Host Runtime State

AllDebrid's account host inventory is the provider-owned source of its HTTP(S) `SPECIALIZED` applicability. Native AllDebrid semantics terminate under `backend/providers/alldebrid/`; the universal runtime-state, classifier and routing layers remain neutral.

## Native source and provider boundary

`backend/providers/alldebrid/host_runtime.py` owns the authenticated maintenance path for `v4.1/user/hosts` and the complete interpretation of its native payload.

The provider keeps distinct:

- **Structural support** — validated domains plus native URL regexp semantics; this determines whether the concrete request may become a neutral specialized claim.
- **Current host availability** — optional native `status`; temporary unavailability does not erase structural support.
- **Provider health** — the neutral registry health concept; one unavailable host does not make AllDebrid globally unhealthy.
- **Account facts** — quota/limit fields remain provider-local and do not become universal routing policy.

Native `regexps` (plus the supported singular compatibility form) are validated, compiled and evaluated only inside AllDebrid. A domain-boundary check occurs before a native regexp match can become a canonical exact-host/scheme applicability result. The classifier/router never receive or execute native regex syntax.

## Neutral persistence and last-known-good

AllDebrid persists its validated snapshot through the neutral provider runtime-state facility:

- integration id: `alldebrid`
- state key: `supported-hosts`
- schema marker: `alldebrid-supported-hosts-v1`
- payload: deterministic provider-owned bytes
- freshness metadata: neutral timestamps
- replacement: generation-guarded atomic replace

`backend/integrations/runtime_state.py` owns only storage mechanics and neutral metadata. It never parses AllDebrid payloads.

A new snapshot replaces the previous generation only after successful fetch, validation and persistence. Initial refresh failure with no snapshot leaves no fake usable state. A later refresh failure leaves the previous valid LKG generation intact. Corrupt/incompatible retained payloads expose no claims until maintenance obtains a valid replacement.

The provider snapshot contains no API key, authorization header, submitted HTTP credential, signed transfer URL or auth challenge secret.

## Refresh policy

Host inventory refresh is maintenance work, never transfer submission.

An enabled AllDebrid provider refreshes when:

- no usable snapshot exists;
- the retained snapshot reaches its provider-defined freshness boundary (currently approximately 24 hours);
- AllDebrid transitions from disabled to enabled.

A fresh snapshot is restored on startup without an immediate host-inventory fetch. A stale but structurally valid LKG snapshot may reconstruct claims according to the established provider policy while normal maintenance independently refreshes it.

Refreshes are serialized. Neutral generation checks prevent a slower writer from overwriting a newer successful generation, and provider-local retry cadence prevents the application maintenance loop from creating a refresh storm after failure.

Disabling AllDebrid removes it from routing eligibility and stops maintenance activity without deleting retained runtime state. Re-enabling can restore retained claims and independently schedules refresh according to provider policy.

Ordinary supported/unsupported URL admission, magnet admission, torrent admission, provider selection and resolution perform zero host-inventory calls. Routing consumes only already-exposed neutral applicability.

## Routing relationship

For a concrete URL structurally supported by the current usable AllDebrid snapshot:

1. AllDebrid's request-aware applicability evaluates its provider-local domains/regexps.
2. AllDebrid exposes a neutral `SPECIALIZED` exact-host/scheme result.
3. General HTTP & HTTPS independently exposes `GENERIC` HTTP(S).
4. The neutral registry suppresses generic providers because a matching specialized provider exists.
5. Existing neutral same-class selection policy applies.

For an unclaimed URL, AllDebrid exposes no specialized result and General HTTP & HTTPS remains eligible when enabled.

Missing state or an initial refresh failure does not make the classifier understand AllDebrid failure state; it simply means AllDebrid has no specialized claim to expose. A failed refresh with valid LKG leaves the previously exposed provider claims intact. The classifier/router do not inspect timestamps, current host availability, quota/account fields or refresh errors.

Magnet/torrent eligibility remains an independent static provider capability and is not gated by dynamic URL host state.

AllDebrid's own delayed-generation address (`https://api.alldebrid.com/v4/link/delayed?id=…&link=…`, `providers/alldebrid/client.py` `delayed_address`) is claimed by AllDebrid whatever the host snapshot holds, with `READY` readiness: it is the address of the member a delayed generation decomposes into (below) and is not expected as a submitted link (one that is would be read as such a member), and early identification never asks about it.

## Delayed link generation

`link/unlock` may answer a hoster link with the id of a generation AllDebrid runs instead of a link (`delayed`). The provider never waits for it inside a call (DP 1.0.18 C2; the former in-call loop of 120 × 5 s held a global resolution slot, the execution-cycle lock on refresh, and the admitted application operation for up to ten minutes):

- **Resolution.** `resolve` returns `PREPARING` with a provider-owned resource whose context carries the generation id, the hoster link, the deadline (ten minutes from that unlock) and the file name/size the unlock reply asserted (else the request's name). Core persists it and observes it on its ordinary resource-poll cadence (`resource_poll_interval`); each `observe` is one `link/delayed` read. Pause, cancellation and restart are core's, between polls; a restart or retry reads the same persisted id, never unlocks again.
- **Outcomes** (`providers/alldebrid/translation.py`, `delayed_status` / `delayed_generation_error`): status 2 with a link is `AVAILABLE`; status 3 is `RESOLUTION_FAILED`, the deadline `RESOLUTION_TEMPORARILY_FAILED`, an id AllDebrid no longer knows (`DELAYED_INVALID_ID`) `CANDIDATE_EXPIRED` — all `AFTER_RERESOLUTION`, so only a new resolution unlocks again. Nothing falls to the unmapped path.
- **Selection.** The generation's observation carries a one-entry `FileManifest` (its one file, named and sized exactly as the member below) from `PREPARING` on, so an interactive submission (the web UI's default) settles as a single file at once; the member fans out in the same pass that sees the link generated, with no manifest-acquisition grace.
- **Member.** An available generation's manifest is its one member, addressed by its delayed address and placed as the whole resource (`<download-root>/<name>`). Resolving the member reads `link/delayed` once; the candidate keeps the hoster as its source identity and the member address as its refresh identity. If AllDebrid no longer knows that generation or reports it failed, the member is answered with its durable form only — transient execution material and the refresh identity, exactly as `identify` describes a hoster link — with no unlock: core issues the material when the member executes (`refresh`), and a delayed answer then waits in core's refresh preparation (below), bounded by its deadline, never by the member's resolution retries (DP 1.0.18 L1, C2 review N-r2-2). A delayed generation leaves nothing on the account, so its cleanup is a no-op.
- **Refresh (DP 1.0.18 L1).** A refresh (execution-time recovery, or the issuance of transient material at dispatch) re-unlocks the hoster link once. An immediate link is the refreshed candidate, as always. A delayed answer is the core refresh-preparation fact (`CandidateRefreshContinuation`, `docs/internal/architecture/UNIVERSAL_TRANSFER_CORE.md` "Refresh preparation"): `PREPARING` on the generation's resource with AllDebrid's ten-minute bound (`preparation_deadline_seconds`). Core persists it on the artifact's own recovery state, releases every lock, slot and execution, and at its resource-poll cadence hands the same resource to `refresh_prepared` — one `link/delayed` read, never another unlock — until the generated link replaces the expired one on the same artifact (same id, destination and material; the download continues), AllDebrid ends the generation (status 3 `RESOLUTION_FAILED`, unknown id `CANDIDATE_EXPIRED`), or core's deadline passes (`RESOLUTION_TEMPORARILY_FAILED`/`AFTER_RERESOLUTION`, origin core). Restart, provider re-instantiation, Pause/Resume and an operator Retry continue the same generation (a Retry that re-resolves the root after a failed refresh, answered delayed, becomes the existing artifact's preparation too: `resolve`'s delayed answer carries the same bound, so the materialized root is never decomposed into a second artifact; a root switched or rerouted to AllDebrid whose unlock answers delayed waits as its own preparation and lands the generated link on its existing file through the ordinary switch landing or in-place rebuild); the provider itself remembers nothing between calls, so another transfer resolving the same link is never answered from it (C2 review N-r2-1). While it waits the file shows the existing "Waiting for provider" state.
- **Stalled Timeout.** A pending generation reports no byte progress, so an operator Stalled Timeout shorter than ten minutes (disabled by default) ends it as `TRANSFER_STALLED` before the provider's own bound — core's ordinary preparation-stall rule.

No recorded AllDebrid `link/delayed` answer is archived in this repository; the status/`time_left`/`link` shape is the one AllDebrid documents. Test fixtures assert that shape only — not a polling interval and not identity fields on the delayed `link/unlock` reply.

## Provenance, settings and presentation

The AllDebrid Enable control in Sources & Providers updates the canonical backend provider enablement used by the registry. There is no frontend-only enablement path and disabling the provider does not destroy its runtime snapshot.

When AllDebrid is actually selected, route/candidate/executor provenance is persisted by the neutral repository. Historical AllDebrid delivery remains historical AllDebrid delivery after restart or later changes to host inventory/configuration. Recent Activity, Downloads and Details consume that durable history; they do not classify the URL again.

AllDebrid host inventory itself is not exposed as a user-facing host list/quota surface by this runtime.

## Security boundary

A specialized AllDebrid claim is a routing fact, not destination trust. DNS/egress controls, redirect policy, TLS/SNI validation, signed-source sanitization, credential secrecy, filesystem ownership and executor authorization remain mandatory after provider resolution.

No AllDebrid hostname list, native alias, native regexp, native availability/status, native payload schema or endpoint semantics belongs in the universal classifier/core.

See [PROVIDER_APPLICABILITY.md](PROVIDER_APPLICABILITY.md) and [UNIVERSAL_TRANSFER_CORE.md](UNIVERSAL_TRANSFER_CORE.md) for the neutral routing and core ownership map.
