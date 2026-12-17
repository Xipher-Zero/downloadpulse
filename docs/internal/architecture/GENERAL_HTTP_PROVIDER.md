# General HTTP & HTTPS Provider

`general_http` is DownloadPulse's general/non-debrid HTTP(S) provider. It resolves ordinary `http` and `https` requests into canonical transfer candidates; the Universal Transfer Core retains lifecycle ownership and aria2 remains the byte-transfer executor.

## Ownership boundary

`backend/providers/general_http/` owns:

- validation of ordinary HTTP(S) requests;
- `GENERIC` applicability for `http` and `https`;
- canonical direct candidate creation;
- provider-level translation of supported conventional HTTP authentication semantics.

Apart from the one bounded naming read below, it does not fetch content itself; it does not import AllDebrid knowledge, classify specialized hosts, decide specialized-provider precedence, own provenance presentation or choose cross-provider retry/failover policy.

The production catalog registers General HTTP & HTTPS through the same integration-definition/configuration path as other providers. Its enabled state is the canonical backend provider setting used by routing and by the Sources & Providers UI.

## Naming read (1.0.17)

When the request's own name was not declared by its input (`TransferRequest.name_supplied` false), resolution asks the server what the resource is called: one guarded location read (`services.artifact_sampling.resolve_location`), a ranged request for a single byte whose body is never read. Every hop -- at most three redirects -- and every address is decided exactly as for every other in-process read: URL validation and the DNS check before the request, the connect-time resolver (`network_safety.PublicDestinationResolver`) at each connection, redirect validation on each hop. It carries the submission's own request context (its cookies and referrer, scoped per hop by `_guarded_request`; see UNIVERSAL_TRANSFER_CORE.md, "Submission request context"), never a credential, and it never asks for a sign-in.

- **Local network.** A private-LAN (RFC1918) source is read only under the local-network permission core gives this one call, `TransferRequest.local_network_permitted`: the request's admission consent while the operator's Local Network Connections policy is on at the moment core hands the request over (`_engine_base._with_context`). The provider never decides it and never reads the consent alone; the durable consent is not changed. The grant covers only the operator-entered host (`granted_host`); a redirect to any other private host, a loopback, link-local or metadata address, or a connect-time answer outside policy is refused as on every read. A read already under way when the policy changes is not cancelled for it.
- **Deadline.** The read runs while the resolution holds one of core's shared resolution slots, so it has `NAMING_DEADLINE_SECONDS` (5 s) for everything together: every DNS lookup, connection, hop and response. The per-request timeout inside it is no separate allowance. At the deadline the read is cancelled (its session and any connection closed) and the slot is released. A lookup still running in the event loop's resolver thread cannot be cancelled: it finishes there, and its answer, delivered to a cancelled wait, is discarded and starts no connection or read. Where that thread is depends on the loop: on Linux and macOS the server runs uvloop (uvicorn's default `loop="auto"`), whose lookups run in libuv's thread pool -- `UV_THREADPOOL_SIZE`, 4 threads by default, shared by every lookup in the process, so abandoned lookups can occupy it and later lookups queue behind them; on the default asyncio loop (Windows) they run in the default executor, `min(32, cpu + 4)` workers. How long such a lookup runs is the system resolver's own timeout and is not bounded by DownloadPulse. (Proven on the default asyncio loop; the uvloop, Windows and macOS behaviour is established from source.)
- **Outcome.** Only the declared `Content-Disposition` name's last path component, made safe, is evidence of the name. A deadline, refusal, transport failure, or an answer declaring no valid name is no observation: the first resolution keeps the name from the address (marked `name_unobserved`), and a rebuild keeps the established name, location and partial data. A newly declared different name is still followed. The read has no retry or failure of its own; an operator's or the service's own cancellation is never turned into a resolution.

Cost: one extra small request -- up to four with redirects -- per first resolution or rebuild of an HTTP(S) source without a declared name, holding a resolution slot for at most 5 s, plus any residual resolver work above.

## Routing behavior

General HTTP & HTTPS claims no hosts as `SPECIALIZED`. When no healthy enabled provider contributes a matching specialized claim, its generic HTTP(S) applicability remains eligible. When a matching specialized claim exists, the neutral registry suppresses the generic set before same-class selection.

With current providers this means an AllDebrid-supported URL routes to AllDebrid when both providers are enabled, while an unrelated HTTP(S) URL routes direct. Disabling AllDebrid allows the same structurally supported URL to route direct; disabling HTTP & HTTPS leaves unrelated HTTP(S) URLs unsupported.

AllDebrid's dynamic host inventory is fully provider-owned under `providers/alldebrid/host_runtime.py`. General HTTP & HTTPS has no knowledge of that inventory or its freshness/availability/account semantics.

## HTTP resource authentication

URLs containing embedded user information are rejected before durable request persistence and again at the provider boundary. Ordinary URLs are attempted without pre-prompting for credentials.

Conventional HTTP username/password authentication is discovered only after a real supported aria2 authorization failure. A General HTTP candidate advertises the neutral `username_password` input method. aria2 native authorization failure code 24 is translated into `AUTH_REQUIRED` only for candidates supporting that input; the same native code retains its existing non-auth candidate-expiry meaning where appropriate.

The generic `INPUT_REQUIRED` lifecycle and generic browser authentication modal are reused. There is no General HTTP-specific modal.

Wrong credentials:

- do not create a replacement logical transfer;
- do not terminally fail a transfer merely because authentication is still required;
- leave the challenge pending so corrected credentials can be submitted.

Corrected credentials continue the same logical transfer. The modal closes only after backend challenge resolution; successful credential-submission HTTP status alone is not sufficient. If authentication succeeds while the transfer is paused or queued, the challenge resolves without overriding that independent lifecycle state. Cancel resolves the pending-input state and invalidates stale continuation.

Credential values are transient execution input. They are not added to the URL, provider runtime state, provider resource context, execution handle, durable attempt/provenance records or global aria2 configuration. aria2 uses `no-netrc=true`; submitted values are supplied only to the specific challenged retry.

## Execution and security

General HTTP & HTTPS produces canonical candidates; executor selection remains neutral and production direct HTTP(S) acquisition is executed through aria2.

The established network/filesystem boundary remains in force:

- public-address/DNS egress validation;
- DNS-rebinding protection;
- redirect safety;
- TLS certificate and hostname/SNI verification;
- core-assigned destination ownership;
- aria2 execution authorization;
- signed-source and credential sanitization.

Neither generic nor specialized applicability authorizes bypass of these protections.

## Provenance and presentation

When a transfer actually establishes the General HTTP & HTTPS route, durable provenance records provider ID `general_http` and the corresponding candidate/executor relationships. Completed presentation uses the actual delivering provider; active presentation uses the established current provider where available. Historical identity remains `general_http` even if later runtime-state/configuration changes would route the same URL differently.

Recent Activity, Downloads and Details consume this backend truth. They do not infer a direct route from the URL or from aria2.

## Explicit non-goals

General HTTP & HTTPS does not implement HTML login forms, its own browser sessions or cookie stores, OAuth/OIDC/SAML, JavaScript challenges, CAPTCHA flows, saved credentials or site-specific login automation. A submission's own request context -- the submitting browser's cookies and referrer -- is core's, applied to each address actually fetched: by the executor for the download, and by the guarded request owner for the naming read above (UNIVERSAL_TRANSFER_CORE.md, "Submission request context"). Ordinary HTTP 403/404/5xx, DNS/TLS failures and security failures are not reclassified as credential requests.

General HTTP & HTTPS adds no provider-specific cross-provider fallback of its own. Moving a request to another provider is the core policy's decision (provider failover after exhaustion, see [ROUTE_PROVIDER_PROVENANCE.md](../ROUTE_PROVIDER_PROVENANCE.md)), not an AllDebrid→HTTP runtime-failure rule.

See [PROVIDER_APPLICABILITY.md](PROVIDER_APPLICABILITY.md) and [UNIVERSAL_TRANSFER_CORE.md](UNIVERSAL_TRANSFER_CORE.md) for the neutral classification/routing and core ownership contracts.
