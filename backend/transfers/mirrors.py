"""Conservative logical-artifact equivalence across independent source scopes."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import logging
import socket

from transfers.input_required import authenticated
from transfers.models import ExecutionSubject
from transfers.models import ArtifactFingerprint, FingerprintKind, InputMethod, InputRequirement
from transfers import size_evidence


logger = logging.getLogger(__name__)
_STRONG_INTEGRITY_ALGORITHMS = {"sha256", "sha512", "blake2", "blake2b", "blake2s"}
# The source server refused to admit the proof's connection right now (its own
# connection limit): no proof was attempted, so none is spent
# (``cohorts._schedule_proof_retry``; ``policy.remote_source_capacity``).
REMOTE_CAPACITY_REASON = "remote_capacity"
_TRANSIENT_REASONS = frozenset({
    "timeout", "dns_failure", "sampler_unavailable", REMOTE_CAPACITY_REASON,
    # Real provider capabilities sometimes answer a bounded Range probe with
    # an ambiguous transport fact rather than trustworthy evidence (DP 1.0.12
    # false-negative repair, Section 4D/Case 4). Neither means the artifacts
    # differ; both must reuse the existing bounded proof-retry machinery
    # instead of becoming a permanent independent-artifact decision on the
    # first ambiguous observation.
    "range_unsupported", "incomplete_representation",
})
_CONTRADICTORY_REASONS = frozenset({"size_disagreement", "sample_mismatch", "integrity_mismatch"})
# No proof can be established for this candidate by construction, as opposed
# to a proof attempt that ran and yielded unusable material evidence:
#   * ``sampler_unsupported`` -- no sampling capability exists at all (no
#     capable executor, or a sampler that reports no fingerprint for this
#     route); nothing was sampled, so it says nothing about the material;
#   * ``ambiguous_mapping`` -- the candidate matches more than one canonical
#     target, so no unique mapping can ever be proven (never guess).
_PROOF_UNAVAILABLE_REASONS = frozenset({"sampler_unsupported", "ambiguous_mapping"})
# ``input_required`` -- the sampler reached the candidate and reports that its
# evidence exists but acquiring it definitively requires transient operator
# input. That is neither proof of difference nor absence of any possible
# proof, so it is deliberately in none of the sets above or below: it is an
# unresolved, non-retryable pairing that holds the writer barrier. For a
# request's OWN candidate the cohort owner turns it into the one INPUT_REQUIRED
# lifecycle (``EvidenceContext.requirement_for``); for a peer candidate no
# challenge can be raised on this request's behalf, so the hold stands.
# ``name_independent_unproven``: two standalone objects whose names differ were
# compared by content and the proof did not decide (``shared_evidence``). It
# is reported as what it is -- a comparison attempted and unresolved -- yet,
# like a name mismatch, never holds a writer barrier.
NAME_INDEPENDENT_UNPROVEN = "name_independent_unproven"
_NONPAIRING_REASONS = frozenset({
    "same_candidate", "non_independent_source", "logical_pairing_mismatch",
    "size_disagreement", "sample_mismatch", "integrity_mismatch", NAME_INDEPENDENT_UNPROVEN,
})
# Unresolved-proof reasons for which the bounded sampler DID reach a material
# endpoint and received an ordinary response, yet could not establish
# trustworthy identity or completeness (e.g. a short 200 that is implausible as
# the whole declared representation). Proof is unavailable; the material is not
# thereby known to be unusable, so once bounded proof has exhausted with no
# canonical writer anywhere, one provisional writer may still make progress and
# final material verification remains the arbiter. Deliberately narrow:
#   * ``range_ignored`` (e.g. a 200 with Content-Length 0) is a degenerate
#     response, not a usable representation -- never eligible (transfer 286);
#   * ``range_unsupported`` is emitted by the sampler for ANY non-200/206
#     status, HTTP errors included, so it does not show a usable endpoint was
#     reached -- not eligible;
#   * security/policy rejections (``destination_rejected``, ...) and every
#     contradictory or structural reason are never eligible.
_PROVISIONAL_WRITER_REASONS = frozenset({"incomplete_representation"})


class EvidenceKind(str):
    STRONG_INTEGRITY = "strong_integrity"
    FULL_CONTENT_SAMPLE = "full_content_sample"
    PREFIX_CONTENT_SAMPLE = "prefix_content_sample"
    # Resolver-attested identity (DP 1.0.12 canonical architecture correction,
    # Workstream B): both independent-source candidates carry a
    # ``ResolverArtifactIdentityEvidence`` whose normalized resolved name and
    # exact positive byte size agree. A durably distinguishable member of this
    # same taxonomy -- never a parallel signal invisible to code that already
    # inspects ``EvidenceKind`` for presentation/audit/diagnostics -- proving
    # one canonical artifact without live content sampling.
    RESOLVER_ATTESTED = "resolver_attested"
    UNAVAILABLE = "unavailable"


class EvidenceFailureClass(str):
    NONE = "none"
    TRANSIENT = "transient"
    CONTRADICTORY = "contradictory"
    STRUCTURAL = "structural"


@dataclass(frozen=True)
class EquivalenceEvidence:
    kind: str
    total_bytes: int = 0
    reason: str = ""

    @property
    def proves_individual(self) -> bool:
        return self.kind in {
            EvidenceKind.STRONG_INTEGRITY, EvidenceKind.FULL_CONTENT_SAMPLE, EvidenceKind.RESOLVER_ATTESTED,
        }

    @property
    def proves_collection_member(self) -> bool:
        return self.kind in {
            EvidenceKind.STRONG_INTEGRITY,
            EvidenceKind.FULL_CONTENT_SAMPLE,
            EvidenceKind.PREFIX_CONTENT_SAMPLE,
            EvidenceKind.RESOLVER_ATTESTED,
        }

    @property
    def failure_class(self) -> str:
        if self.kind != EvidenceKind.UNAVAILABLE:
            return EvidenceFailureClass.NONE
        if self.reason in _TRANSIENT_REASONS:
            return EvidenceFailureClass.TRANSIENT
        if self.reason in _CONTRADICTORY_REASONS:
            return EvidenceFailureClass.CONTRADICTORY
        return EvidenceFailureClass.STRUCTURAL

    @property
    def retryable(self) -> bool:
        return self.reason in _TRANSIENT_REASONS and self.kind in {
            EvidenceKind.UNAVAILABLE,
            EvidenceKind.PREFIX_CONTENT_SAMPLE,
        }

    @property
    def unresolved_pairing(self) -> bool:
        """True when this failure cannot rule out an otherwise plausible pair."""
        return (
            self.kind == EvidenceKind.UNAVAILABLE
            and self.reason not in _NONPAIRING_REASONS
            and self.failure_class != EvidenceFailureClass.CONTRADICTORY
        )

    @property
    def eligible_for_provisional_writer_after_exhaustion(self) -> bool:
        """True when this failed proof says "identity cannot be proven
        automatically" about a candidate whose endpoint the sampler did reach
        (``_PROVISIONAL_WRITER_REASONS``), rather than "this source is not a
        usable writer". Only meaningful once bounded proof has exhausted; the
        consumer additionally requires that no canonical writer exists. Never
        implies identity or independence."""
        return self.kind == EvidenceKind.UNAVAILABLE and self.reason in _PROVISIONAL_WRITER_REASONS

    @property
    def proof_structurally_unavailable(self) -> bool:
        """True when no proof can be established for this candidate by
        construction (no sampling capability, or no unique mapping is
        possible), as opposed to a proof attempt that ran and yielded unusable
        material evidence. Orthogonal to ``retryable`` and to
        ``unresolved_pairing``: the consumer decides what structural absence
        of proof permits."""
        return self.kind == EvidenceKind.UNAVAILABLE and self.reason in _PROOF_UNAVAILABLE_REASONS


class EvidenceContext:
    """Fingerprint acquisitions already made within ONE cohort coordination
    decision (``transfers.cohorts.coordinate_collection`` uses exactly one per
    call; the materialization owner creates it and drops it on return).

    It only avoids asking the same executor for the same candidate's
    fingerprint twice inside that decision; what a fingerprint MEANS is still
    decided, every time, by ``shared_evidence`` / ``self_evidence`` below, so
    classification is identical with or without it. It is not a truth
    authority: it is never persisted, never module-level, never shared between
    decisions, and nothing reads lifecycle state from it -- the next scheduler
    decision starts empty and re-acquires evidence normally.

    Entries are keyed by the candidate's immutable durable identity together
    with the byte size the sampler is given for it (the two inputs that select
    a sample) -- never by a name, host or other display string. A failed
    acquisition is remembered for the decision exactly like a successful one,
    so one decision observes each candidate once; whether another attempt is
    made at all remains the bounded proof-retry policy's decision.

    The same acquisition may need transient operator input. A decision that
    continues an answered evidence challenge is given that input for exactly
    the challenged candidate identity, so the SAME acquisition continues
    (``CandidateSamplingContinuation``) inside the ordinary decision. When the
    materialization owner binds the decision to the authentication-input owner
    (``bind``), a requirement from one of the deciding request's OWN candidates
    is first matched there, so USER_SUPPLIED material the lineage already holds
    continues the acquisition without asking anyone. The context also records
    which candidates still answered with an ``InputRequirement`` so the cohort
    owner can route a request's own requirement to the one INPUT_REQUIRED
    lifecycle, and which proofs were made with input (``supplied``) so the
    materialization owner hands that input, once, to the writer it admits.
    Input placed here is owned by the decision from then on: the
    materialization owner hands it off or discards it.

    A PEER candidate (one the deciding request does not own) that requires
    input and carries no retained neutral evidence may be sampled once with a
    proof-only lease from the authentication-input owner. The lease is ended
    at once and never supplied, so it can reach no writer; only the neutral
    fingerprint it acquired is kept (``borrowed``), for the canonical evidence
    owner to retain."""

    __slots__ = ("_fingerprints", "_inputs", "_requirements", "_proven", "_supplied", "_borrowed", "_auth",
                 "_material", "_request_context")

    # Bounded: each rejected material is excluded from the next match.
    _MATCH_ATTEMPTS = 3

    def __init__(self, inputs=None):
        self._fingerprints = {}
        self._inputs = dict(inputs or {})
        self._requirements = {}
        self._proven = {}
        self._supplied = {}
        self._borrowed = {}
        self._auth = None
        self._material = {}
        self._request_context = None

    def bind(self, auth) -> None:
        """Bind the deciding request's authentication-input matcher."""
        self._auth = auth

    async def _context(self, candidate):
        """The submission context core holds for the deciding request's transfer
        (``transfers.request_context``), asked once per decision -- for one of that
        request's OWN candidates only. A peer's candidate never uses this lineage's
        sign-in, exactly as it never uses its input material; None unbound."""
        if self._auth is None or not self._auth.owns(candidate):
            return None
        if self._request_context is None:
            self._request_context = (await self._auth.request_context(),)
        return self._request_context[0]

    async def _held(self, subject) -> dict:
        """``{"request_context": ...}`` for a read of the deciding request's own candidate when core
        holds its submission's context; else nothing, so the call is exactly what it always was."""
        held = await self._context(subject.candidate)
        return {"request_context": held} if held else {}

    async def _sample(self, executor, subject):
        """One sample, with the context core hands a read of the deciding request's own candidate."""
        return await executor.fingerprint(subject, **await self._held(subject))

    async def _sample_with_input(self, executor, subject, submitted):
        return await executor.fingerprint_with_input(subject, submitted, **await self._held(subject))

    async def material(self, candidate):
        """``candidate`` itself, or -- when its durable form holds only the
        fact of transient execution material -- that material issued in memory
        for THIS decision by the bound engine (``None`` when nothing can issue
        it). Issued once per decision, like a fingerprint; never persisted and
        never carried to another decision."""
        if not _unread(candidate):
            return candidate
        if self._auth is None:
            return None
        key = str(candidate.id)
        if key not in self._material:
            try:
                self._material[key] = (await self._auth.material(candidate), None)
            except Exception as exc:
                self._material[key] = (None, exc)
        material, error = self._material[key]
        if error is not None:
            raise error
        return material

    async def fingerprint(self, executor, candidate):
        key = (str(candidate.id), max(0, int(candidate.expected_bytes or 0)))
        if key not in self._fingerprints:
            submitted = self._inputs.pop(key[0], None)
            subject = ExecutionSubject.of(candidate)
            try:
                if any(endpoint.transient for endpoint in candidate.endpoints):
                    # Provider-issued transient material: no operator input
                    # applies to it, so a requirement proves nothing and is
                    # never asked -- no question ever carries its address.
                    if submitted is not None:
                        submitted.discard()
                    sample = await self._sample(executor, subject)
                    if isinstance(sample, InputRequirement):
                        sample = None
                elif submitted is not None and executor.capabilities.transient_input:
                    sample = await self._with_input(executor, subject, candidate, submitted, self._MATCH_ATTEMPTS)
                else:
                    if submitted is not None:
                        submitted.discard()
                    sample = await self._sample(executor, subject)
                    if (isinstance(sample, InputRequirement) and executor.capabilities.transient_input
                            and self._auth is not None):
                        if self._auth.owns(candidate):
                            sample = await self._matched(executor, subject, candidate, sample, self._MATCH_ATTEMPTS)
                        elif candidate.content_evidence is None:
                            sample = await self._proof_leased(executor, subject, candidate, sample)
                    sample = _retained(candidate, sample)
                self._fingerprints[key] = (sample, None)
            except Exception as exc:
                self._fingerprints[key] = (None, exc)
            sample = self._fingerprints[key][0]
            if askable(candidate, sample):
                self._requirements[key[0]] = (executor.descriptor.id, sample)
        sample, error = self._fingerprints[key]
        if error is not None:
            raise error
        return sample

    def requirement_for(self, candidates):
        """The first of ``candidates`` (in the given order) whose evidence
        acquisition requires operator input in this decision, as
        ``(candidate, integration_id, requirement)``; ``None`` otherwise."""
        for candidate in candidates:
            found = self._requirements.get(str(candidate.id))
            if found is not None:
                return candidate, found[0], found[1]
        return None

    def proven_evidence(self, candidate_id):
        """The usable evidence this decision's transient input produced for
        ``candidate_id``, or ``None``."""
        return self._proven.get(str(candidate_id))

    def proven_items(self):
        """Every ``(candidate id, evidence)`` transient input proved for this decision."""
        return list(self._proven.items())

    def carry(self):
        """This context's neutral acquisitions -- never input, never a
        requirement to ask, never a sample that only waited on another
        consumer's validation -- for the SAME request's next decision
        (``seed``): an answered question's authentication boundary proves its
        candidate once, and the decision that follows reads that proof."""
        fingerprints = {key: entry for key, entry in self._fingerprints.items()
                        if not isinstance(entry[0], InputRequirement)
                        and str(getattr(entry[0], "reason", "") or "") != "input_pending"}
        return fingerprints, dict(self._proven)

    def seed(self, carried) -> None:
        """Adopt what ``carry`` kept for this request (nothing already acquired is replaced)."""
        fingerprints, proven = carried
        for key, entry in fingerprints.items():
            self._fingerprints.setdefault(key, entry)
        for candidate_id, sample in proven.items():
            self._proven.setdefault(candidate_id, sample)

    def take_borrowed(self):
        """Every ``(candidate id, evidence)`` a proof lease acquired in this
        decision -- neutral evidence only, never input -- exactly once."""
        borrowed = list(self._borrowed.items())
        self._borrowed.clear()
        return borrowed

    def take_supplied(self):
        """Every ``(candidate id, executor id, input)`` that proved evidence in
        this decision, handed to the materialization owner exactly once; any
        input still borrowed but never used is discarded here."""
        for submitted in self._inputs.values():
            submitted.discard()
        self._inputs.clear()
        supplied = [(candidate_id, executor_id, submitted)
                    for candidate_id, (executor_id, submitted) in self._supplied.items()]
        self._supplied.clear()
        return supplied

    async def _with_input(self, executor, subject, candidate, submitted, attempts):
        async def accepted():
            # The transport accepted this material: that verdict settles it
            # now, while the evidence read it authenticated for goes on.
            if self._auth is not None:
                await self._auth.settle(submitted, accepted=True, candidate=candidate)

        sample = await authenticated(self._sample_with_input(executor, subject, submitted), submitted, accepted)
        if sample is not None and not isinstance(sample, InputRequirement) \
                and _fingerprint_kind(sample) != FingerprintKind.UNAVAILABLE.value:
            self._proven[str(candidate.id)] = sample
            self._supplied[str(candidate.id)] = (executor.descriptor.id, submitted)
            if self._auth is not None and not submitted.accepted_by_transport:
                await self._auth.settle(submitted, accepted=True, candidate=candidate)
            return sample
        if submitted.accepted_by_transport:
            # Accepted, then no usable evidence (a timeout, a vanished file):
            # the evidence outcome is its own fact, never a credential verdict.
            if isinstance(sample, InputRequirement):
                if sample.authority and self._auth is not None and self._auth.owns(candidate):
                    # Accepted by its own authority, then asked by the one the
                    # address moved to: that authority's own match comes next.
                    return await self._matched(executor, subject, candidate, sample, attempts - 1)
                return sample
            submitted.discard()
            return sample
        if isinstance(sample, InputRequirement) and self._auth is not None:
            # The transport definitively refused this material: it is rejected
            # for this lineage and scope and never offered again. Its next
            # requirement travels with the refusal (the neutral outcome).
            await self._auth.settle(submitted, accepted=False, requirement=sample, candidate=candidate)
            submitted.discard()
            if self._auth.owns(candidate):
                return await self._matched(executor, subject, candidate, sample, attempts - 1)
            return sample
        submitted.discard()
        return sample

    async def _proof_leased(self, executor, subject, candidate, requirement):
        """Sample a peer's candidate once with a proof-only lease; the lease
        is ended whatever happens, and only a definitive refusal (the sampler
        answering with a requirement again) invalidates the lent material."""
        lease = await self._auth.proof_lease(candidate, requirement)
        if lease is None:
            return requirement
        rejected = False
        try:
            sample = await self._sample_with_input(executor, subject, lease)
            rejected = isinstance(sample, InputRequirement)
        finally:
            await self._auth.end_proof_lease(lease, rejected=rejected)
            lease.discard()
        if sample is not None and not rejected and _fingerprint_kind(sample) != FingerprintKind.UNAVAILABLE.value:
            self._borrowed[str(candidate.id)] = sample
        return sample

    async def _matched(self, executor, subject, candidate, requirement, attempts):
        """Match a requirement of the deciding request's own candidate against
        the authentication-input owner and continue the SAME acquisition."""
        if attempts <= 0:
            return requirement
        resolution = await self._auth.resolve(candidate, requirement)
        if resolution.outcome == "satisfied":
            return await self._with_input(executor, subject, candidate, resolution.submitted, attempts)
        if resolution.outcome == "challenge":
            return resolution.requirement
        if resolution.outcome == "identity_changed":
            return ArtifactFingerprint(0, "", FingerprintKind.UNAVAILABLE, "destination_rejected")
        # Another consumer is validating the same material: an unresolved
        # fact for this decision, never a second prompt.
        return ArtifactFingerprint(0, "", FingerprintKind.UNAVAILABLE, "input_pending")


def askable(candidate, sample) -> bool:
    """Only a candidate that advertises every requested input method may ever
    ask its operator; anything else stays an unresolved proof. Confirming an
    identity alone is an answer, not a transport method."""
    return isinstance(sample, InputRequirement) and {
        item.method for item in sample.methods if item.method != InputMethod.SERVER_IDENTITY
    } <= set(candidate.accepted_input_methods)


def _retained(candidate, sample):
    """A live acquisition that would need operator input this decision does
    not hold falls back to the candidate's retained neutral content evidence
    (``TransferCandidate.content_evidence``), when it has any. The credential
    that once proved it is never involved."""
    if isinstance(sample, InputRequirement) and candidate.content_evidence is not None:
        return candidate.content_evidence
    return sample


def _unread(candidate) -> bool:
    """Whether ``candidate`` holds only the durable fact of transient execution
    material: nothing a sample could read until it is issued again."""
    return any(endpoint.transient and not endpoint.address for endpoint in candidate.endpoints)


async def _material(candidate, context: EvidenceContext | None):
    """What a sample of ``candidate`` reads: itself, or its transient material
    issued in memory for the deciding context; ``None`` when unreadable."""
    if context is not None:
        return await context.material(candidate)
    return None if _unread(candidate) else candidate


async def _fingerprint(executor, candidate, context: EvidenceContext | None):
    if context is None:
        return _retained(candidate, await executor.fingerprint(ExecutionSubject.of(candidate)))
    return await context.fingerprint(executor, candidate)


def _sampler(candidate, registry):
    """The core-selected claimant for the candidate's pre-materialization
    subject -- the SAME router dispatch uses -- when it declares neutral
    candidate sampling; ``None`` otherwise. Never a scheme or name lookup."""
    if _unread(candidate):
        # Transient execution material is never in durable hand: until it is
        # issued again (``_material``) there is nothing a proof could read --
        # no sampling capability, never a hold.
        return None
    executor = registry.executor_for_subject(ExecutionSubject.of(candidate))
    return executor if executor is not None and executor.capabilities.candidate_sampling else None


def _normalized_algorithm(value: str) -> str:
    return "".join(ch for ch in str(value).strip().lower() if ch.isalnum())


def _strong_integrity(candidate):
    result = set()
    for item in candidate.integrity:
        algorithm = _normalized_algorithm(item.algorithm)
        digest = str(item.digest).strip().lower()
        if algorithm in _STRONG_INTEGRITY_ALGORITHMS and digest:
            result.add((algorithm, digest))
    return result


def logical_key(candidate) -> str:
    """Normalized logical path used only as a pairing key, never identity proof."""
    value = str(candidate.relative_path or candidate.name or "").replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    return "/".join(part for part in value.split("/") if part not in {"", "."}).casefold()


def _source_key(candidate):
    source = candidate.source_identity
    if source is not None and str(source.scope).strip() and str(source.key).strip():
        return "source", str(source.scope), str(source.key)
    # Legacy/test providers that predate explicit source_identity still carry a
    # unique durable candidate identity. Production resolvers should provide the
    # stronger explicit source scope wherever one exists.
    return "candidate", str(candidate.id)


def source_key(candidate):
    """The one source a candidate is reached through (``_source_key``): two
    candidates with one key are routes of one server's object."""
    return _source_key(candidate)


def _sample_size_compatible_with_reports(actual_size, left, right) -> bool:
    """A discovered actual size must respect every *known* advance report.

    An unknown reported size (0/absent) imposes no consistency requirement of
    its own -- it is "unknown, not proof of difference" (DP 1.0.12 Section 9),
    never a reason to treat otherwise-agreeing sampled content as mismatched.
    """
    actual = size_evidence.positive_size(actual_size)
    if actual is None:
        return False
    for reported in (left.expected_bytes, right.expected_bytes):
        known = size_evidence.positive_size(reported)
        if known is not None and not size_evidence.reported_sizes_compatible(actual, known):
            return False
    return True


def _names_agree(left, right) -> bool:
    """Both candidates name the same known logical path (``logical_key``)."""
    key = logical_key(left)
    return bool(key) and key == logical_key(right)


def _standalone(candidate) -> bool:
    """A candidate of a standalone object: it carries no collection-relative
    member path, so it stands for one whole independently submitted object
    rather than one slot of a collection, manifest or explicit mapping."""
    return not str(candidate.relative_path or "").strip()


def _transient(candidate) -> bool:
    """A provider-issued route (``Endpoint.transient``): its issuance may be
    single-use, expiring or quota-counted, so no optional proof reads it."""
    return any(endpoint.transient for endpoint in candidate.endpoints)


def _name_independent_pair(left, right) -> bool:
    """Whether two standalone objects whose names differ (or are unknown) may
    still be compared by content, once the caller has established that their
    names need not bind (``names_bind=False``: a standalone request against a
    standalone owner of another transfer within its principal scope --
    ``cohorts.coordinate_collection``). What admits such a pair is a reliable
    narrowing fact both sides report -- a shared strong whole-file digest, or
    an equal known positive size -- or, when either size is unknown, the
    bounded sample itself: it reports each object's total length, and only
    equal lengths with equal full samples prove anything
    (``_compare_samples``). Every narrowing fact except a shared strong
    digest leads to a sample, so a pair with a provider-issued transient
    route is admitted only by a shared digest, whatever its sizes. Two KNOWN
    sizes that differ never pair. Collection members keep their
    logical-slot correspondence."""
    if not (_standalone(left) and _standalone(right)):
        return False
    if _strong_integrity(left) & _strong_integrity(right):
        # Decided by the digests themselves (``_presampling_evidence``): no
        # route is read, transient or not.
        return True
    if _transient(left) or _transient(right):
        # Anything else would need a sample, and no optional proof reads a
        # provider-issued route -- whatever the sizes say.
        return False
    left_size = size_evidence.positive_size(left.expected_bytes)
    right_size = size_evidence.positive_size(right.expected_bytes)
    if left_size is not None and right_size is not None:
        return left_size == right_size
    return True


def _object_coordinate(candidate) -> str:
    evidence = candidate.resolver_identity_evidence
    return str(getattr(evidence, "object_coordinate", "") or "") if evidence is not None else ""


def pairing_failure(left, right, *, names_bind: bool = True) -> str:
    """Return the exact cheap pairing rejection reason; empty means pairable.

    Two candidates of one source are never independent corroboration of each
    other. Only when their providers stated the SAME canonical remote coordinate
    (``ResolverArtifactIdentityEvidence.object_coordinate``) may they still be
    compared -- and then only by the ordinary material evidence below: an
    address is not identity, since a server may replace the contents at one
    path. Strong affirmative identity is the other exception: two routes that
    both carry the same strong whole-file digest (``_strong_integrity``) name
    one artifact whichever server reaches them, so they are compared too and
    proven by that digest -- which final verification still enforces on the
    material. Different or missing coordinates without it stay
    ``non_independent_source``.

    Names bind a pair unless the caller says they need not
    (``names_bind=False``, decided per target by the cohort owner): then two
    standalone objects whose names differ are still compared when a reliable
    narrowing fact admits them (``_name_independent_pair``); without one they
    stay ``logical_pairing_mismatch``, and ``shared_evidence`` lets such a pair
    decide only by individual proof or contradiction. Collection members (any
    candidate with a member path) always pair only on their logical slot."""
    if str(left.id) == str(right.id):
        return "same_candidate"
    if (_source_key(left) == _source_key(right)
            and (not _object_coordinate(left) or _object_coordinate(left) != _object_coordinate(right))
            and not _strong_integrity(left) & _strong_integrity(right)):
        return "non_independent_source"
    if not _names_agree(left, right) and (names_bind or not _name_independent_pair(left, right)):
        return "logical_pairing_mismatch"
    left_size = size_evidence.positive_size(left.expected_bytes)
    right_size = size_evidence.positive_size(right.expected_bytes)
    # An unknown reported size (common for ordinary General HTTP candidates,
    # which never populate expected_bytes) is unknown, not proof of
    # difference -- it must not permanently block a pair from ever reaching
    # bounded content evidence. Only two *known* positive reports that are
    # themselves incompatible are cheap, structural negative evidence.
    if left_size is not None and right_size is not None and not size_evidence.reported_sizes_compatible(left_size, right_size):
        return "size_disagreement"
    return ""


def comparable(left, right):
    """Cheap bounded pairing prefilter only; this never proves equivalence by itself."""
    return not pairing_failure(left, right)


def _unavailable(reason: str) -> EquivalenceEvidence:
    return EquivalenceEvidence(EvidenceKind.UNAVAILABLE, reason=reason)


def _normalized_resolver_name(value: str) -> str:
    return str(value or "").strip().casefold()


def _resolver_attested_evidence(left, right) -> EquivalenceEvidence | None:
    """Cheap direct proof from independent resolver-attested identity facts.

    Only ``ResolverArtifactIdentityEvidence`` -- a fact the resolver/provider
    itself asserted (``transfers.models.TransferCandidate
    .resolver_identity_evidence``) -- may satisfy this; ordinary reported
    ``expected_bytes``/``name`` (the generic-HTTP case) never does, because
    this function never reads them. The caller consults it only for two
    independent source identities (``shared_evidence``). Returns ``None`` -- not
    ``UNAVAILABLE`` -- when no resolver-attested proof applies, so the caller
    falls through to the ordinary sampling-evidence path unmodified.
    """
    left_evidence = left.resolver_identity_evidence
    right_evidence = right.resolver_identity_evidence
    if left_evidence is None or right_evidence is None:
        return None
    left_name = _normalized_resolver_name(left_evidence.resolved_name)
    right_name = _normalized_resolver_name(right_evidence.resolved_name)
    if not left_name or left_name != right_name:
        return None
    left_bytes = size_evidence.positive_size(left_evidence.exact_bytes)
    right_bytes = size_evidence.positive_size(right_evidence.exact_bytes)
    if left_bytes is None or right_bytes is None or left_bytes != right_bytes:
        return None
    return EquivalenceEvidence(EvidenceKind.RESOLVER_ATTESTED, left_bytes)


def _fingerprint_kind(value) -> str:
    try:
        return str(value.kind.value)
    except AttributeError:
        return str(getattr(value, "kind", FingerprintKind.FULL_CONTENT_SAMPLE))


def _diagnose(left, right, evidence: EquivalenceEvidence, pair_reason: str = "") -> EquivalenceEvidence:
    """Emit only sanitized equivalence facts: never endpoints, headers or secrets."""
    logger.debug(
        "cross-transfer equivalence artifact=%r candidate_size=%d canonical_size=%d pairable=%s "
        "source_independent=%s evidence=%s reason=%s failure_class=%s",
        logical_key(right) or logical_key(left),
        max(0, int(right.expected_bytes or 0)),
        max(0, int(left.expected_bytes or 0)),
        not bool(pair_reason),
        _source_key(left) != _source_key(right),
        evidence.kind,
        evidence.reason or "none",
        evidence.failure_class,
    )
    return evidence


def _integrity_evidence(left, right, *, veto: bool = False) -> EquivalenceEvidence | None:
    """What comparable strong whole-file digests decide on their own: a shared
    one proves the object (STRONG_INTEGRITY, at the established ``left``
    side's reported size -- a content fingerprint, when sampled, replaces it
    with the discovered size); one algorithm both report with differing
    digests is an affirmative contradiction (``integrity_mismatch``).
    Incomparable or weak digests decide nothing (``None``).

    ``veto``: for the newly eligible proofs (completed-material reuse, and
    pairs admitted only past their names) ANY comparable algorithm that
    disagrees is a contradiction, even beside another algorithm that matches
    -- a matching SHA-256 never conceals a contradictory SHA-512. Established
    pairs keep their unchanged precedence (``veto=False``)."""
    left_integrity = _strong_integrity(left)
    right_integrity = _strong_integrity(right)
    if veto:
        for algorithm in {name for name, _ in left_integrity} & {name for name, _ in right_integrity}:
            if not {digest for name, digest in left_integrity if name == algorithm} & {
                    digest for name, digest in right_integrity if name == algorithm}:
                return _diagnose(left, right, _unavailable("integrity_mismatch"))
    if left_integrity & right_integrity:
        return _diagnose(
            left,
            right,
            EquivalenceEvidence(EvidenceKind.STRONG_INTEGRITY, int(left.expected_bytes)),
        )
    left_by_algorithm = {algorithm for algorithm, _ in left_integrity}
    right_by_algorithm = {algorithm for algorithm, _ in right_integrity}
    if left_by_algorithm & right_by_algorithm:
        return _diagnose(left, right, _unavailable("integrity_mismatch"))
    return None


def material_reference(candidates, selected: int, size: int):
    """The completed artifact's own facts a local-material proof compares
    against: the candidate that acquired the material (``selected``), at the
    artifact's recorded size, carrying only the strong digests that are
    authoritative for it -- a digest algorithm on which the artifact's own
    candidates disagree is stale or contradictory evidence and is dropped,
    never used to contradict anyone. ``None`` without candidates."""
    if not candidates:
        return None
    chosen = candidates[selected] if 0 <= int(selected) < len(candidates) else candidates[0]
    conflicting = _conflicting_algorithms(candidates)
    kept = tuple(item for item in chosen.integrity
                 if _normalized_algorithm(item.algorithm) in _STRONG_INTEGRITY_ALGORITHMS
                 and _normalized_algorithm(item.algorithm) not in conflicting)
    return replace(chosen, integrity=kept, expected_bytes=int(size))


def _conflicting_algorithms(candidates) -> frozenset:
    """The strong algorithms on which one artifact's own candidates disagree:
    stale or contradictory evidence about it, never authority against
    anyone else."""
    digests = {}
    for candidate in candidates:
        for algorithm, digest in _strong_integrity(candidate):
            digests.setdefault(algorithm, set()).add(digest)
    return frozenset(algorithm for algorithm, values in digests.items() if len(values) > 1)


def integrity_veto(owner, incoming, *, past_names: bool = False) -> EquivalenceEvidence | None:
    """The one pass over EVERY applicable source, before any single source may
    prove a newly eligible equivalence: ``integrity_mismatch`` when a
    comparable strong digest the owner holds authoritatively (``owner``: the
    owning artifact's candidates -- an algorithm they disagree on themselves is
    dropped as stale) differs from ANY of ``incoming`` (the alternative
    sources of the one standalone object requested), so a matching source
    never conceals a contradicting one; otherwise ``None``. Pure: digests are
    facts already held, no route is read. Incomparable or weak digests decide
    nothing. With ``past_names`` (an owner the request may be compared with
    past its name) it is skipped only when EVERY owner/source pair agrees in
    name -- then established same-name comparison keeps its precedence; once
    any pair differs, every pair against that owner is judged this way
    (failing closed: an independent acquisition, never a merge). Without it
    (completed-material reuse, newly eligible whatever the names) always."""
    owner = tuple(owner)
    if not owner:
        return None
    if past_names and all(_names_agree(left, right) for left in owner for right in incoming):
        return None
    conflicting = _conflicting_algorithms(owner)
    authoritative = tuple({(item.algorithm, item.digest): item for candidate in owner for item in candidate.integrity
                           if _normalized_algorithm(item.algorithm) in _STRONG_INTEGRITY_ALGORITHMS
                           and _normalized_algorithm(item.algorithm) not in conflicting}.values())
    reference = replace(owner[0], integrity=authoritative)
    for candidate in incoming:
        evidence = _integrity_evidence(reference, candidate, veto=True)
        if evidence is not None and evidence.failure_class == EvidenceFailureClass.CONTRADICTORY:
            return evidence
    return None


def _presampling_evidence(left, right, names_bind: bool = True) -> EquivalenceEvidence | None:
    """The evidence ``shared_evidence`` decides WITHOUT sampling either side
    (a pairing rejection, strong integrity, an integrity mismatch, resolver
    attestation), or ``None`` when proof needs sampled content. Pure."""
    pair_reason = pairing_failure(left, right, names_bind=names_bind)
    if pair_reason:
        return _diagnose(left, right, _unavailable(pair_reason), pair_reason)

    # A pair admitted only past its names is a newly eligible proof: any
    # comparable digest contradiction vetoes it (``_integrity_evidence``).
    integrity = _integrity_evidence(left, right, veto=not names_bind and not _names_agree(left, right))
    if integrity is not None:
        return integrity

    # Resolver attestation is corroboration by two independent resolvers; two
    # routes of one source (pairable only through one stated coordinate) must
    # prove themselves from material evidence instead.
    resolver_evidence = (_resolver_attested_evidence(left, right)
                         if _source_key(left) != _source_key(right) else None)
    if resolver_evidence is not None:
        return _diagnose(left, right, resolver_evidence)
    return None


def requires_sampling(left, right) -> bool:
    """Whether proving ``left`` and ``right`` one object needs sampled content
    of both -- exactly when ``shared_evidence`` samples them. I/O-free."""
    return _presampling_evidence(left, right) is None


def _compare_samples(left, right, a, b) -> EquivalenceEvidence:
    """Classify two acquired, usable samples -- ``a`` of ``left``'s object and
    ``b`` of ``right``'s -- by the one comparison every proof uses."""
    a_kind = _fingerprint_kind(a)
    b_kind = _fingerprint_kind(b)
    # Fingerprinting supplies a discovered payload size. It must remain
    # plausible against both pre-download reports, and two independently
    # sampled representations must agree on the actual payload length.
    if (
        not _sample_size_compatible_with_reports(a.total_bytes, left, right)
        or not _sample_size_compatible_with_reports(b.total_bytes, left, right)
        or int(a.total_bytes) != int(b.total_bytes)
    ):
        return _diagnose(left, right, _unavailable("size_disagreement"))
    actual_size = int(a.total_bytes)

    if a_kind == FingerprintKind.FULL_CONTENT_SAMPLE.value and b_kind == FingerprintKind.FULL_CONTENT_SAMPLE.value:
        if str(a.signature).strip() and a.signature == b.signature:
            return _diagnose(
                left,
                right,
                EquivalenceEvidence(EvidenceKind.FULL_CONTENT_SAMPLE, actual_size),
            )
        return _diagnose(left, right, _unavailable("sample_mismatch"))

    a_prefix = str(getattr(a, "prefix_signature", "") or (
        a.signature if a_kind == FingerprintKind.PREFIX_CONTENT_SAMPLE.value else ""))
    b_prefix = str(getattr(b, "prefix_signature", "") or (
        b.signature if b_kind == FingerprintKind.PREFIX_CONTENT_SAMPLE.value else ""))
    if a_prefix and a_prefix == b_prefix:
        reason = str(getattr(a, "reason", "") or getattr(b, "reason", "") or "range_ignored")
        return _diagnose(
            left,
            right,
            EquivalenceEvidence(EvidenceKind.PREFIX_CONTENT_SAMPLE, actual_size, reason),
        )
    return _diagnose(left, right, _unavailable("sample_mismatch"))


async def shared_evidence(left, right, registry, context: EvidenceContext | None = None, *,
                          names_bind: bool = True) -> EquivalenceEvidence:
    """Return structured provider-neutral evidence without speculative merging.

    ``context`` only lets one coordination decision reuse a fingerprint it has
    already acquired; it never alters the evidence returned.

    A pair admitted only through ``_name_independent_pair`` (standalone
    objects whose names differ) is decided by individual proof or by
    contradiction alone. Anything weaker -- a prefix match, an unavailable or
    unresolved proof -- is ``NAME_INDEPENDENT_UNPROVEN``: reported as a
    comparison attempted and not decided, and non-pairing, so a differing
    name can never hold a writer barrier or merge on weak evidence. A pair
    never admitted stays ``logical_pairing_mismatch``."""
    evidence = _presampling_evidence(left, right, names_bind)
    if evidence is None:
        try:
            # Sampling executors are selected by the one subject-claim router
            # (``registry.executor_for_subject``) used for dispatch.
            # Transient material is issued in memory for this decision only; what
            # it proves is decided below exactly as for any other sample.
            left_read, right_read = await _material(left, context), await _material(right, context)
            first = _sampler(left_read, registry) if left_read is not None else None
            second = _sampler(right_read, registry) if right_read is not None else None
            if first is None or second is None:
                evidence = _diagnose(left, right, _unavailable("sampler_unsupported"))
            else:
                if _source_key(left) == _source_key(right):
                    # Both sides are reached through ONE source, which may admit only
                    # one connection at a time: a proof must never need it to admit
                    # two at once, or a one-connection source refuses the second read
                    # on every retry and the proof never decides. Independent sources
                    # are still sampled concurrently.
                    a = await _fingerprint(first, left_read, context)
                    b = await _fingerprint(second, right_read, context)
                else:
                    a, b = await asyncio.gather(_fingerprint(first, left_read, context),
                                                _fingerprint(second, right_read, context))
                # A sampler returning None has no proof capability for this candidate.
                # Temporary acquisition failures must cross the contract explicitly as
                # UNAVAILABLE with a retryable reason such as timeout/dns_failure.
                if a is None or b is None:
                    evidence = _diagnose(left, right, _unavailable("sampler_unsupported"))
                elif isinstance(a, InputRequirement) or isinstance(b, InputRequirement):
                    evidence = _diagnose(left, right, _unavailable("input_required"))
                elif _fingerprint_kind(a) == FingerprintKind.UNAVAILABLE.value:
                    evidence = _diagnose(left, right, _unavailable(str(getattr(a, "reason", "") or "sampler_unavailable")))
                elif _fingerprint_kind(b) == FingerprintKind.UNAVAILABLE.value:
                    evidence = _diagnose(left, right, _unavailable(str(getattr(b, "reason", "") or "sampler_unavailable")))
                else:
                    evidence = _compare_samples(left, right, a, b)
        except TimeoutError:
            evidence = _diagnose(left, right, _unavailable("timeout"))
        except socket.gaierror:
            evidence = _diagnose(left, right, _unavailable("dns_failure"))
        except Exception:
            # An exception from a sampling-capable executor may be transient. The
            # bounded cohort policy decides whether another proof opportunity exists.
            evidence = _diagnose(left, right, _unavailable("sampler_unavailable"))
    if (names_bind or _names_agree(left, right) or evidence.proves_individual
            or evidence.failure_class == EvidenceFailureClass.CONTRADICTORY
            or evidence.reason == "logical_pairing_mismatch"):
        return evidence
    return _diagnose(left, right, _unavailable(NAME_INDEPENDENT_UNPROVEN), NAME_INDEPENDENT_UNPROVEN)


async def material_evidence(material, reference, candidate, registry,
                            context: EvidenceContext | None = None) -> EquivalenceEvidence:
    """Compare ``material`` -- the neutral bounded fingerprint of a completed
    artifact's CURRENT local material, taken by the material owner
    (``TransferEngine.material_fingerprint``) -- with ``candidate``'s remote
    object. ``reference`` is that artifact's own authoritative facts
    (``material_reference``): a comparable strong digest it carries that
    differs from ``candidate``'s is an affirmative contradiction which no
    matching sample can override (``_integrity_evidence``), decided before
    any probe. Otherwise the proof is the same sampler, the same
    decision-scoped acquisition (``EvidenceContext``: a route this decision
    already sampled is not asked again) and the same comparison
    (``_compare_samples``) every pairwise proof uses: only a FULL first+last
    sample equal on both sides at one total length proves the object; a
    prefix-only match is reported but proves nothing individually. A matching
    digest does not replace the sample -- the local bytes must still be the
    object now. A provider-issued transient route is never probed for this
    optional proof (``transient_route``): its issuance may be single-use,
    expiring or quota-counted, and ordinary acquisition keeps it."""
    if reference is None:
        return _unavailable("sampler_unsupported")
    integrity = _integrity_evidence(reference, candidate, veto=True)
    if integrity is not None and integrity.failure_class == EvidenceFailureClass.CONTRADICTORY:
        return integrity
    if _transient(candidate):
        return _unavailable("transient_route")
    if material is None or _fingerprint_kind(material) != FingerprintKind.FULL_CONTENT_SAMPLE.value:
        return _unavailable("sampler_unsupported")
    try:
        executor = _sampler(candidate, registry)
        if executor is None:
            return _unavailable("sampler_unsupported")
        sample = await _fingerprint(executor, candidate, context)
        if sample is None:
            return _unavailable("sampler_unsupported")
        if isinstance(sample, InputRequirement):
            return _unavailable("input_required")
        if _fingerprint_kind(sample) == FingerprintKind.UNAVAILABLE.value:
            return _unavailable(str(getattr(sample, "reason", "") or "sampler_unavailable"))
        return _compare_samples(reference, candidate, material, sample)
    except TimeoutError:
        return _unavailable("timeout")
    except socket.gaierror:
        return _unavailable("dns_failure")
    except Exception:
        return _unavailable("sampler_unavailable")


async def self_evidence(candidate, registry, context: EvidenceContext | None = None) -> EquivalenceEvidence:
    """DP 1.0.12 CANON-001 follow-up: sample ONE candidate alone, with no peer
    to pair against yet, through the identical sampler/executor contract
    ``shared_evidence`` uses for every pairwise comparison. This module is the
    sole owner of evidence acquisition/normalization (CandidateSampling
    lookup, FingerprintKind translation, timeout/DNS/exception classification)
    for both the steady-state pairwise path and ``transfers.cohorts``'s
    bootstrap admission barrier -- there is deliberately no second,
    independently-maintained sampler classifier anywhere else.
    """
    try:
        # The one subject-claim router (``registry.executor_for_subject``).
        readable = await _material(candidate, context)
        executor = _sampler(readable, registry) if readable is not None else None
        if executor is None:
            return _unavailable("sampler_unsupported")
        sample = await _fingerprint(executor, readable, context)
        if sample is None:
            return _unavailable("sampler_unsupported")
        if isinstance(sample, InputRequirement):
            return _unavailable("input_required")
        kind = _fingerprint_kind(sample)
        if kind == FingerprintKind.UNAVAILABLE.value:
            return _unavailable(str(getattr(sample, "reason", "") or "sampler_unavailable"))
        evidence_kind = (
            EvidenceKind.FULL_CONTENT_SAMPLE if kind == FingerprintKind.FULL_CONTENT_SAMPLE.value
            else EvidenceKind.PREFIX_CONTENT_SAMPLE
        )
        return EquivalenceEvidence(evidence_kind, int(sample.total_bytes), str(getattr(sample, "reason", "") or ""))
    except TimeoutError:
        return _unavailable("timeout")
    except socket.gaierror:
        return _unavailable("dns_failure")
    except Exception:
        # An exception from a sampling-capable executor may be transient --
        # identical fallback classification to shared_evidence() above.
        return _unavailable("sampler_unavailable")


async def shared_size(left, right, registry, context: EvidenceContext | None = None) -> int | None:
    """Compatibility seam: only strong/full evidence may merge one artifact."""
    evidence = await shared_evidence(left, right, registry, context)
    return evidence.total_bytes if evidence.proves_individual else None
