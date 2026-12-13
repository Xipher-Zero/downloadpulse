# Sources & Providers UI and Provenance Presentation

Roadmap Item 10 is a presentation/configuration layer over the qualified provider-routing and durable-provenance contracts.

## Settings

- The existing AllDebrid card has the established header `Enable` toggle.
- `General Sources` groups non-service-specific providers.
- `HTTP & HTTPS` is the first General Sources provider and contains only its enablement control plus concise explanatory text.
- Both controls round-trip through `AppSettings.integrations[provider_id].enabled`.
- The Settings PUT route owns the stronger configuration-maintenance admission directly and is excluded from the generic mutation-operation wrapper, avoiding a cross-task self-deadlock at the Starlette middleware boundary.
- No frontend-only enablement state, duplicate backend setting, provider priority control, or HTTP/aria2 tuning surface is introduced.

## Transfer lists

Recent Activity and Downloads display a compact provider chip. Active transfers use `current_provider_id`, the provider of the most recent live durable route (`transfers._repository_base.current_route_provider`): a route ended by provider exhaustion, or released by a later campaign, is nobody's, so a transfer whose every route ended has none. Completed transfers use `delivering_provider_id` from verified artifact delivery. Pending and legacy-unknown records are represented neutrally.

Provider identity is separate from transfer status and executor identity. `aria2` remains advanced execution detail.

## Details

Details exposes a safe original resource representation, current/final provider, ordered provider route history, and executor identity only under advanced acquisition details. HTTP(S) source presentation removes userinfo, query values, and fragments. The one exception is a public resource identifier the claiming integration declares (`IntegrationPresentation.resource_identifiers`), admitted by core (`core.presentation_safety.declared_resource_identifiers`) only when it occurs once, unencoded, matches both the declared contract and core's identifier grammar, and is no credential name; every other query component stays redacted. Media Downloads' YouTube watch-page `v` is the only declaration. Details, both searches and Activity provenance read that one representation; both searches read it from the rebuildable original-resource index (`db.resource_search`), which records the sanitizer contract version and rebuilds when it changes; root requests not yet indexed are read directly, in the same read snapshot as the sanitizer contract, the indexed matches and the watermark, so every answer is complete even while a catch-up commits (a request is counted either in the index or in the unindexed tail, never in neither); without a usable index every root request is read. Details' compact value is one line, truncated with an ellipsis; DP's disclosure chevron after it reveals the complete safe URL beneath the row, with Copy URL beside it for every HTTP(S) URL with a plain public host. Copy copies exactly that safe URL as a working link (`original_resource_copy_value`: its trailing `?…`/`&…` redaction mark dropped), never anything the sanitizer removed (operator, 2026-12-12, T-2). Magnet presentation uses the existing secret-safe sanitizer. Provider candidate endpoint capabilities remain private.

## Historical truth

Presentation is derived from Item 9 records. It never derives historical provider identity from URL scheme/hostname, current provider enablement, current applicability classification, current AllDebrid host state, or executor identity.

## Qualification contract

- Provider enablement is exercised through the running application's real settings PUT path and verified again through the persisted settings API and reload state; the browser contract waits for the actual PUT response rather than assuming an arbitrary persistence deadline.
- Original-resource presentation is intentionally limited to the safe projection above. The private raw transfer request remains excluded from the public transfer payload.
- Presentation decoration is shape-preserving for rows that contain no provider/source facts: it does not add meaningless null display fields to unrelated or minimal API projections.
- Desktop visual qualification asserts that the Settings header copy and tab navigation do not overlap. At constrained desktop workspace widths the master header stacks before the six-tab strip can collide; wider workspaces retain the centered single-row navigation.
- Dark desktop, light desktop, narrow light Settings, and failover Details evidence are retained by Browser Runtime for inspection against the exact candidate SHA.
