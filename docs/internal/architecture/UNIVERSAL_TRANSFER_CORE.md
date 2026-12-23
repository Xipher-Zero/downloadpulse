# Universal transfer architecture

DownloadPulse admits a durable transfer before contacting an integration. Providers
resolve requests into resources, manifests and transfer candidates. Executors
move candidate bytes to core-assigned paths. The transfer core owns lifecycle,
identity, scheduling, retry, reconciliation, local possession and cleanup policy.
Post-processors operate on verified local artifacts and report separate outcomes.

## Ownership and dependencies

| Responsibility | Canonical owner |
| --- | --- |
| Request parsing and fingerprints | `backend/transfers/requests.py` |
| Lifecycle/recovery/control decision authority (sole) | `backend/transfers/convergence_engine.py` (`TransferEngine`) |
| Provider-transition hard-stop enforcement, admitted-resource continuation | `backend/transfers/engine.py` (`TransferEngine`, base of `convergence_engine.TransferEngine`) |
| Neutral recovery/materialization mechanics (no decision authority) | `backend/transfers/_engine_recovery.py` |
| Universal admission, durable attempts, retry-policy application, cleanup orchestration | `backend/transfers/_engine_base.py` |
| Durable identity, attempts, intents, read models | `backend/transfers/repository.py`, `_repository_base.py` |
| Recovery-repository durable claim/lock/state transitions | `backend/transfers/recovery_repository.py` |
| Presentation projection (never a lifecycle decision) | `backend/transfers/presentation_repository.py` |
| Retry decisions and transitions | `backend/transfers/policy.py` |
| Paths, local possession, partial-file retirement | `backend/transfers/filesystem.py` |
| Candidate equivalence | `backend/transfers/mirrors.py` |
| URL parsing and provider-neutral applicability | `backend/transfers/applicability.py` |
| Capability registration and provider/executor routing | `backend/transfers/registry.py` |
| Models, errors and contracts | `backend/transfers/models.py`, `errors.py`, `contracts.py` |
| Integration definitions/configuration | `backend/integrations/definition.py`, `configuration.py` |
| Neutral provider runtime-state persistence | `backend/integrations/runtime_state.py` |
| Application commands and maintenance admission | `backend/application/service.py` |
| Production composition | `backend/application/composition.py`, `backend/integrations/catalog.py` |
| Independent work cadences | `backend/core/scheduler.py` |
| Neutral input-required broker/challenge lifecycle | `backend/transfers/input_required.py`, engine/repository challenge state |
| Browser Authentication Required interaction | `frontend/static/ui-auth-required.js` |
| Durable route/candidate/executor provenance | `backend/transfers/repository.py` |
| Safe transfer/provider presentation | `backend/api/routes.py`, canonical frontend presentation helpers |
| Browser and notification event delivery | `backend/application/observability.py` |
| AllDebrid native protocol, host-state interpretation and translation | `backend/providers/alldebrid/` |
| General HTTP(S) generic resolution | `backend/providers/general_http/` |
| aria2 protocol, execution, ownership checks and runtime administration | `backend/executors/aria2/` |
| Database schema/migrations | `backend/db/database.py`, `backend/db/migrations/` |
| Archive execution | `backend/postprocessors/archive/` |

The core imports contracts, never concrete integrations. Providers do not import
executors or the engine. Executors do not import providers or own transfer state.
HTTP lifecycle handlers invoke application commands; they do not rewrite native
identifiers or decide retry eligibility. Explicit integration administration
routes may expose integration-specific settings and actions, subject to ownership.

`ApplicationService` takes an engine with an injected registry. It contains no
concrete integration constructor. Production registration is a composition choice.
The deterministic parcel provider and memory executor in `backend/tests/fake_integrations.py`
exercise the actual engine, SQLite repository, scheduler calls and HTTP commands.

## Identity and persistence

A `TransferRequest` describes an input kind, opaque payload, optional name,
fingerprint and preferred provider. The stable `Transfer` ID belongs to DownloadPulse.
It exists before resolution, survives retries, and is independent of remote IDs.
Manifests produce child request identities from their parent and relative path;
resolved children retain their artifact IDs and allocated paths across refresh.

Admission dedupes on the logical source fingerprint (`torrents.hash`, the active
unique key). `torrents.source_fingerprint` durably records the original logical
fingerprint. **Delete permanently retires the active dedupe identity**: in the
same transaction that tombstones the transfer, `hash` is replaced with a
deterministic, per-transfer, non-recursive tombstone
(`deleted:<transfer_id>:<source_fingerprint>`) while `source_fingerprint` keeps
the original value. A user-deleted transfer therefore never remains an automatic
recovery/dedupe target — re-submitting the same source creates a genuinely fresh
transfer (new transfer ID, root request, provider-resource generation, resolution
attempts, and file-selection generation), never a `retry(..., reacquire=True)` of
the deleted row. The historical row, its provider/resource/execution provenance,
outstanding cleanup responsibility, and its file-selection generations all stay
scoped to that historical transfer. An existing database is brought to
this model by idempotent additive backfills in `db/database.py`
(`_retire_and_backfill_source_fingerprints`, `_backfill_provider_resource_bindings`);
`db/migrations/v112.py` is untouched.

**Historical completion is not the identity of a later submission.**
Live work -- any non-terminal lifecycle, a failed one included (operator Retry
owns it) -- still dedupes onto the existing transfer. An INDEPENDENT submission
(`submit(..., independent=True)`, every user/API submission) that finds a
terminal lifecycle (completed, consolidated, cancelled) holding the key retires
that key in the same immediate transaction (`retired:<transfer_id>:<source_fingerprint>`
-- the lifecycle is untouched, never rewritten to look deleted) and admits a new
lineage; concurrent submissions still converge on exactly one new generation. An
inventory observation (`independent=False`) is not a submission and dedupes onto
whatever holds the key. The new lineage inherits nothing: it competes through
current provider truth only. Whether it needs any acquisition is decided by
ordinary canonical equivalence: `CanonicalOwnership.equivalence_targets` shows a
completed (ownership-frozen) artifact of another generation of the same logical
source (`_frozen_satisfiable`) only while its material is present NOW -- the
delivery-time re-verification (`_engine_base.TransferEngine._delivered_paths`,
injected as `material_present`), never a completed row -- so present material is
consolidated into with cross-transfer provenance and missing material is
re-acquired. A retired generation coexists with its successor on one native
resource, and its outstanding cleanup fences the successor exactly like a
deleted predecessor's. `retry(..., reacquire=True)` is reached only by the
operator's Retry of a completed/deleted transfer.

**A file whose recovery is exhausted stays joinable by its own transfer's other sources (DP 1.0.19).**
`equivalence_targets` also shows the material owners of the SAME transfer that wait for the operator on
exhausted recovery (`canonical._EXHAUSTED_OWNER`: status `error`, quiescence `recovery_exhausted`). A
permanent, security or integrity failure, and any owner of another transfer, is never one. `cohorts._mapping`
asks every other owner first, and counts an exhausted owner's answer only when it is affirmative (the one
proven match, or a proven distinction): short of that it holds nobody, and a retryable unresolved proof takes
the ordinary bounded proof retries before the source is admitted on its own. A proven source is bound as an
alternate, and the attaching transaction reopens recovery (`TransferRepository.reopen_exhausted_recovery`):
the policy decides again from the recorded failure, which is not counted as a new one. Where no route can be
tried the file is exhausted again, truthfully, and a route only a provider quota holds back is waited for.

**A source that refuses only for now is waited for, without a budget (DP 1.0.19).**
`policy.remote_source_pressure(error)` is the one test: a temporary network failure a remote source answered an
execution with, saying it gets too many requests (`rate_limited`) or connections (its capacity refusal). It reads
canonical facts only, never a provider or executor name. Provider and account limits, quotas, authentication,
expiry, integrity and timeouts are never it and keep their own rules.

- The file waits (`recovery_wait` / `retry_backoff`) and asks again for as long as the source answers only that. No
  attempt count or elapsed time ends it; other evidence does (a different failure, a proven alternate, completion, or
  the operator's pause, stop or cancel). A source that never answers anything else is therefore waited for forever:
  that is the intended limit of this rule.
- The refusal is transparent to the genuine-failure streaks: it neither raises nor resets the no-progress,
  same-signature, refresh or switch counts. Its own count (`RecoveryContext.source_refusals`) is read from the durable
  attempts (`TransferRepository.source_refusals`: consecutive, same candidate, without progress), so a restart keeps
  the cadence and there is no counter to migrate. The attempt's outcome is written with the
  decision about it, in the one claim-fenced transaction of `record_phase3_decision`, once for the attempt.
- The wait lengthens the transfer's `recovery_audit` trail without limit, so no engine decision reads the trail
  (AUDIT-1.0.19 A-2). Decisions read `TransferRepository.recovery_state` (the current-state row).
  `record_phase3_decision` asks the trail two things, whether an occurrence's outcome is recorded and the bytes at the
  last failure, each one seek on a partial index. `recovery_context` reads the whole trail and is for explanations only.
- The recorded schema step `1.0.19-lookup-indexes` (`db.database.SCHEMA_STEPS`) is five indexes and one trigger, no table
  or column: those two; an artifact's latest attempt (`idx_attempts_latest`); the requests associated with a file
  unproven (`idx_requests_equivalence_target`); the associations that have ended
  (`idx_application_events_association_ended`); and `trg_request_file_association_ended`, which records each ended one.
  It is recorded only when all six exist.
- Nor does a wake or a retry read the transfer's past attempts: the latest one is a seek (`previous_writer`), the
  refusals in a row are bounded (`source_refusals`).
- **What still grows (accepted).** Three housekeeping reads of every execution pass have no index and walk the whole
  `execution_attempts` table: `executors_with_live_work` (what may still use bandwidth), `pending_execution_cleanup` and
  `pending_payload_deletion` (what a cancel or delete still owes; the last is new in DP 1.0.19). No attempt row is ever
  removed short of a database wipe, so the walk covers every attempt of every transfer, finished and deleted ones too. It
  decodes only rows that owe something. While a transfer is paused, `aggregate_lifecycle` adds one such walk for it.
  Measured on about 1,600 attempts: about 6, 4 and 4 SQLite steps per attempt and pass (9 for a paused transfer), 60 ms
  for the whole idle pass, 57 ms with 44. The cost is linear; larger tables were not measured.
- `TransferPolicy._pressure_delay`: doubling from the retry delay to the ordinary ceiling, never under
  `REMOTE_PRESSURE_MIN_INTERVAL` (a retry delay of 0 must not become a loop) and never earlier than a reported
  Retry-After, even past the ceiling. The durable `retry_at`, the ordinary claims and the admission limit pace the
  wakes; there is no second scheduler.
- After `same_candidate_no_progress_limit` refusals in a row a proven alternate is used, if there is one.
- A refusal is no reason to refresh the candidate. If its stated lifetime ends while it only waits, it is renewed once
  for that refusal (`pressure_wait_renewal`) and the refresh budget is left as it is.

The equivalence owner keeps the same line for a proof: a source at its connection limit (`remote_capacity`) spends no
proof attempt (`cohorts._schedule_proof_retry`). An unverified association whose scheduled reconsideration is refused so
stays associated and scheduled, its count and its interval (60 seconds or more) unchanged. A source that is always busy
is therefore asked again at that interval for as long as the association and its target stand: an intended limit too.

A refusal while a link is still being resolved is not an execution and keeps the bounded resolution retries.

**Completed material satisfies an equal standalone object, whatever its name or source (DP 1.0.14).**
Lineage is not the only way to reach completed material. A standalone single
object (no collection member slot; the sole material leaf of its submission)
that has no live or lineage target, or whose live mapping released it, is
compared with completed standalone objects (`CanonicalOwnership.completed_reuse_targets`):
completed material owners whose transfer is not deleted or cancelled and has no
other material owner, recorded at exactly the incoming object's size (reported,
or learned from ONE bounded sample of a durable route, only when any completed
object is in scope; a provider-issued transient route is never probed), within
ONE account: the incoming transfer's outstanding demand belongs to exactly one
principal (a request another account has joined is never settled this way)
and every demand the completed transfer ever served is that principal's, so
no cross-account reuse, path, notice or new destroy/redirect authority arises
(checked at discovery and again inside the attaching transaction) -- and
whose material is present now. At most four, oldest
first, from one SQL statement that walks the completed file rows
(`idx_dlfiles_queue` status prefix; there is no size index) and runs the
ownership and scope checks only for rows of exactly that size; nothing is
enumerated on disk or hashed. Name, URL,
host, request fingerprint and lineage are discovery facts only; the proof is
the existing individual proof: the artifact's CURRENT local material, read
through the delivery-time gate (`filesystem.open_payload`: under the download
root, no symlink, regular file of its recorded size, unchanged while read) and
fingerprinted with the one shared geometry (`artifact_sampling.offset_fingerprint`,
first + last 64 KiB windows and the total length -- bounded sampling, not a
whole-file hash), which composition hands the engine as `material_sampler`:
core compares fingerprints and imports no transport reader, equal to the incoming route's sample at FULL_CONTENT_SAMPLE
(`mirrors.material_evidence`). A comparable strong digest the completed
artifact's acquiring candidate carries (`mirrors.material_reference`; an
algorithm on which the artifact's own candidates disagree is dropped as stale)
that differs from ANY incoming source's is a contradiction no matching sample,
no other matching algorithm and no other matching source overrides: every
alternative source of the one requested object is checked before any source
may prove (`mirrors.integrity_veto`; the same pass guards owners compared past
their names, whose own candidates' disagreeing algorithms are likewise
dropped -- skipped only when every owner/source pair agrees in name, which
keeps established same-name precedence); incomparable or weak digests decide nothing, and a matching digest
does not replace the sample. A prefix, an unavailable or unsupported proof,
or a size/name coincidence is never enough; a mismatch is recorded as a
contradiction. The material is sampled again before landing, and `attach(...,
reuse=...)` re-checks inside its transaction three distinct fences: the
durable acquisition generation (execution attempt, material generation, size,
path), the canonical ownership (completed sole owner, principal scope) and the
file itself (device, inode, size and mtime of the file the final sample read,
`TransferEngine._material_identity`). Mutation after the landing commits is
the delivery-time re-verification's to find; the incoming source becomes a standby of the frozen artifact
with provenance and its transfer settles CONSOLIDATED. Nothing here holds:
any other outcome is ordinary acquisition at once, with the reason recorded on
the request (`equivalence_reason`: `no_equivalence_target`,
`completed_reuse_material_invalid` (a potential target excluded for missing or
invalid material), `completed_reuse_unavailable:<reason>`,
`completed_reuse_contradicted:<reason>`, `completed_reuse_invalidated`, or
`completed_material_reused:<evidence>` beside `recovered`; an attempted,
undecided name-independent comparison with a live owner is
`name_independent_unproven`, non-holding). The same step runs when an individually proven live owner
completes before the attach commits (the completion race), so crossing the
terminal boundary does not by itself admit a second writer. A submission
settled entirely by already-completed material carries `completed_material`
on its `consolidated` application event: its submitters are notified of
completion through their own notification settings (never the instance-wide
delivery or an extraction notice again), and the default Downloads order
places the completed transfer by the latest submission it satisfied
(`completed_at` is unchanged). Standalone objects of differing names also pair
with at most four live standalone owners of other transfers held by the same
single account (the same one-account rule, checked at discovery and again
inside `attach`, `past_name`) when a reliable narrowing fact admits them (a shared strong
digest, which decides without reading any route; otherwise only durable
routes, with equal known sizes or a size unknown on either side settled by
the bounded sample -- a provider-issued transient route is never sampled for
it, whatever the sizes), and then only individual
proof or a contradiction decides; collection members, and the members of one
submission, keep their name-bound slot correspondence.

### Provider-resource binding generations

`ProviderResource.id` is the **canonical, transfer-independent** DP resource
identity (`R`), derived by the adapter from the neutral resource identity, not a
provider-native field, and never rewritten by core. The persisted binding row
carries two identities: `provider_resources.resource_key = R`, and
`provider_resources.id` = the **binding-generation id**
`UUIDv5("transfer-provider-resource:<transfer_id>:<R>")`, with
`UNIQUE(transfer_id, resource_key)`. Repository lookups resolve a binding by
`(transfer_id, R)`; pre-split rows whose primary key *is* `R` (`resource_key`
backfilled from `id`, historical primary key untouched) are matched by `id`.

Because a provider may hand back the *same* native resource for a re-upload,
`R` can repeat across transfers, but the binding-generation id cannot: transfer A
and transfer B binding the same `R` get `RA ≠ RB`, coexisting rows. Manifest,
entry and selection identities and `transfer_file_manifests/selections.provider_resource_id`
all key on the binding-generation id, so an identical native resource and an
identical file tree can never alias A's manifest/selection generation into B.
Inventory and observation still match on the stable canonical `R`, and then
resolve to the authoritative binding: `reconcile_inventory` maps `R` only through
*active* transfers, and every repository write path (`resource_observation`,
`cleanup_intent`, `pending_cleanup`, …) is transfer-scoped or resolves
`(transfer_id, R)` to the binding id. A historical deleted binding sharing `R`
is never chosen, updated, resurrected, or handed cleanup authority through the
canonical id. Two *live* (non-retired) transfers may never share one native
resource — that remains an `OWNERSHIP_CONFLICT` — but a retired predecessor
(deleted/cancelled/consolidated) sharing it is the ordinary delete/re-add case
and is allowed to coexist. `services/duplicates.py::find_resource_id_duplicate`
(the advisory duplicate-preview API) resolves the supplied identity against
`resource_key` and targets the current non-deleted binding.

### Provider cleanup fence for a re-add

A fresh re-add is admitted immediately even while the predecessor's provider
cleanup is still outstanding. Before the fresh generation's first
`provider.resolve()` (which could create/return the shared native resource), a
**provider cleanup fence** holds it as ordinary waiting/retry state — never
`Recovery failed`, never `INPUT_REQUIRED`, no new scheduler — while any provider
resource of a retired same-fingerprint predecessor still has
`cleanup_authority` set and is not `cleanup_abandoned`. That predicate blocks
pending, leased-in-flight, expired-claim *and* scheduled-retry cleanup alike; it
never infers "finished" from a claim. `cleanup_abandoned` is set only *after* a
`provider.cleanup()` call has returned and retry policy has permanently given up
— so no operation is in flight at that moment — and it releases the fence, as do
completion (authority cleared) and an ABSENT resource, so a fresh transfer is
never deadlocked. The cleanup claim is one durable **lease/token**
(`cleanup_claim_token` + `cleanup_claim_until`, acquired atomically by
`claim_cleanup`, finalized only by the current token via `cleanup_complete` /
`cleanup_retry`). The lease means **live ownership**, not elapsed time: while
its `provider.cleanup()` call runs, the owner renews the lease with the same
token (`renew_cleanup_claim`, driven by a heartbeat that lives and dies with that
one call), so a live owner is never reclaimed and at most one remote cleanup is
ever in flight per binding. A heartbeat that finds the claim was lost aborts its
own call and finalizes nothing. A claim whose owner is cancelled, crashes, or
fails between acquisition and finalization stops being renewed, expires after
`CLEANUP_CLAIM_LEASE_SECONDS`, the ordinary cleanup cadence (`_cleanup_pending`)
then re-claims it, and the stale owner's late outcome is rejected. No restart, no
operator action and no second scheduler is involved; the retired boolean `cleanup_blocked` is zeroed on upgrade
and never used again. Old executor cleanup
likewise stays bound to the predecessor's execution attempts, and the fresh
generation's provider-resource row is always its own — never re-homed from the
predecessor.

A provider returns a `ProviderResource` with a provider ID, core resource ID,
ownership and opaque context. Only that provider interprets its native context.
A `TransferCandidate` describes alternatives for one artifact: endpoints, expected
size, integrity metadata, expiration, provider identity and an optional refresh
request. A manifest describes multiple artifacts; alternatives describe different
ways to obtain the same artifact. These concepts are not interchangeable.

An executor's `prepare` operation allocates an opaque `ExecutionHandle` without
remote contact. Core stores it in an `ExecutionAttempt` before `start`. A lost
acknowledgement is reconciled using the same handle, not a fresh submission.
Resolution attempts are also recorded before contact. An interrupted submission
whose result is unknown requires evidence or operator action before resubmission.

The SQLite schema contains `transfer_requests`, `provider_resources`,
`resolution_attempts`, `execution_attempts`, `transfer_outcomes`, `transfer_controls`,
`postprocess_attempts`, `application_events` and the non-secret
`transfer_input_challenges` metadata table. Submitted authentication values are
process-local and are never part of that schema or integration runtime state.
Existing parent/artifact table
names (`torrents`, `download_files`) and numeric IDs remain part of the persisted
format. Native legacy columns are decoded by the v1 upgrade, not by runtime policy.

`db/migrations/v112.py` makes and verifies a pre-upgrade SQLite backup, adds the
canonical schema, translates legacy state in a transaction, checks foreign keys,
and records the migration marker only after success. Native decoding belongs to
each integration's migration module. External jobs without the historical durable
ownership record do not gain mutation authority during migration.

## Lifecycle and work scheduling

The `TransferState` enum is the authoritative lifecycle vocabulary. Its serialized
values preserve the supported UI/API states: accepted (`pending`), resolving
(`processing`), ready, queued, transferring (`downloading`), paused, input required
(`input_required`), verifying, post-processing (`extracting`), completed, failed
(`error`), cancelled and deleted. Provider resource states and executor states are
separate observations. `INPUT_REQUIRED` is nonterminal: it preserves the logical
transfer identity while a durable non-secret challenge waits for transient input.
See [INPUT_REQUIRED_LIFECYCLE.md](INPUT_REQUIRED_LIFECYCLE.md).

Provider preparation or cache readiness never means local download completion.
The engine derives local progress from selected physical artifacts. Failed source
requests and standby mirrors remain inspectable without entering that denominator.
Completed physical payloads can therefore finish with source warnings. A failed
physical artifact remains a transfer failure.

Resolution, execution observation, post-processing, event delivery, inventory and
integration maintenance run on independent cadences. New intake and resume wake
the appropriate loops. Core claims dispatch capacity durably before submission;
queued and unknown executions reserve capacity, while confirmed paused executions
do not. Resume uses the same capacity limit. Reducing the limit does not cancel
existing work. The local disk guard blocks new dispatch while active transfers
may finish.

Pause is durable intent. Intake during global pause is stored without provider
contact. A selected transfer can be resumed while other transfers retain their
pause intents. Pause arriving during an external start is reapplied to the accepted
execution. Delete records its tombstone before remote work; late resolution and
execution acknowledgements cannot resurrect it.

A Pause can discard progress: a running writer whose retirement restarts it
(`manual_queue_move.interruption` is `restart`) and whose executor does not park a
paused job it resumes itself (`continuation.parks_on_pause`) loses what it acquired
(`manual_queue_move.pause_discards_progress`; today a Media Downloads video, or rsync
with Partial Transfers off). The Downloads list projects it per row
(`pause_discards_progress`, one read of the current writers per page), and Downloads
and Download Activity then show that row's Pause as **Stop**, which asks first and
then makes the same nonterminal Pause; Resume restarts it from the beginning. Once
paused, the list projects `resume_restarts` for such a row (`manual_queue_move.resume_restarts`:
an unfinished artifact's last writer ended without succeeding, had acquired something, and
its executor keeps nothing a retired writer acquired), and its Resume reads **Restart**. The
in-app Pause All (`POST /processing/pause`) and bulk pause (`POST /torrents/bulk`)
send `confirm_restart`: under the execution-admission lock, the pause is refused
unchanged (`409`, `confirmation: restart_required`, code
`processing.pause_restart_required`) while it would restart an attempt not in
that list, and otherwise its intents are written in that same hold, so no writer
starts between the answer and the pause. Every other pause is unchanged and does
not ask (operator decision, 2026-12-06): the desktop tray's Pause All, the browser
extension's and external clients' pause controls and advisory holds, integration
grants, Executor Work, and any client that omits `confirm_restart`.

Retry repairs existing requests and artifacts. It retains confirmed live executions,
rechecks completed local payloads, keeps canonical paths, and opens an explicit
operator retry budget without deleting attempt history. Expired source resources
are confirmed and owned cleanup is performed before replacement. A refreshed
manifest that omits an expected child records a visible source failure.

## Contracts and routing

Providers implement `Provider.resolve` plus only the capabilities they advertise:
`ResourceLookup`, `Manifest`, `CandidateRefresh` (optionally `CandidateRefreshContinuation`,
see "Refresh preparation"), `Inventory`, `Cleanup` and `Health`.
A provider that can suspend for external input returns the neutral `InputRequirement`
and implements `resolve_with_input`; submitted values are delivered only to that
provider for the current challenge. The registry validates advertised protocol
implementations at registration.

**Early identification (1.0.17).** A provider may also advertise the optional
`Capability.IDENTIFICATION` and implement `SourceIdentification` (`identifies`,
`identify`): a fact about a source -- its name and exact positive byte size, asserted by
the provider, with no execution material -- given without preparing it. Core alone decides
whether to ask (only the routed provider, only in a request's first route attempt) and
alone classifies the answer: `ResolutionResult.identification` is stamped by core at the
one provider-result boundary (`_authoritative_provider_result`) from core's own
classification, never from the provider. A provider result that sets the flag itself is
an invalid adapter answer (`INVALID_ADAPTER_RESPONSE`), as a provider-set `declined` is;
the capability and the provider's facts are not that classification. An identity-only answer
can join an owner only through resolver-attested identity (`_identity_only`), so only a
provider whose name and size are genuinely exact identity may declare it. Since AUDIT-1.0.18
R1-2 no shipped provider does: AllDebrid, its only declarer, no longer identifies (a
`link/infos` name and size are metadata, never proof). The orchestration is unchanged and
provider-neutral (`tests/test_early_source_identification.py` drives it through a
test-boundary attesting provider).

**Member-address provenance (AUDIT-1.0.18 R1-1).** When core decomposes a resource into its
members (the one `Manifest.manifest` call, `transfers/engine.py`), it records the integration
that produced each member request and alternate in that request's own row: the additive,
nullable column `transfer_requests.producer`, written only by core's decomposition
(`TransferRepository.manifest`, `hand_off_members`) from its own route provider's identity,
never from anything the manifest said. Provenance is **never part of the request**: the
payload, the stored source entry, its alternates and every candidate's `refresh_request` stay
exactly as before, so a member request stays provider-neutral and two routes that issue the
same member issue equal requests. Core's row loaders (`_repository_base.requests`, the
aggregate lifecycle read, `canonical._record`, the root routing facts) attach the column to the
request they decode (`codec.provenanced`), as `TransferRequest.producer` -- a call-scoped field,
never written by `codec`, never compared, dropped if a stored request ever carried it, and
stripped from whatever a provider returns (`_without_context`). Nothing an operator, client or
edge submits, re-adds or clones sets the column; a backup restore brings back the database
itself (Admin-only, the same trust as the database). An integration that
addresses its own members by an address of its own declares that claim as
`ProviderApplicability.member_hosts`, and the registry's one claim point
(`IntegrationRegistry._applicability_for` → `_member_provenance`, read by selection,
eligibility, collection authority, held claimants, scope/collection declarations and
conditional claims, on both engine stacks) holds it only where `producer` names that same
integration (then it is a `SPECIALIZED`, `READY` claim); otherwise core drops it and the
request is an ordinary link. For a member handed to its own producer, core also attaches the
parent request's durable resource for that one call (`TransferRequest.produced_from`,
call-scoped, never persisted, stripped from what the provider returns; `_with_context(...,
record=)` → `_produced_from`, `TransferRepository.request_resource`), so the producer can bind
the member to the very resource it was decomposed from. Core compares integration identities
only; it names no provider and reads no resource context. Restart and restore read the same
durable column and parent binding; a re-fan-out records the re-fanning route's identity.
(CI round 1 of the 1.0.18 correctives moved provenance from the request JSON, where it broke
the provider-neutral member payload and request equality, to this column.)

*Known limits* (accepted with AUDIT-1.0.18 R1-1, operator disposition (c) + (b′), 2026-12-18):

1. *Adopted by AllDebrid only.* AllDebrid's delayed-generation member address is the one
   member form declared as `member_hosts` and bound to its parent resource. Debrid-Link
   (`seedbox/list?ids=&file_id=`), TorBox (`requestdl` members) and Premiumize (cloud and
   immediate members) still claim their pre-existing (1.0.17) member-address forms as
   ordinary specialized claims, honoured from any submission (V1 C-4; the Integration-only
   exposure V1 describes). **Named future maintenance objective: "producing-provider
   provenance for Debrid-Link, TorBox and Premiumize"** -- each declares its member form as
   `member_hosts` (and binds it to its parent resource where it carries one), with a
   provenance backfill (or an equivalent re-fan-out) for their existing 1.0.17-era member
   rows, which carry no `producer`.
2. *Individual handoff.* A member handed to a transfer of its own (`hand_off_members`) keeps
   its `producer` (the new root's row records it) but has no parent request there, so a delayed-generation member handed off
   would be refused by AllDebrid's parent binding (`UNSUPPORTED_REQUEST`, never retried). Not
   known to be reachable in practice, but reachable in principle: Individual grouping is
   decided from the first claimant (`names_collection`, `scope_choices`), so a
   collection-naming first claimant (a media provider, say) whose route is exhausted and
   fails over to AllDebrid, answering with a delayed generation, would hand off such a
   member. It fails closed, with no security effect.
3. *Members stored before the column.* A member row written by 1.0.17 or by a pre-release
   1.0.18 build carries no `producer` (the column is NULL; the stamp a pre-release build wrote
   into the request JSON is dropped on decode) until its root fans out again, which records it;
   until then its own member claim does not hold and it is an ordinary link. No backfill:
   1.0.17 had no AllDebrid delayed members, and none shipped since.
4. *Downgrade.* **In-place downgrade is unsupported, and reverting to an earlier version
   requires restoring a compatible backup made before the upgrade** (operator disposition,
   2026-12-18). The technical fact, and its proof level: since CI round 1 the provenance adds
   nothing to the request format -- `producer` lives in its own nullable column, never in a
   payload, entry or candidate -- and 1.0.17's own code (`v1.0.17`, read, not run) builds
   every request record from named columns (`_repository_base.py` request loaders,
   `canonical._record`), decodes the payload with `codec.request`, only ever adds a missing
   column (`database._ensure_column`) and verifies that its required columns are present, so
   this change alone would not stop 1.0.17 reading the rows. That is not a downgrade proof:
   whether every other 1.0.18 change is readable by 1.0.17 has not been established, and a
   1.0.17 restore refuses a 1.0.18 backup by design (its schema fingerprint is not one 1.0.17
   can upgrade). Restoring an older backup on 1.0.18 does work: the released 1.0.17 schema
   (fresh and with the four retained pre-1.0.12 tables) is upgradable
   (`services.backup._UPGRADABLE_SCHEMAS`), gaining the column NULL for every request.

**Call-scoped local-network permission (1.0.17).** A request's private-LAN admission
consent (`TransferRequest.local_network_consent`) is a durable fact of the submission,
not a standing permission. A provider's own read of the source uses only
`TransferRequest.local_network_permitted`, which core attaches to the copy it hands the
provider for one call (`_with_context`): the consent while the Local Network Connections
policy (`TransferPolicy.private_lan_connections`) is on at that moment. Like `context`
and `speculative` it is never persisted, compared or shown, and `_without_context` strips
it. Executors keep their own check of the same policy at the connection boundary
(`private_network_grant` with the egress guard's live setting).

Provider selection first filters by enabled state, registered health, supported request kind, and capability. URL-shaped requests then pass through the provider-neutral applicability classifier. The currently implemented initial rule is `SPECIALIZED > GENERIC`: when one or more specialized claims match, generic handlers are suppressed; when no specialized match survives, matching generic handlers remain eligible. Magnet/torrent request-type routes remain static. Only the surviving same-class provider set reaches the neutral optional preference, priority, then stable-ID ordering. Health affects routing when observations are registered with `mark_health`; selection itself does not make an implicit network call or refresh provider state.

In the current tree, each premium debrid provider (AllDebrid, Debrid-Link, Premiumize, Real-Debrid and TorBox) translates its own validated runtime host facts into request-aware `SPECIALIZED` HTTP(S) claims, Media Downloads claims `SPECIALIZED` only the addresses an installed yt-dlp extractor recognizes, and General HTTP & HTTPS contributes `GENERIC` `http`/`https` applicability; the other direct-source providers (FTP & SFTP, SCP, rsync, WebDAV, Multimeta) declare applicability for their own schemes and descriptors. These are integration facts, not concrete provider-name branches in the classifier or core. This rule is the initial routing policy; failover after a provider is exhausted is a separate policy (`docs/internal/ROUTE_PROVIDER_PROVENANCE.md`).

**Submission-wide specialized authority, and its one exception.** A specialized claim on any root of a submission -- one root or many -- normally speaks for the whole submission: generic fallback closes for every root in it, including roots no specialized claimant named (`IntegrationRegistry.collection_route_authority`, counting only specialized matches whose `ProviderApplicability.collection_authority` is true -- the default for every claimant that does not say otherwise). A claimant may declare `collection_authority=False`: its claim still takes the root it names through the ordinary specialized competition, but says nothing about the independent roots submitted beside it, which keep their own claimants. Media Downloads is the one provider that does so (`providers/media/provider.py`): a media page pasted beside ordinary links routes only itself, and the links keep their own claimants (`test_v113_media_downloads.py::test_a_mixed_paste_routes_each_root_through_its_own_claimant`). Every other specialized claimant keeps submission-wide authority. In a submission of one root the root a claim names is the whole submission, so any specialized claim on it holds the authority. The authority is decided from claim existence among enabled providers, before any route attempt, and persists; readiness (health, entitlement, exhaustion) and later availability changes never reopen generic fallback (`PROVIDER_APPLICABILITY.md`).

Executors implement one generalized contract (`transfers.contracts.Executor`):
`claim(ExecutionSubject)`, `footprint(ExecutionWork)`, `prepare`, `start`,
`observe_many`, `cancel` and `health`, and declare static semantic
`ExecutorCapabilities` (`candidate_sampling`, `per_execution_pause`,
`acquisition_gate`, `aggregate_bandwidth_ceiling`, `native_assisted_retry`,
`transient_input`, `materialization_kinds`). The registry validates every declared
capability against its protocol, and core invokes an optional operation only when
it is declared (and, for runtime controls, currently reported available by
`ExecutorHealth.available_runtime_capabilities`, which may only narrow the static
declaration).

Executor selection is one core-owned claim router,
`IntegrationRegistry.claimants(ExecutionSubject)` / `executor_for_subject`, used
before and after materialization alike: viability, pre-writer evidence sampling,
evidence and executor input continuation, dispatch and recovery. A subject is the
candidate plus its core-stamped canonical `request_kind`; an executor claims it
purely from canonical facts (aria2 privately inspects endpoint transports, a
non-URL executor may claim from the request kind alone). Ordering stays core-owned:
enabled state, registered health, declared materialization kind, priority, then
identity. No URL-scheme intersection exists in core.

An `ExecutionHandle` is `(executor_id, attempt_id, correlation, native)`: the
correlation is persisted before any native mutation; the native identity may be
bound exactly once (`None` -> value) through `bind_execution_handle`, and core never
parses either map. Observations carry neutral lifecycle (`RUNNING` means only that
work is active), independent `ExecutionActivity` facts (network activity, bandwidth
reservation, progress expected -- the only stall input), the controls usable now,
and -- on success -- a `MaterializationResult` that the one verifier
(`transfers.filesystem.verify_materialization`) checks for FILE or COLLECTION plans
before post-processing receives the verified paths; a COLLECTION report must account
for exactly the stable final files under its root. An `ExecutionFootprint` declares
native transient files and transient trees, both excluded from material. Cleanup
(`retire_materialization`) deletes nothing without the attempt's durable material
ownership (`execution_attempts.material_owner_attempt_id`: established when the
boundary was absent at admission, or inherited from the artifact's preceding owning
attempt). Where a completed transfer's material is now (Show in folder, the update
download's reuse) is the same owner's read-only lookup
(`transfers.filesystem.completed_location`: a regular file or real folder beneath
the download root, no link at any component); whether a transfer's work still
serves is answered by the presentation repository
(`transfers/presentation_repository.py` `TransferRepository.work_standing`, the production
repository, with `work_standing_of`): canonical state decides completed, paused and the
end states, and only a live state's "waits on the person" leg reads the presentation
projection (its `input_required` challenge and the `attention_required` recovery
presentation decides) -- so that answer's owner is the presentation repository, not the
canonical repository beneath it. Durable
handles never carry endpoint addresses, headers or other
capabilities. `cancel` returns observed truth;
only a positively observed stop releases ownership, cleanup authority or bandwidth
reservation. A batch observation must account for every requested handle; a failed
snapshot is UNKNOWN, never absence. An executor challenge or evidence challenge is
fenced to the exact executor identity that raised it; if the selected claimant
changes, the challenge is retired and the input dies unused.

`transfers.runtime_coordination.ExecutionRuntimeCoordinator` is the one global
download-bandwidth owner. `execution_runtime_limits` is a maximum for the aggregate,
allocated work-conservingly across the executors currently holding a reservation:
each keeps a floor it already enforces (so work it can start on its own stays
bounded), and the rest follows the reconcile pass's demand facts (`ExecutorDemand`:
acquiring, measured rate) -- a consumer below 90% of its ceiling keeps 1.25x its
rate, saturated ones share the remainder equally, and nothing stays unlent. Ceilings
are lowered and confirmed before any is raised, every raise fits within the cap less
every other executor's exposure (the highest ceiling that may be in effect; an
unconfirmed or ambiguous apply counts the worse value), and an uncertain executor
keeps what it may hold, which is never lent. Admission still shrinks the others
before a new executor may acquire, and fails closed for new acquisition through an
executor that cannot enforce a finite cap. A positive cap is never assigned as 0
(unlimited) nor below an executor's `minimum_bandwidth_ceiling`: if it cannot give
every reserved executor one, admission fails closed and enforcement is reported
unproven. Every admission re-reads current executor health (reachable,
ready, ceiling available); an earlier confirmation never authorizes a new start or
resume. Global concurrency is enforced only by core admission.
Managed executors reach the application lifecycle and their own administration
surfaces through the generic `ManagedIntegration` / `AdministeredIntegration` seam.

Mirrors require equal normalized names, positive known sizes and different source
keys in the same declared scope. Equal sizes are eligible by metadata. Different
sizes must fall within both 0.1% and 512 MiB, and matching bounded content samples
must establish the actual size. Unknown or unprovable relationships remain separate.
Failover retires the old execution and its partial state before another source
can write the same target. Local, security and unknown failures do not justify
cycling through alternate sources.

## Submission request context

A submission may bring what its client's own fetch of its links would have carried: the
client's cookies for the links' site and the page the links were found on (the referrer).
Core owns that context (`transfers/request_context.py`) exactly as it owns an answered
input challenge, and integrations never reach for it:

- **Admission.** The intake that accepts the submission validates it
  (`RequestContext.from_submission`: each cookie's domain matches a submitted link, bounded
  count and size, an http(s) referrer without user information) and registers it with core
  (`request_contexts.register`) under the submission's demand, its owner (the submitting
  account) and the registrant's own grant (for a browser, its token not revoked).
- **Delivery.** Core attaches the transfer's context to the requests it already passes:
  `TransferRequest.context` for a provider's `resolve`/`resolve_with_input` and a
  candidate refresh's `refresh_request`, `ExecutionRequest.context` for an executor's
  `prepare`/`start`, and `request_context=` for `CandidateSampling.fingerprint` within a
  decision bound to the transfer. The stored request never carries it.
- **Scope.** An integration uses only what applies to the address it fetches:
  `context.headers(address)` / `for_address(address)` -- the cookies whose domain, path and
  `secure` flag match, as the browser would send them, and the referrer unless it would leave
  HTTPS for plain HTTP -- or `cookie_jar(address)` for a fetcher that keeps its own jar for
  that site (Media Downloads). The in-process request owner (`_guarded_request`) applies it
  afresh on every redirect hop, for that hop's own address; aria2 follows no redirect and gets
  it for the one address it fetches. A provider-issued link on another host matches nothing,
  and a provider-issued header is never replaced.
- **Lifetime.** Process memory only: never the database, a file, a log, an attempt record,
  identity, a fingerprint, the idempotency digest or a replay. Handed out only for a transfer
  that is not finished and whose every outstanding demand is the owner's, while the grant
  stands and within 24 hours of registration (`CEILING_SECONDS`, checked whenever it is handed
  out or settled). It is released by `settle` (from durable state), a withdrawal or a refused
  admission. A restart loses it: the transfer proceeds without.
- **Handed-off members (1.0.15).** When a collection is handed off (below), the core
  `handed_off` withdrawal of its demand does not end the context. It stays registered under
  the original demand and is handed out for a member's transfer only while that member's demand
  belongs to the same account, subject to the same grant, 24-hour bound and outstanding-demand
  ownership checks. A member of another account gets nothing. The address scope still applies,
  so a member on another site gets no cookie, and its referrer is cut to its origin (none from
  HTTPS to HTTP). The context is released once no same-account member is still outstanding (a
  `failed` member still counts), the grant is revoked, or the 24-hour bound passes.
- **Three ends, kept apart.**
  - *Withdrawing a job* (a browser's Remove, `ExternalClients.withdraw`) releases eagerly only
    through `request_contexts.release_ended`, which applies `settle`'s own rule (`_live`). The
    context held for that job's demand (and, for a carried member, its source's) is released
    only once durable state says the submission has ended. Removing a handed-off collection's
    now-obsolete job therefore leaves its members their sign-in, and removing the last member
    releases it at once. An ordinary job's removal still releases its own context at once,
    because its demand is now withdrawn and was not handed off.
  - *Revocation* (the registrant's grant, e.g. a browser token revoked) ends it on the next
    hand-out for every member, and `settle` releases it.
  - *Settlement* of the members (each withdrawn or its transfer terminal) ends it.

  A read that fails decides nothing (no context is handed out; `settle` asks again). Corrected
  in 1.0.15 (AUDIT-1.0.15 corrective, operator 2026-12-12): before, a parent job's removal
  released the context for every member.

## Individual playlist handoff (1.0.15)

A collection submitted with `grouping: "individual"` (one link per job) is held at its
Select entries like any collection. Confirm hands each selected member to a transfer of
its own, in ONE transaction (`TransferRepository.hand_off_members`):

- **Members.** Each member is a new ordinary transfer, hash `handoff:` plus the manifest
  child identity, with its own root request carrying `origin` (the collection root's stored
  payload). Each gets one demand, id `<parent demand>:<ordinal>`, with the parent demand's
  account, credential and origin. The journal says `transfer.handed_off_from` ("Handed off
  from transfer N").
- **Parent.** Every outstanding demand is withdrawn with `withdrawn_by='handed_off'`. The
  transfer becomes `deleted` with a tombstone hash (the original stays in
  `source_fingerprint`), and the journal says `transfer.handed_off` ("Each selected item is
  its own transfer (N)"): the history says handed off, never completed, cancelled or deleted
  by someone. A browser parent job shows `withdrawn` / `handed_off`. A later choice is
  `selection_not_pending`.
- **Browser jobs and capacity** (`transfers/handoff_admission.py`, run inside core's
  transactions by the external owner). Confirm reserves one job per selected member under the
  client's existing unsettled-job limit (idempotency prefix `HANDOFF_KEY`); a refusal
  (`client_job_limit`, 429) leaves the selection open. Handoff converts each reservation into
  the member's browser job atomically with member admission (key `\x1fhandoff:` plus the member
  demand, `source.handed_off_from` the parent job). A member whose server-derived job identity
  already exists with other ownership refuses the whole handoff (`handoff_conflict`). Only
  browser-kind jobs get member jobs: an Integration cannot send `grouping`, and a
  `POST /api/links/add` handoff creates none.
- **Following members.** `ExternalClients._follow_handoff` reads the members from core
  (`demand_fulfilment.handed_off_members`) and keeps the parent unsettled
  (`handoff_incomplete`) until each has its job. A member job that is missing or owned
  differently after the handoff is never created or rebound. Instead it is audited
  (`transfer.external_job_handoff_conflict`, logged at ERROR).
- **Cleanup and recovery.** `ExternalClients.maintain()` runs every 15 s from the scheduler,
  refreshing at most 200 jobs per pass, and also runs on listings and single-job reads. It
  settles parents and deletes the handoff reservations of a collection whose demand is no
  longer live (`demand_live_sql`: withdrawn, or its transfer cancelled, completed,
  consolidated or deleted) and that no registered demand uses. A member is an ordinary
  transfer: retry, Retry and recovery are its own.

**Known limits** (accepted). WS3 closeout reported 2026-12-12 19:35 UTC (core `88c7dd4e`,
extension `00f018b0`). The acceptance was renewed by explicit operator decision on 2026-12-12
(AUDIT-1.0.15 correctives), with the conditions below verified against source. These are
bounded behavior, not room to widen it:

1. *Conservative parent overcount.* Until its next refresh, a handed-off parent counts next
   to its reservations or members, so the client's count can read one over. The only effect
   is a retryable refusal of ordinary admissions or of a Confirm (`client_job_limit`, 429);
   capacity is never exceeded. `maintain()` settles it on its next pass, unless a member is
   unresolved (limit 4).
2. *Reservation loss.* `maintain()` deletes a handoff reservation only once its collection's
   demand is no longer live. A member without a reservation is still created at handoff,
   under the same limit. A full client or a conflict refuses the handoff, which is an
   ordinary retryable failure; after retries run out it needs an operator Retry. There is no
   alternative provider, executor or source.
3. *Non-browser integration handoff.* No member jobs and no browser capacity accounting.
   Members keep the parent's account and credential, and no new authority is created for
   browser-owned requests: a request context registers only from a browser, for its own
   account.
4. *Unresolved member job ownership.* Each refresh repeats the conflict audit entry (it has
   no de-duplication key). The parent stays unsettled, and ownership is never moved.
5. *Fewer members handed off than reserved.* The leftover reservations are deleted on the
   next `maintain()` pass after the handoff.
6. *A failed playlist keeps its reservations* (accepted by the operator 2026-12-12). Before any
   handoff, reservations are held with no age limit while the collection is live, and a
   `failed` collection, which is still actionable through Retry, counts as live. They are
   bounded by the client's job limit and belong to that client. To get the capacity back,
   Retry the playlist (its handoff then converts or releases them), or remove it: withdraw the
   browser job, or cancel or delete the transfer. `maintain()` then releases them on its next
   pass.

## What core lends integrations

An integration never holds core itself. ``IntegrationEnvironment`` carries only:
``executions`` (``transfers.integration_grants.ExecutionGrants``: core's authorize decisions
and ONE executor's own attempts, without candidates), ``commands``
(``IntegrationCommands``: pause, resume, cancel one artifact, the status signal),
``staged_input`` (a read-only ``StagedInputReader``; core stages a provider's inline payload
for the kinds it declares in ``staged_request_kinds`` and converges an executor's declared
``obsolete_inline_input`` itself), ``persist_option`` (the configuration owner's guarded write
of one rotated option) and plain facts (download root, subtitle language). Per-call facts
arrive on the request core passes (``TransferRequest.context``/``.speculative``,
``ExecutionRequest.context``), never through ambient state. ``tests/test_v102_core_boundaries.py``
enforces this.

## What core lends edges

An edge (``api/``, ``external/``, ``auth/``) shows and controls core state through core's
own read models and the application service; it never queries core's tables
(``tests/test_v102_core_boundaries.py`` holds every edge at zero):

* ``transfers.downloads_read_model`` -- the Downloads collection's bounded page (filters,
  text search, orderings, every list-only enrichment), read once per request.
* ``transfers.statistics`` -- the Dashboard, Statistics, diagnostics and metrics counts.
  Which providers form a source family or an acquisition method is the edge's to say
  (integration metadata); core counts deliveries by the provider ids it is given.
* ``transfers.demand_fulfilment`` -- what fulfils a demand: whether it is registered or
  withdrawn, whether its transfer's work is open, the artifacts that fulfil it, and the
  facts a delivery is proven from. Predicates are composed into the edge's own statement
  on its own table; core defines what they mean. For the browser jobs of a playlist
  handoff (1.0.15, AUDIT-1.0.15 R3-D1) it also answers which transfer a demand serves
  (`demand_transfer_sql`), whether a demand is still live, meaning registered, not
  withdrawn and with its transfer's work open (`demand_live_sql`, read inside the
  external owner's own `BEGIN IMMEDIATE` when it sweeps reservations), and a handed-off
  demand's members (`handed_off_members`: `{id, account_id, credential_id}` in the order
  they were carried, or `None` when the demand was not handed off). Each is read on the
  caller's connection, so it sees the caller's own transaction.
* ``ApplicationService.serving_transfer`` -- the transfer whose work serves another now
  (itself, or the shared transfer it was consolidated onto while that file is unfinished):
  what a consolidated job shows and what its pause and resume act on.

## One exact object, one acquisition

A later transfer's claim on a file another transfer is already acquiring (proven the same
object by the ordinary evidence; the General HTTP(S) provider states the exact request target
as its object coordinate, so the same link is pairable) attaches to it. If that transfer is
paused by its operator, core resumes it (``CanonicalOwnership.on_claimed`` ->
``TransferEngine._resume_for_new_claim``): material continues from where it stopped. A claim
from another account is recorded on the resumed transfer's journal
(``consolidation.resumed_for_other_account``). A global pause or an external client's advisory
hold is never lifted by a claim.

## Universal evidence acquisition

The invariant is: **provider facts → access establishment → neutral evidence →
equivalence → writer admission.** Access establishment happens before evidence
acquisition, evidence acquisition happens before independent writer admission,
and equivalence consumes only neutral evidence. No step downloads to a canonical
target to learn identity.

Every candidate reaches exactly one path:

- **A — authoritative identity.** In the shipped tree this is **strong integrity
  only**: a strong digest decides without byte sampling. Resolver attestation
  (`EvidenceKind.RESOLVER_ATTESTED`: `ResolverArtifactIdentityEvidence` with a
  non-empty, provider-asserted `resolved_name` and an exact positive size, on both
  candidates; `mirrors._resolver_attested_evidence`) remains a core contract, but
  since 1.0.18 no shipped provider states it. A provider-reported name and size are
  not such evidence: C1/C3 (Debrid-Link, Real-Debrid) and AUDIT-1.0.18 R1-2
  (AllDebrid, Premiumize) removed it from every debrid adapter, so their links
  reach B like any other source; the former "AllDebrid resolver-attested fast
  path" no longer exists. The remaining emitters (General HTTP, FTP, rsync, SCP)
  state an `object_coordinate` with an empty name. A coordinate is an address, never
  proof: it only makes two routes of the same source pairable (`pairing_failure`),
  and such a pair always proves itself by B/C material evidence.
  *Upgrade transition (known limit, accepted as C1/C3 accepted it).* Candidates
  stored before 1.0.18 keep the evidence they were decoded with, and a 1.0.17
  identification decision may still be owed across the upgrade
  (`_engine_recovery._identification_decision`). Two such pre-upgrade AllDebrid or
  Premiumize candidates can therefore still meet as resolver-attested and merge two
  links once. It is bounded and one-time: new candidates and every refresh carry no
  evidence, and attestation needs it on both sides.
- **B — immediate transport evidence.** `CandidateSampling.fingerprint()` returns
  an `ArtifactFingerprint` (public HTTP(S), anonymous FTP).
- **C — access-gated transport evidence.** `fingerprint()` returns the neutral
  `InputRequirement`; the one INPUT_REQUIRED lifecycle carries it
  (`InputOrigin.EVIDENCE`, the same `transfer_input_challenges` row, operation =
  candidate identity, request unchanged in MATERIALIZING); the submitted input is
  lent to the next materialization decision's `EvidenceContext` for exactly that
  candidate, and `CandidateSamplingContinuation.fingerprint_with_input()`
  continues the same acquisition (protected HTTP(S), protected FTP, SFTP).
- **D — unavailable.** No capability, or a neutral unavailable reason; the
  existing equivalence/cohort policy decides.

A challenge is raised only for the deciding request's OWN candidates: no request
may ask the operator for another request's source, borrow another request's
input, or show another host's identity. Credentials are transient; artifact
identity evidence is not secret. When transient input proves a candidate that
joins a canonical artifact, `CanonicalOwnership.retain_evidence` stores that
candidate's `ArtifactFingerprint` as `TransferCandidate.content_evidence` in the
canonical candidate list (`download_files.candidates`, the rows equivalence
already reads; no new table). A later decision whose live acquisition for that
peer would need input it does not hold compares against the retained evidence
instead, so a later protected mirror proves ITS OWN source with its own input
and converges on a protected canonical -- across restarts. A live acquisition
that needs no input always wins over retained evidence. A peer with neither
yields the unresolved, non-retryable `input_required` reason and holds the
writer barrier: no independent writer is admitted merely because proof needed
access.

An evidence challenge is valid only while the transfer is live, the request is
still materializing and owns no artifact, the candidate identity is still in the
request's current resolved candidate set, and the challenged integration is
still the candidate's selected sampler; anything else fails closed at submission
and at continuation. Replacement is generation-fenced.

`EphemeralInputBroker` is the one process-local secret owner. When the evidence
decision admits a writer for exactly the challenged candidate, the proven input
moves into the broker's one-shot handoff slot, keyed by transfer, request,
candidate and integration identities (never an endpoint), and `_dispatch`
consumes it once through the existing `ExecutorInputRecovery.start_with_input`
for that freshly prepared attempt, inside the same `_dispatch_lock` section as
`prepare_execution`. Every pause-intent write (`pause`, `pause_all`, and the
pauses `resume` applies to other transfers under a global pause) takes that lock
too, so a pause lands strictly before admission (the handoff stays with the
broker until the next admission) or strictly after the native start (consumed).
Its dispositions are exactly: consumed; retained while the writer is paused and
still current; discarded when a different candidate or integration of the same
request is admitted, on cancel/delete, or on expiry with the broker lifetime.
Nothing survives a restart; after a restart a protected candidate may ask again. The executor still enforces its own security
facts: aria2 pins the evidence-confirmed SFTP host key as the exact
`ssh-host-key-md` and fails closed before authentication if it changed.

Transport I/O sits below the one neutral capability, in one owner:
`services.artifact_sampling` owns window sizing, the digest, and the HTTP(S)
Range reader (only a definitive Basic `401` is access evidence), the FTP reader
(`TYPE I`, aria2's path semantics, `SIZE`, `REST`/`RETR` windows) and the SFTP
reader (host identity during key exchange in the native executor's host-key
order, then password, `STAT`, offset reads). `services.network_safety` keeps
only destination, redirect and public-address primitives, which the HTTP(S)
reader asks for every hop. FTP control/data and SFTP
connections are `DownloaderEgressGuard.open_tunnel` connections through the
guard's own CONNECT boundary. Identical bytes produce the identical
`ArtifactFingerprint` over every transport.

**Future providers.** A provider emitting candidates over an already-supported
transport needs no equivalence, cohort, canonical, recovery or input-lifecycle
change: it emits neutral facts (source identity, accepted input methods,
provider-issued headers as candidate capability, authoritative identity only
when it truly has it). A genuinely new transport adds one evidence reader at the
executor boundary behind `CandidateSampling`/`CandidateSamplingContinuation`,
never a core branch. Provider account/API credentials remain provider
configuration and never enter the evidence INPUT_REQUIRED lifecycle.

## Normalized failures and outcomes

`NormalizedError` separates domain, category, stage, retryability, recovery,
origin, permanence, operator action, retry delay, integration identity, native code
and sanitized diagnostic. The enum definitions in `transfers/errors.py` are the
canonical vocabulary; `message` is derived from the category.

Domains cover request, provider, resolution, executor, network, security, local
resource, integrity, lifecycle, reconciliation, cleanup, post-processing and
internal failures. Categories express concrete conditions such as authentication,
source absence, throttling, expired candidates, disk exhaustion, ownership conflict,
TLS identity failure and malformed adapter responses. Native codes terminate at
the integration translation boundary and never drive core policy or UI parsing.

`TransferPolicy` combines explicit retryability and recovery with attempt budgets
and deadlines. Unknown retryability and security failures never automatically
retry. Reauthentication or resource-change requirements need those external
conditions to change. Re-resolution and alternate selection require capabilities
and candidates that support the proposed action. Retry sleeps do not hold core locks.
Stall recovery uses durable progress activity and confirms execution cancellation
before authorizing a successor.

Unknown native codes produce an unmapped provider/executor category with useful
sanitized diagnostics and conservative recovery. Malformed responses produce an
adapter/protocol failure. Diagnostic sanitization removes supplied secrets,
capability URLs and credential patterns and bounds the retained text. Add new
native mappings in an integration translator, not in the engine or browser.

`TransferOutcome` distinguishes success, failure, cancellation, skip and observation.
Cancellation includes its initiator and is not automatically a failure. Paused,
queued, preparing and already-absent resources are observations. Cleanup failure
and post-processing failure do not become provider upload errors.

The canonical presentation model supplies errors and source outcomes to the API.
Durable activity events and notifications use the same messages. Browser failure
labels map canonical categories during normal rendering; they do not refetch
details or parse native messages to reconstruct failure meaning.

A transfer's effective processing presentation has ONE owner,
`transfers.presentation_repository.effective_presentation`. Both projections —
the comprehensive Details projection (`TransferRepository.presentation`) and the
bounded Downloads/Dashboard list read
(`api.operational_downloads.list_operational_torrents`) — call it with the same
logical inputs: the durable transfer status, the per-artifact child
presentations (each already produced by the shared `recovery_presentation`), the
pause / input-required signals, and the state of the *current* authoritative
root provider-resource binding. The bounded list projects only the raw
page-scoped facts it needs for those inputs (each artifact's status plus the
fields of its latest durable recovery snapshot) as a JSON array per transfer,
folded into the one bounded read — no per-row query, no comprehensive
per-transfer presentation call, constant DB round-trips. Because the same owner
sees the same facts, Dashboard, Downloads and Details cannot present a
contradictory processing truth: every early-return state (`completed`, `paused`,
`input_required`), every artifact-aggregated state (`downloading`, `recovering`,
each `_WAIT_PRESENTATION` `waiting_for_*`, `requires_attention`) and the raw
fallback surface identically.

Within that owner, presentation may narrow a generic pre-provider-work status to
a more specific processing truth without touching durable lifecycle state. When
a transfer's current authoritative root provider-resource binding reports
`PREPARING`, `transfers.presentation_repository.waiting_for_provider_override`
presents `waiting_for_provider` / "Waiting for provider" — the same presentation
status already used for provider-quiescence recovery, so no new contract or
badge is introduced. It is resolved from the current transfer-scoped binding
only, never a historical, tombstoned, or predecessor resource; it is applied
last and only against a generic `pending`/`processing` aggregate, so it *refines*
the generic presentation and never overwrites a more-specific one (`paused`,
`input_required`, `waiting_for_storage`, `requires_attention`, failure/recovery,
`completed`, …); and it clears as soon as that resource no longer reports
`PREPARING`.

## Ownership, local files and post-processing

Resources distinguish created, adopted and observed ownership. Automatic cleanup
requires positive ownership; explicit user cleanup carries its own authority.
Observed inventory never grants authority by itself. Cleanup intents and attempts
are durable, and unknown cleanup acknowledgement is not blindly repeated.

An execution handle must match the repository's authorization record. aria2 also
binds it to the daemon endpoint and download root, checks the observed native
target, and refuses a colliding or foreign job. Per-job options never inherit
daemon-global network settings. Existing metadata, redirect, egress, DNS
rebinding, certificate and SNI controls live at the executor's network boundary.

Existing local data is adopted only with positive size, directory visibility,
absence of resumable sidecars, a no-follow regular-file open, exact size, readable
edges and delayed revalidation. Supplied integrity metadata must also match.
An empty file requires a fresh successful execution observation; an unknown-size
historical file does not establish possession.

Post-processors receive only verified artifact paths. Archive extraction retains
path containment, resource budgets and staged publication. Cleanup removes only
known successful archive inputs according to settings. Durable post-processing
claims prevent an interrupted non-idempotent operation from being repeated without
evidence. Extraction outcome is reported separately from transport completion.

## Configuration and extension

Each `IntegrationDefinition` supplies a stable ID, kind, name, options model,
factory, secret fields, legacy-field translations and fields that affect resource
ownership. `integrations.<id>` stores enabled state, priority and private options.
Existing flat settings are translated by definitions. Blank secret drafts preserve
saved secrets; explicit clears remove them. Public settings return configuration
flags, never credentials. Unknown plugin options remain private.

`transfer_policy` holds universal execution and resolution retry budgets, their
delays, independent concurrency limits, observation cadences and the stall timeout.
The previous flat retry and polling fields remain translated API/configuration
inputs; the production engine reads the universal policy. Credentials can be
rotated to restore authentication without discarding durable resource identity.

Configuration updates drain in-flight application operations before replacing
integration instances. Connection or path changes that would abandon live
execution/resource references are rejected before settings are saved. Ordinary
limits can be changed while preserving existing transfer identity and attempts.

To add a provider:

1. Create a package with an options model, provider implementation and native
   translation module. Return canonical requests/resources/candidates and errors.
2. Implement and advertise the supported capability protocols. Keep native IDs,
   cache codes, ticket formats and authentication inside opaque provider context.
3. Define an `IntegrationDefinition` and register it in the production catalog.
4. Test native translation, unknown failures, secret sanitization, capabilities,
   routing and the actual lifecycle with the provider injected into a registry.

To add an executor, implement the execution contract with prepared durable identity,
confirmed observation, scoped cancellation, safe destination handling and explicit
resumable paths. Register its schemes and options independently of providers.
Implement optional pause, batch observation or sampling only when supported.
Tests must cover ambiguous acknowledgements, ownership, cancellation and security.

Neither addition requires new provider-name branches in the lifecycle, scheduler,
retry/recovery policy, persistence read model or browser failure classifier. The
parcel and memory implementations provide small executable examples. Every
provider and transport is a registered integration, not a placeholder
implementation in the core.

## Durable route/provider provenance

Provider/resolution attempts and executor attempts have durable provider-neutral provenance links. Historical provider identity is captured at route time, candidate identity is recorded without endpoint secrets, verified artifact delivery identifies the actual delivering execution/provider, and current routing/applicability state is never used to rewrite history. See `ROUTE_PROVIDER_PROVENANCE.md`.

## Ownership invariants

### Provider selection and retry

The universal core owns provider identity for a route attempt. Initial routing may select among eligible providers, but once selected, ordinary resolution retry and re-resolution stay bound to that provider. Adapter output may omit provider identity and be stamped by the core; contradictory provider identity is rejected before persistence. Ordinary retry never silently becomes cross-provider failover. The one explicit route transition is provider failover after exhaustion: once policy exhausts the bound provider (`TransferPolicy.retry_resolution` -> `TRY_ALTERNATE_PROVIDER`), the same logical request continues through the next provider of the canonical competition, the exhausted provider excluded for the current routing campaign (`docs/internal/ROUTE_PROVIDER_PROVENANCE.md`).

### Cancellation serialization

Logical cancellation authority is committed on the parent transfer before remote executor cancellation is attempted. Once the parent is cancelled, later executor observations, reconciliation, completion, or materialization activity cannot revive it. Remote cancellation or cleanup errors are recorded as control-plane/cleanup outcomes and do not revoke the already-authoritative logical cancellation.

### Database startup and migration

Current-schema startup and historical migration are distinct owners. Normal repository initialization ensures the current schema required by runtime code; it does not reconstruct historical migration state. Supported predecessor upgrades are prepared and applied by the explicit migration owner, including historical provenance backfill, with backup-before-current-mutation semantics. Migration helpers may live beside runtime repositories, but production migration invocation remains in `db/migrations/v112.py`.

Additive current-schema evolution — new columns and idempotent backfills for behavior that must work against an already-running database — is owned by `db/database.py`, not `v112.py`. Deleted-transfer generations add `torrents.source_fingerprint`, `provider_resources.resource_key`, and `provider_resources.cleanup_abandoned`. `_retire_and_backfill_source_fingerprints`: non-deleted rows gain `source_fingerprint = hash`, already-deleted legacy rows preserve the original fingerprint and have their `hash` retired to the tombstone form. `_backfill_provider_resource_bindings`: `resource_key = id` for existing rows (historical primary key untouched), plus the `UNIQUE(transfer_id, resource_key)` index. Repeated initialization is a no-op. Restoring an untouched pre-migration copy returns fully to the pre-migration state; the live production backup owned by `services/db_maintenance.py` is a separate mandatory deployment prerequisite taken immediately before an upgraded image first starts against the real database.

## Canonical equivalence and parent lifecycle

Two coupled rules keep equivalent mirrors whose identity is transiently unprovable
truthful; they hold together so no protocol/provider can reintroduce either half
alone.

**Proof-attempt budget is not identity truth.** `transfers/mirrors.py`
classifies equivalence-proof outcomes into `EvidenceKind` (a proof-strength
taxonomy: `unavailable` / `prefix_content_sample` / `full_content_sample` /
`resolver_attested` / `strong_integrity`) and `EvidenceFailureClass`
(`transient` / `contradictory` / `structural`, derived from the *reason* an
`UNAVAILABLE` proof failed). Transient reasons like `dns_failure`, `timeout`,
`sampler_unavailable`, `range_unsupported`, `incomplete_representation` never
establish independent payload identity, only that identity is currently
unresolved. `transfers/cohorts.py` (the equivalence-disposition owner) keeps
that evidence classification and the *decision state*
(`transfer_requests.equivalence_disposition`) strictly separate:
`EvidenceKind`/`EvidenceFailureClass` answer
"how strong is this proof," while `equivalence_disposition` answers "what has
this request's identity durably been decided to be." The disposition owner
consumes the evidence classification (via `EquivalenceEvidence.retryable`/
`.failure_class`) without duplicating it — evidence taxonomy and disposition
state are separate concerns held by separate modules.

`equivalence_disposition` values and what each authorizes:

| Disposition | Meaning | Authorizes a writer? |
| --- | --- | --- |
| `pending` | A bounded automatic proof retry is scheduled | No — held |
| `exhausted` | Automatic proof attempts stopped; identity still unresolved | No — held (never re-interpreted as independence) |
| `recovered` | Later evidence proved equivalence; attached | N/A — attached, not materialized |
| `released` | An earlier cohort-wide release (a genuinely independent/failed sibling disproved the weak-evidence collection hypothesis) | Yes |
| `independent` | Affirmatively structural/non-pairing evidence | Yes |
| `contradictory` | Affirmatively proven distinct (size/sample/integrity mismatch) | Yes |

Only the last three — each an *affirmative* decision, never mere absence of
proof — authorize `transfers._engine_recovery.TransferEngine._materialize`
to allocate an ordinary independent writer. A held (`exhausted`) request
remains in durable `MATERIALIZING` state; `coordinate_collection()` exits
immediately for it without repeating proof sampling (no automatic-proof hot
loop), while still being re-evaluated cheaply on every scheduler tick so a
later wake (new durable evidence, an explicit operator retry, or another
canonical event) can move it forward. The weak-evidence, multi-sibling
corroboration path (`PREFIX_CONTENT_SAMPLE`-only matches within one
submission cohort) never releases the whole cohort to independence merely
because one member's proof retries exhausted — only a genuinely
independent/contradictory sibling does that.

**Same-transfer canonical membership is durable through candidate binding/
origin provenance, not `artifact_consolidations`.** Same-transfer
convergence intentionally never writes an `artifact_consolidations` row
(that table is cross-transfer provenance only — see durable route/provider
provenance above).
`transfers/canonical.py`'s `CanonicalOwnership.durable_owner_for_request()`
is the one owner of "what canonical artifact, if any, does this request's
own candidate provenance durably attach to" — it derives the answer from
`canonical_candidate_origins.request_id` → `canonical_candidate_bindings` →
`canonical_artifact_id` (populated by `attach()` for both same- and
cross-transfer contributors), unioned with `artifact_consolidations` as an
*additional* valid cross-transfer mapping source. `transfers/cohorts.py`'s
own cohort coordination and `transfers/_repository_base.py`'s lifecycle
voting (below) both call this one helper rather than duplicating the SQL.

**Parent lifecycle reflects logical delivery obligations, not raw historical
row count.** `transfers/_repository_base.py`'s `canonical_artifact_membership_
sql()` predicate (the membership definition — blocked/standby/
non-request-bound rows never vote) is joined by a second, narrower
exclusion scoped to `aggregate_lifecycle()`'s FAILED/completion decision
only: a canonical-membership artifact in `error` state whose own request is
durably mapped (via the helper above) to a *different*, already-`completed`
canonical artifact does not cast a FAILED vote, and does not block the
parent from reaching `COMPLETED`. It remains fully visible in `presentation()`
for provenance and history — nothing is deleted or hidden — and a
genuinely independent failed artifact (no durable mapping to anything) still
votes normally. A superseded/historical equivalent child therefore cannot
poison a parent whose logical payload already delivered through its canonical
sibling (no `progress=100%, status=error` after the real canonical artifact
completed).

Regression coverage: `backend/tests/test_equivalence_retry_remediation.py`,
`test_multi_mirror_general_http_convergence.py` (`test_five_mirror_
production_263_regression` is the five-mirror reproduction), `test_workspace4_cohort_exit_gate.py`, and
`test_operational_artifact_membership.py`.

## Canonical lifecycle, recovery and completion owners

Three invariants keep the parent truthful: while one real artifact is actively
transferring, its parent never alternates `downloading -> queued`; a bad HTTP
mirror is never persisted `completed, size_bytes=0, delivered=1`; and a durably
unresolved (proof-exhausted) sibling request neither leaves the parent stuck
showing `processing` after the real payload delivered nor lets it complete.

**One parent-lifecycle semantic owner.** `transfers._repository_base
.TransferRepository.aggregate_lifecycle` is the sole owner of the durable
`torrents.status` decision. No post-aggregate override writes that column;
these facts are decided inside `aggregate_lifecycle`'s own atomic
read-decide-write:

- an artifact autonomously waiting on recovery (`recovery_wait`) is one
  more state at the same precedence tier as `queued`/`paused`/
  `refresh_pending` — checked *after* the `downloading`/`verifying` branch,
  so a genuinely active sibling always still wins.
- durable paused truth is decided inside the same transaction, from
  execution-attempt rows already read for the ordinary decision.

Neither `transfers._engine_recovery.TransferEngine` nor `transfers.engine
.TransferEngine` defines an `_aggregate` override; there is
exactly one `_aggregate` in the production MRO
(`transfers._engine_base.TransferEngine`), and it does nothing but call
`aggregate_lifecycle` and run the completion sequence when it says to.

**Quiescent equivalence hold is orthogonal to autonomous work, not a
special case of `materializing`.** `aggregate_lifecycle`'s "is there genuine
autonomous work pending" fact excludes a `materializing` request whose
`equivalence_disposition` is durably held (`transfers.cohorts
._HELD_DISPOSITIONS`, i.e. `exhausted`) — imported by object identity, not
redefined, so the two call sites cannot silently drift into different
disposition sets. It is the SAME contract `transfers.cohorts
.coordinate_collection` documents as the sole durable state that stops
autonomous materialization for a held request. That contract is provably
consistent everywhere a held request is touched:
- `_process_request` (`transfers._engine_base.TransferEngine`) routes every
  `materializing` row through `_materialize` -> `coordinate_collection` on
  every scheduler tick; `coordinate_collection` reads the identical
  disposition fact and returns immediately for a held row (no proof work, no
  writer) — `aggregate_lifecycle` reads the same fact, never a second
  interpretation of it.
- restart: both readers re-derive disposition fresh from the durable column
  on every pass; there is no in-memory state to lose, so a held row cannot
  silently resume autonomous work nor lose its hold across a restart
  (`test_restart_after_exhaustion_stays_quiescent_and_can_still_recover`).
- wake: the only writer of a held disposition is the bounded proof-retry
  budget in `cohorts._schedule_proof_retry`; the only path back out is an
  explicit operator retry or new proof evidence re-running the mapping —
  never an automatic scheduler tick.
- presentation: a held request never materializes an artifact
  (`coordinate_collection` returns before `super()._materialize` runs), so
  there is no artifact-level row for presentation to misrepresent as active;
  only the parent's own truthful `QUEUED` state surfaces the hold.

Excluding it from "pending" stops it from falsely sticking the parent
`RESOLVING` ("processing") while genuinely no autonomous work is scheduled.
It must NOT, however, be treated as license to complete: a durably held
request means identity remains UNRESOLVED, not proven equivalent, and
completion requires every logical delivery obligation to be satisfied. A held
request has no artifact and so can never appear in `voting_artifacts`; a
completion check over the existing artifacts alone (`artifacts and not pending
and all(... for item in voting_artifacts)`) would silently complete the parent
around an unresolved identity claim exactly as if it had been proven
non-equivalent. `aggregate_lifecycle`'s completion condition therefore also
requires `not quiescent_hold`, so a real artifact finishing while a sibling
sits held settles the parent to the quiescent, nonterminal `QUEUED` wait
(the "quiescent unresolved hold") instead — truthful, not stuck
`RESOLVING` and not falsely `COMPLETED` — until the hold is later resolved
(new proof evidence) or released (e.g. an explicit operator action retiring
the ambiguous claim), at which point the ordinary completion check runs
again and can succeed. The request's own `state` never changes; the
disposition column remains the sole durable "is this hold real" fact, read
directly by `aggregate_lifecycle` in the same transaction as everything
else.

The hold must equally never launder a genuine, INDEPENDENT terminal failure
belonging to a different voting artifact: a real artifact's terminal `ERROR`
must never sit masked behind an unrelated sibling's unresolved hold as
perpetual `QUEUED`. The failure/cancellation checks (`any(item
.state == "error" for item in voting_artifacts) or any(item.state ==
"failed" for item in requests)`, and the all-`cancelled` check) run
BEFORE `elif quiescent_hold`, so a genuine failure or cancellation always
wins; the hold is the LOWEST-precedence fallback, applying only once every
other real fact (active, queued-ish, pending, failed, cancelled) has already
been ruled out.
`test_quiescent_hold_does_not_mask_an_independent_terminal_failure` proves
the FAILED outcome for that topology; the completed-artifact-plus-hold test
proves the QUEUED-not-COMPLETED outcome for its own topology, so the two
cases stay distinct.

**Unknown size is distinct from known-zero — a real three-state model, not
a boolean.** `transfers.models.SizeKnowledge` (`UNKNOWN` / `KNOWN_ZERO` /
`KNOWN_POSITIVE`) is the canonical size-knowledge fact type.
`transfers.filesystem.size_knowledge(expected_bytes, observed_total, *,
affirmative_zero=False)` is the one resolver that produces it: a positive
expected size or executor-reported total resolves `KNOWN_POSITIVE`; `0`
from either source alone is never affirmative evidence and resolves
`UNKNOWN`; `KNOWN_ZERO` is reachable only through the explicit
`affirmative_zero` parameter, which a caller may set only from a genuine,
positively-confirmed zero-length signal (e.g. an HTTP response that itself
carried `Content-Length: 0`), never from a default or an omitted field. No
provider or executor currently wired into this codebase (General HTTP +
aria2, or AllDebrid) has that evidence — every one of them resolves a
reported size through a `value or 0`-shaped fallback that cannot
distinguish an explicit zero from a missing field — so every real call site
today passes `affirmative_zero=False` and can only ever observe `UNKNOWN` or
`KNOWN_POSITIVE`. This is a factual limitation of the current evidence
sources, proven by a static source-scan regression
(`test_general_http_and_aria2_never_pass_affirmative_zero`), not a policy
choice to forbid zero-byte payloads: the parameter exists so a future
provider/executor with a genuine affirmative-zero signal has one canonical
place to report it. `transfers._engine_base.TransferEngine
._execution_result`'s `SUCCEEDED` handling, and `transfers._engine_recovery
.TransferEngine._execution_result`'s mirror-size-refinement override, both
consume `size_knowledge`; when it resolves `UNKNOWN` the observation is
routed through the same verification-failure/recovery path an ordinary
payload mismatch already uses — never silently marked `completed`.
`known_positive_size` (the narrower known-positive-or-`None` resolver
`size_knowledge` is built on) remains available.
`transfers.repository.TransferRepository.refine_execution_total` (a durable
size-truth sink) rejects a non-positive total for the same reason, matching
`accept_execution_total`'s guard.

**One recovery/control-decision semantic owner — no alternate implementation,
refusal stub, or alias below the canonical owner, of ANY responsibility,
capable of mutating execution/recovery lifecycle.** Production
(`application.composition.compose()`) always builds `convergence_engine
.TransferEngine` + `recovery_repository.TransferRepository`. Lower layers may
contain neutral primitives only, and that requirement is satisfied only by
absence, never by a stub, an alias, or a "safe because shadowed" argument: a
dead method is still architectural residue that can be accidentally filled back
in, delegated to, or revived by a later refactor.

Every one of `pause`, `resume`, `pause_all`, `resume_all`, `retry`,
`_reacquire_transfer`, `_renew_source_parent`, `_refresh`,
`_schedule_refresh`, and `_recover_artifact` is absent from
`_engine_base.TransferEngine`, `_engine_recovery.TransferEngine`, and
`engine.TransferEngine` — none of the three defines any of these names —
and each exists exactly once, on `convergence_engine.TransferEngine`, the
sole canonical owner. This is checked directly against each class's own
`__dict__` (`name not in vars(cls)`, per class, never a global/merged
classification that could let a reintroduced method on one lower class hide
behind another lower class's clean state) by
`test_canonical_parent_lifecycle.py
::test_no_alternate_recovery_decision_implementation_below_canonical_owner`,
which also confirms `convergence_engine.TransferEngine` implements every one
of them. Tests that exercise these behaviors build the real production stack
via `canonical_core`/`canonical_pair`/`canonical_p2`/`canonical_runtime`/
`build_canonical_engine`-style fixtures.

`retry` owns BOTH operator-initiated retry and terminal-transfer
reacquisition as two internal branches of the one canonical owner:
`reacquire=True` (the operator's Retry of a transfer already durably
COMPLETED/DELETED — `submit()` never reaches it: a later
submission of the same object is a new lineage) dispatches to `_reacquire_transfer`, defined on
`convergence_engine.TransferEngine` itself, not inherited from below. Its
own helper, `_renew_source_parent` (manifest-member parent re-observation on
`RESOURCE_EXPIRED`), lives with it for the same reason: it mutates durable
transfer/artifact/execution state and is therefore semantic lifecycle
machinery, not a neutral primitive a lower class may own.

`_dispatch`, `_process_executions`, `initialize`, and `reconcile_executions`
remain genuine `super().<name>(` extensions (verified by source inspection,
not assumed) — ordinary OOP refinement, never a second authority.
`_recovery_context`, `_next_alternate_index`, `_candidate_provider_enabled`,
`_execution_result`'s mirror-size-refinement, and collection-affinity/
cohort-locked materialization mechanics remain in `_engine_recovery.py`,
absent from `convergence_engine.TransferEngine`'s own `vars()` and so
legitimately shared by inheritance, never duplicated by it. The structural
test audits the WHOLE MRO below the canonical owner (`_engine_recovery
.TransferEngine`, `engine.TransferEngine`, AND `_engine_base.TransferEngine`
itself) and fails on any shadowed name landing in neither the delegates set
nor the proven-absent semantic-name set — there is no third, silently-omitted
category, and no "verified pure refusal" category: nothing below the
canonical owner refuses.

**A refresh that genuinely fails re-enters ordinary recovery.**
`convergence_engine.TransferEngine._refresh_claimed` returns the real
`NormalizedError` for its `refresh_failed` reason, and `_plan_after_reconcile`
routes that error through the ordinary `_decision_step`/`policy.recover`
cycle, so an artifact whose resource cannot be refreshed retries, switches
candidates, or (once exhausted) fails cleanly, exactly like any other
execution failure, instead of sitting in `refresh_pending` with no further
wake. A refresh failure does not silently re-observe the parent resource for
fresh per-member candidates: a genuinely expired resource with no alternate
candidate fails the artifact cleanly without corrupting an already-completed
sibling.

**Refresh preparation (DP 1.0.18 L1).** A provider whose replacement
material is legitimately prepared over time implements
`CandidateRefreshContinuation` (`transfers/contracts.py`) besides
`CandidateRefresh`. Its `refresh` (and `refresh_prepared`) may then answer
`ResolutionResult(PREPARING, observation=<resource>, preparation_deadline_seconds=<bound>)`:
a provider fact, never a failure. Only such a provider, only with a positive,
finite bound, makes a refresh pending (`_refresh_preparing_answer`); every
other answer keeps its meaning, so providers without the protocol are
unchanged. Core owns the rest:

- *Persistence* (existing storage, no migration): the refresh's own
  `resolution_attempts` row keeps the answer (`state='preparing'`, `result`
  plus core's absolute deadline, decision and candidate), and the artifact's
  `artifact_recovery_state` names it through the existing
  `refresh_inflight_attempt_id`/`refresh_inflight_decision_id` columns
  (`recovery_repository` `hold_refresh_preparation`, `refresh_preparation`,
  `end_refresh_preparation`). Nothing is bound to the request, so an
  already-resolved request is never re-resolved or decomposed by it, and no
  other request or transfer reads it.
- *Scheduling*: the artifact stays `refresh_pending` with `retry_at` at core's
  `resource_poll_interval` (never past the deadline) and quiescence
  `provider_preparing` (presented as the existing "Waiting for provider"). It
  holds no execution, executor slot, resolution slot or lock while it waits.
  The ordinary refresh turn (`_refresh_claimed`) -- from its own poll, Resume,
  operator Retry or startup -- hands the persisted resource to
  `refresh_prepared` (one bounded provider read) instead of calling `refresh`
  again; Pause stops it like any other work.
- *Budget*: the epoch's one refresh reservation is this refresh, still in
  progress; a pending answer counts no failure and reserves nothing more.
- *Outcomes*: candidates complete the refresh exactly as an immediate answer
  does (same artifact, candidate identity, destination and material). A
  provider failure, or core's deadline passing
  (`RESOLUTION_TEMPORARILY_FAILED`/`AFTER_RERESOLUTION`, origin core), ends it
  as the refresh's failure, recorded on its attempt, and re-enters ordinary
  recovery like any refresh failure. A preparation is continued only for the
  same request, provider and candidate; past its deadline only the decision
  that started it ends it, and a later decision starts afresh.
- *Issuance*: the same answer to a dispatch's issuance of transient material
  (`_issued_material`) enters the same preparation
  (`hold_issuance_preparation`) instead of counting as a refusal; without an
  artifact (an evidence sample) it is a temporary refusal. An operator's
  manual source switch needs the source now and refuses a pending answer
  (`manual_failover._refresh_exact`), never binding it to the request.
- *Re-resolution of a materialized request*: when a request that is already
  materialized as exactly one non-terminal artifact of its own is resolved
  again (an operator Retry after its refresh failed the request, an
  operator route switch, an automatic route reselection) and a continuation
  provider answers pending, that answer is never the request's resource
  (`_apply_resolution` -> `_hold_root_preparation`), so its manifest never
  fans out into a second artifact:
  - the artifact's *selected* candidate is that provider's and no route
    replacement is owed: the answer is the artifact's refresh preparation
    (`recovery_repository.hold_root_preparation`). An idle artifact waits on
    it at once; a busy one has it recorded (`adopted`), and its own next
    refresh continues it instead of starting another (an adopted preparation
    past its deadline is abandoned, never that refresh's failure); an
    artifact whose pointer already names an open refresh keeps it, and the
    redundant answer is `released`, unbound. The request returns to
    `resolved`.
  - otherwise (the route moved to that provider): the answer stays the
    request's own route attempt (`hold_request_preparation`: `preparing`,
    no candidate), the request waits `pending` at core's cadence, and each
    resolution turn continues it (`_continued_root_preparation`) by handing
    the provider the request's "no candidate yet" form
    (`refresh_prepared(<no endpoints, refresh_request=request>, resource)`).
    Its candidates are then that attempt's answer through the ordinary
    resolution owner -- the in-place rebuild of the request's artifact, or
    the switch landing (`_land_root_replacement`) when one is owed. Past
    core's deadline the request fails truthfully (its ordinary failure).
  - before asking a provider to resolve such a request at all, a request
    whose artifact already waits on (or has recorded) an in-time preparation
    of that provider is settled `resolved` without the call
    (`settle_root_preparation`): one preparation, whichever runs first.
- *Capacity*: entering a preparation ends any continuation reservation the
  artifact carried, so a waiting artifact never occupies an execution slot.
  The recovery audit records entering and leaving a preparation, not each
  poll; the recovery claim of each poll turn is the ordinary per-turn claim.
- *Deadline ownership split* (AUDIT-1.0.18 R1-D1, accepted temporarily by the
  operator 2026-12-18). Core owns the absolute deadline of every refresh and
  re-resolution preparation above. A request's FIRST resolution answered
  `PREPARING` is not a refresh preparation: it is the request's resource on the
  ordinary resource poll, and a provider bound on it is the provider's own
  (AllDebrid writes its delayed generation's deadline into the resource context
  and ends it in `observe`; `docs/internal/architecture/ALLDEBRID_HOST_RUNTIME.md`
  "Preparation deadline: two owners"). The same ten-minute bound thus has two
  owners. Liveness holds on both paths, and 1.0.18 does not change the recovery
  architecture again to remove the drift. **Future obligation:** when the
  preparation contract is next changed, core applies the one preparation
  deadline to request-side `PREPARING` too, and the provider reports the bound
  (`time_left`) only.

Owner map:

| Responsibility | Owner |
| --- | --- |
| Parent lifecycle decision (sole) | `_repository_base.TransferRepository.aggregate_lifecycle` |
| Recovery decision/application (executor-affecting, sole) | `convergence_engine.TransferEngine` (claim-fenced); no lower class retains an alternate implementation |
| Size-knowledge resolution | `transfers.filesystem.size_knowledge` (`transfers.models.SizeKnowledge`) |
| Equivalence-hold production | `transfers.cohorts` (`_HELD_DISPOSITIONS`) |
| Equivalence-hold consumption (parent truth) | `_repository_base.TransferRepository.aggregate_lifecycle` (same `_HELD_DISPOSITIONS` object) |

Regression coverage: `backend/tests/test_canonical_parent_lifecycle.py`
(including the full-MRO, auto-derived shadowed-method structural proof),
`test_canonical_completion_truth.py`,
`test_equivalence_retry_remediation.py`
(`test_quiescent_equivalence_hold_blocks_completion_until_resolved_or_
released`, `test_quiescent_hold_does_not_mask_
an_independent_terminal_failure`, `test_quiescent_equivalence_hold_
with_no_artifacts_is_queued_not_perpetually_resolving`,
`test_restart_after_exhaustion_stays_quiescent_and_can_still_recover`),
`test_universal_hardening.py`
(`test_unknown_size_zero_byte_success_never_completes`),
`test_multi_mirror_general_http_convergence.py`
(`test_real_aria2_zero_byte_success_never_completes_or_delivers`, a real
GeneralHttpProvider + real Aria2Executor reproduction), and the
canonical-stack tests in `test_universal_lifecycle.py`,
`test_universal_parity.py`, `test_universal_hardening.py`,
`test_pause_resume_recovery.py`, `test_ws2p1_failover_depth.py`,
`test_ws2p1_failover_progress.py`, `test_ws2p1_completion_isolation.py`,
`test_cross_transfer_equivalence.py`, `test_candidate_provenance_
consolidation.py`, `test_details_candidate_presentation.py`,
`test_transfer_recovery_phase2.py` (dispatch-readiness/quiescent-wake
coverage on a `canonical_runtime` fixture), `test_application_
runtime.py`, `test_input_required_lifecycle.py`, `test_pause_lifecycle_
convergence.py`, and `test_transfer_preparing_presentation.py` (bulk pause/
resume/retry/refresh coverage on the canonical stack).

## Universal file-selection / manifest overlay

A capable provider may declare `Capability.FILE_MANIFEST` and report a neutral
`FileManifest` on `ProviderObservation` before the core commits that resource's
executable manifest. The core — not the provider or executor — owns every
selection decision. **Provider preparation, user file-selection authorization,
and executor dispatch are three separate lifecycle dimensions**: provider
preparation is eager and independent of executor capacity; user decision time
begins only when there is an actionable multi-file manifest to decide on;
executor capacity matters only when executable work is ready to dispatch.

Core owns: ALL-vs-explicit-subset policy; the 120-second **user-decision hold**,
anchored exactly once to the first actionable multi-file manifest (whether the
resource is `PREPARING` or `AVAILABLE` at that moment, and however long provider
preparation has taken — there is no submission-relative cutoff), so an actionable
offer never coexists with immediate ALL materialization; the bounded 60-second
**post-`AVAILABLE` manifest-acquisition grace** (only when an `AVAILABLE`
resource still cannot supply a usable manifest — never while `PREPARING`);
durable per-provider-resource selection generations; stale manifest rejection;
fail-closed executable-manifest reconciliation; and the final `SourceEntry`
filtering before child fan-out. Default policy remains ALL. `selection_mode`
gates only whether a *new* selection generation is created (never inferred from
browser presence); once a durable generation exists for a `(request, binding)`
it is authoritative for the rest of that generation's life regardless of the
request's current/defaulted `selection_mode` — a database that predates
`selection_mode` keeps every existing PENDING hold, EXPLICIT subset, and
PREPARING selection opportunity. The Confirm-vs-materialization race is
serialized by durable SQLite (`BEGIN IMMEDIATE` on the selection-generation row),
never an in-memory lock. All timing derives from the injected core clock with
persisted absolute deadlines that survive restart without resetting or
extending.

The 120-second hold is a **maximum unanswered-decision window, not a minimum
delay**: it applies only while `decision == "pending"`. Gate authority and the
scheduling of the wait it produces are one `BEGIN IMMEDIATE` transaction
(`repository.file_selection_gate`), so a stale `WAIT` can never recreate
`retry_at` after Confirm/Close/timeout has settled the decision — a concurrent
settle either commits first (the gate then sees `EXPLICIT`/`ALL` and schedules
nothing) or blocks on the row lock and then releases the wait itself. Confirm
(`→ explicit`) and an active-hold Close (`→ all/closed`) each settle the decision
and, in the *same* transaction, release the selection `retry_at` the gate
scheduled. `retry_at` is multi-purpose (the gate wait, and also provider-failure
backoff via `request_failure`); both the release and the atomic gate reschedule
target only the selection-induced component (`state='waiting' AND error IS
NULL`), never a coexisting legitimate backoff. `decision_deadline` is exposed
only while the decision is pending; the durable `hold_until` is retained as
historical evidence. No new scheduler, lifecycle state, or file-selection worker
is introduced.

The executor still receives ordinary canonical candidates only and knows nothing
about file selection. See [FILE_SELECTION_MANIFEST.md](FILE_SELECTION_MANIFEST.md).
