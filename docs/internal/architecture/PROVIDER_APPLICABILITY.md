# Provider Applicability and Deterministic Routing

The architecture has one provider-neutral path from HTTP(S) request structure to deterministic provider selection. Canonical applicability mechanics live in `backend/transfers/applicability.py`; `backend/transfers/registry.py` owns routing candidate construction and same-class selection; providers own the facts they expose.

## Ownership boundary

The applicability layer understands only canonical request structure and neutral provider facts:

- normalized URL scheme, hostname and port;
- static request types;
- enabled candidate descriptors;
- `SPECIALIZED` and `GENERIC` applicability;
- exact-host/domain-scope claims;
- opaque provider IDs.

It contains no provider-specific host lists, provider-native payload parsing, TTL/freshness policy, host availability, API endpoint semantics or provider-name routing branches.

Providers may expose a static `ProviderApplicability` or request-aware applicability through the neutral provider contract. Runtime-derived providers validate and interpret their own opaque state first, then emit only canonical applicability. The classifier and registry never read `ProviderRuntimeStateStore` payloads.

Routing performs no network I/O. It does not probe origins, contact provider APIs, refresh inventories or contact executors. Provider maintenance owns dynamic refresh independently of request submission and initial routing.

## URL applicability view

URL classification uses `urllib.parse.urlsplit` to derive a routing-only normalized view. Hostnames are parsed rather than substring-matched, trailing DNS root dots are normalized, DNS names are IDNA/case normalized, IP literals are canonicalized, and explicit ports remain separate from host matching. Userinfo is not hostname material. Malformed or hostless URL-shaped requests produce no URL provider match rather than crashing routing.

This parsing does not rewrite the endpoint that later reaches the provider/executor. Paths, percent encoding, query order and signed capability material remain candidate/execution concerns. A provider with native path/query semantics may evaluate them inside its own request-aware applicability source and expose only the resulting neutral claim.

## Applicability classes

`GENERIC` means a provider accepts a URL scheme generally. General HTTP & HTTPS declares `http` and `https` generic applicability.

`SPECIALIZED` means a provider explicitly claims the concrete resource relationship. AllDebrid derives such claims from its own validated host inventory and native regexp semantics inside `providers/alldebrid/`.

Exact-host/domain matching remains boundary-safe: lookalike suffixes do not match, and IP literals cannot accidentally participate in DNS suffix logic.

## Deterministic routing

`IntegrationRegistry.eligible_providers()`:

1. excludes disabled, explicitly unhealthy, capability-incompatible and request-type-incompatible providers;
2. obtains each surviving provider's neutral applicability;
3. classifies the request;
4. suppresses all matching `GENERIC` providers when at least one matching `SPECIALIZED` provider exists;
5. applies the existing neutral preferred-provider, descending-priority and stable-ID ordering within the surviving class;
6. applies the operator's configured premium provider priority (`IntegrationDescriptor.preference`, 0 highest to 100 lowest, from `IntegrationSettings.preference`; WS3.1): providers that have one and are comparable -- the same explicit-choice, conditional, specific and request-kind priority tier -- exchange the positions they already hold, lowest number first, equal numbers keeping their established order. A provider without one (Usenet, every network source) keeps its exact place, and all-equal values change nothing. Read-only availability then prefers READY competitors exactly as before (`availability_orders`, BitTorrent-class roots only; the unresolved-entitlement fence and an explicit choice unchanged).

This one ordering serves first resolution, recovery and failover alike (`_provider_selection`); nothing else sorts providers.

The class decision is a filter, not provider-specific priority code. Registration/import/hash order is not policy.

If no provider survives, routing returns the canonical non-retryable `UNSUPPORTED_REQUEST` before provider resolution begins. Unsupported routing therefore creates no fake provider attempt, consumes no provider retry budget, starts no executor/aria2 work, opens no authentication interaction and performs no host refresh.

## Account entitlement

An account-backed provider (AllDebrid, Real-Debrid, TorBox, and any future one)
has a fourth, separate dimension: what its CURRENT account may begin. It is the
optional neutral `EntitlementSource` contract (`transfers.entitlement.ProviderEntitlements`:
readiness, effective request classes, service class, degraded, authoritative
expiry, display plan), narrowed per request through `RequestEntitlementSource`
where only the provider can read the request (AllDebrid's free/premium host
types). The registry intersects it for NEW acquisition only:

- known not entitled -> the provider leaves the competition before
  classification, exactly like an exhausted one, and no provider call is made.
  It is a readiness failure, not a lost claim: it still counts as the URL's
  specialized claimant for the submission's route authority
  (`IntegrationRegistry.collection_route_authority`), so it never reopens
  generic fallback; another entitled specialized claimant still takes the root,
  and with none the root fails with its recorded routing decision naming the
  claimant `not_entitled`;
- unresolved (no current or last-known-good account truth) -> it stays in the
  competition, and when it would be selected the decision is premature
  (`ApplicabilityUnresolved`), so no lower or generic fallback wins while
  account truth is merely unknown;
- connection failed (no credential, credential refused) -> health, not
  entitlement: the provider competes as it always did and its ordinary failure
  takes the established path;
- a provider without the contract (or with `entitlements = None`) behaves
  exactly as before.

A bound route, its continuation and a member of a route that already exists are
never new acquisition (`provider_for(..., acquisition=False)`): entitlement
never erases ownership or blocks observation and cleanup. `IntegrationDescriptor.request_types`
stays the static implementation capability and is never mutated by account state.

The one account owner per provider is `integrations.account_entitlement.AccountEntitlementMaintenance`:
it restores last-known-good facts persisted under the credential's scope
(`integrations.runtime_state.credential_scope`/`ScopedRuntimeStateStore`, the
generalized scope AllDebrid's host inventory already used), refreshes on its
own cadence, adopts facts a status probe already fetched, records a
provider-proven definitive refusal as a durable contraction of exactly the
refused classes (lifted when account truth changes), and derives entitlement
at the instant it is read -- so a known expiry binds even when every refresh
fails. Every change wakes routing (`notify_applicability_changed`) and the
status presentation (`notify_status_changed`). Native plans, account types and
refusal codes stay in each provider's `account.py` translation.

## Current production matrix

| AllDebrid | HTTP & HTTPS | AD-supported URL | Unrelated HTTP(S) URL |
| --- | --- | --- | --- |
| enabled | enabled | AllDebrid | HTTP & HTTPS |
| disabled | enabled | HTTP & HTTPS | HTTP & HTTPS |
| enabled | disabled | AllDebrid | unsupported |
| disabled | disabled | unsupported | unsupported |

These provider names are today's production participants; the universal rule remains specialized-set precedence over the generic set.

Once a submitted link has an enabled specialized claimant, a later provider/execution failure, readiness failure (unhealthy, not entitled, exhausted) or availability change (disabled afterwards) never resurrects a generic provider for it: the submission's route authority (below) is decided from claim existence before any route attempt and then persists. Specialized-to-specialized failover after exhaustion is unchanged.

## Runtime-derived claims

AllDebrid host maintenance retrieves and validates native host data, persists its LKG representation through the neutral runtime-state store and exposes neutral specialized applicability. Missing state produces no invented claim. A valid stale LKG can remain usable according to AllDebrid's provider-local policy while maintenance refreshes it. The router does not inspect timestamps, native availability, quota, native status or runtime-state bytes and never triggers refresh on submission.

Disabling a provider removes it from eligibility without deleting its retained provider runtime state.

Magnet/torrent capabilities remain static request-type declarations and do not acquire HTTP(S) specialized/generic precedence.

Torrent cache presence is not applicability. The provider-neutral `CachePresence` fact (`HIT`/`MISS`/`UNKNOWN`) is a durable historical observation recorded with the resolution result and presented by Route History; it does not enter classification or provider selection, and static magnet/torrent capability routing is not repurposed into cache policy. A future availability/preflight policy would consume the same neutral fact through one core owner (see `docs/internal/ROUTE_PROVIDER_PROVENANCE.md`).

## Provenance and presentation

Durable provider/candidate/executor provenance is part of the production architecture. Historical route identity is persisted at the attempt/execution boundary and is never inferred from current URL applicability. Recent Activity, Downloads and Details consume backend provenance projections; presentation does not classify or route.

Provider enablement is exposed through the Sources & Providers settings UI and round-trips through the canonical backend integration configuration. There is no frontend-only enablement mechanism.

## Security boundary

Applicability is not trust. A specialized match never bypasses DNS/egress protection, redirects policy, TLS/SNI verification, credential secrecy, signed-source sanitization, filesystem ownership or execution authorization.

See [UNIVERSAL_TRANSFER_CORE.md](UNIVERSAL_TRANSFER_CORE.md) for the core ownership map and [ROUTE_PROVIDER_PROVENANCE.md](../ROUTE_PROVIDER_PROVENANCE.md) for route provenance.

## Explicit applicability contract

Every production provider that participates in neutral routing declares applicability explicitly. Missing applicability is not a compatibility signal and does not make a provider eligible for URL routing. Providers with intentionally empty neutral applicability use an explicit `ProviderApplicability()` value; protocol-generic providers declare generic schemes; specialized providers declare provider-owned claims translated into neutral facts.

**Member claims (AUDIT-1.0.18 R1-1).** A provider that addresses the members of its own resources by an address of its own declares that claim as `ProviderApplicability.member_hosts`, never as `specialized_hosts`. The registry holds a member claim only for a request that same provider's manifest produced (`TransferRequest.producer`, recorded by core at decomposition in the member's row, never in the request), where it becomes a `SPECIALIZED`, `READY` claim; for any other request -- a submission, or another provider's member such as a metalink's -- the registry drops it before classification and the request meets the provider's other facts as an ordinary link (`IntegrationRegistry._member_provenance`; `UNIVERSAL_TRANSFER_CORE.md` "Member-address provenance", with its known limits). The classifier itself never sees `member_hosts`.

The classifier remains provider-name-neutral. Static magnet/torrent capability routing remains separate. For a new URL route, SPECIALIZED matches suppress GENERIC matches. After a provider is selected, ordinary retry remains bound to that provider and does not rerun global applicability selection. Only a provider exhausted under policy (`ROUTE_PROVIDER_PROVENANCE.md`, provider failover after exhaustion) leaves the competition for the current routing campaign; it is removed before classification, so the remaining providers are classified afresh and GENERIC participates once no remaining SPECIALIZED provider claims the request. A request whose direct-link submission specialized authority owns (`torrents.collection_route_authority`) is the exception: an authoritative SPECIALIZED claimant of any root -- of a submission of one root or of many -- closed generic competition for every root of the submission, so each root -- first and after an exhaustion or a decline -- is judged only among its own remaining SPECIALIZED claimants and never reopens GENERIC; with none left (or none ever), the request fails truthfully as unsupported, and one whose only remaining claimants are unhealthy waits (held). The authority names no provider: claimant selection is per root (a per-root union), so no provider has to claim the whole submission. It is decided once, before any route attempt of the submission, from whether an ENABLED provider claims a root -- never from that claimant's readiness: an unhealthy, exhausted or not-entitled claimant still claims, while a provider disabled at that moment is no claimant, so a link nothing enabled claims still routes generic. Once established it persists: a later disablement, health or entitlement change, exhaustion, failure or slowness never reopens generic. With one root, any specialized claim on it -- including one declaring `collection_authority=False` -- speaks for the submission, which is that root alone. One Individual-transfers paste admits each row as its own transfer, so each URL's authority is decided from its own root, and a claim on one URL never affects another. The earlier single-owner binding (`torrents.collection_route_provider_id`) is no longer written; a legacy value still reads as that authority.
