from dataclasses import replace

from transfers.models import ExecutorCapabilities

import pytest

from transfers.mirrors import (
    EvidenceKind,
    pairing_failure,
    shared_evidence,
)
from transfers.models import (
    ArtifactFingerprint,
    Endpoint,
    FingerprintKind,
    IntegrityMetadata,
    SourceIdentity,
    TransferCandidate,
)
from transfers.size_evidence import reported_sizes_compatible


GIB = 1024 ** 3
MIB = 1024 ** 2
TIB = 1024 ** 4


def candidate(
    identity,
    size,
    *,
    source=None,
    integrity=(),
    name="GF200826-TMNTSFS-RN.rar",
):
    return TransferCandidate(
        id=identity,
        name=name,
        relative_path=name,
        expected_bytes=size,
        endpoints=(Endpoint("https", "https://example.invalid/" + identity),),
        provider_id="fake",
        source_identity=SourceIdentity("mirror", source or identity),
        integrity=integrity,
    )


class SamplingExecutor:
    capabilities = ExecutorCapabilities(candidate_sampling=True)

    def __init__(self, fingerprints):
        self.fingerprints = fingerprints

    async def fingerprint(self, subject):
        return self.fingerprints[subject.candidate.id]


class Registry:
    def __init__(self, executor):
        self.executor = executor

    def executor_for_subject(self, _subject):
        return self.executor


@pytest.mark.parametrize(
    ("left", "right", "compatible"),
    [
        (100 * GIB, 100 * GIB, True),
        (100 * GIB, 100 * GIB - 80 * MIB, True),
        (100 * GIB, 100 * GIB - 200 * MIB, False),
        (TIB, TIB - 512 * MIB, True),
        (TIB, TIB - 600 * MIB, False),
        (1_000_000_000, 999_000_000, True),
        (1_000_000_000, 998_999_999, False),
        (512_000 * GIB, 512_000 * GIB - 512 * MIB, True),
        (512_000 * GIB, 512_000 * GIB - 512 * MIB - 1, False),
        # Transfer 291: the provider's report vs the size aria2 actually
        # completed with (~0.0256 % apart) is compatible; the delta that is
        # exactly 0.1 % of the larger report is the last compatible size, and
        # one byte further is incompatible.
        (11_038_065_950, 11_035_235_262, True),
        (11_038_065_950, 11_027_027_885, True),
        (11_038_065_950, 11_027_027_884, False),
        (0, 100, False),
        (100, 0, False),
    ],
)
def test_reported_size_compatibility_boundaries(left, right, compatible):
    assert reported_sizes_compatible(left, right) is compatible


def test_historical_megaup_variance_reaches_identity_evidence():
    left = candidate("left", 3_597_035_110, source="rapidgator")
    right = candidate("right", 3_595_501_360, source="megaup")
    assert reported_sizes_compatible(left.expected_bytes, right.expected_bytes)
    assert pairing_failure(left, right) == ""


@pytest.mark.asyncio
async def test_compatible_reported_sizes_require_matching_content_evidence():
    reported_a = 3_597_035_110
    reported_b = 3_595_501_360
    actual = 3_595_501_360
    left = candidate("left", reported_a, source="one")
    right = candidate("right", reported_b, source="two")
    executor = SamplingExecutor({
        "left": ArtifactFingerprint(actual, "same-content"),
        "right": ArtifactFingerprint(actual, "same-content"),
    })

    evidence = await shared_evidence(left, right, Registry(executor))

    assert evidence.kind == EvidenceKind.FULL_CONTENT_SAMPLE
    assert evidence.total_bytes == actual


@pytest.mark.asyncio
async def test_compatible_reported_sizes_with_mismatching_fingerprint_stay_separate():
    left = candidate("left", 3_597_035_110, source="one")
    right = candidate("right", 3_595_501_360, source="two")
    actual = 3_595_501_360
    executor = SamplingExecutor({
        "left": ArtifactFingerprint(actual, "left-content"),
        "right": ArtifactFingerprint(actual, "right-content"),
    })

    evidence = await shared_evidence(left, right, Registry(executor))

    assert evidence.kind == EvidenceKind.UNAVAILABLE
    assert evidence.reason == "sample_mismatch"


@pytest.mark.asyncio
async def test_sampled_actual_size_must_be_compatible_with_both_reports():
    left = candidate("left", 3_597_035_110, source="one")
    right = candidate("right", 3_595_501_360, source="two")
    incompatible_actual = 3_500_000_000
    executor = SamplingExecutor({
        "left": ArtifactFingerprint(incompatible_actual, "same"),
        "right": ArtifactFingerprint(incompatible_actual, "same"),
    })

    evidence = await shared_evidence(left, right, Registry(executor))

    assert evidence.kind == EvidenceKind.UNAVAILABLE
    assert evidence.reason == "size_disagreement"


@pytest.mark.asyncio
async def test_strong_digest_match_proves_identity_but_mismatch_is_contradiction():
    digest_a = (IntegrityMetadata("sha256", "a" * 64),)
    left = candidate("left", 3_597_035_110, source="one", integrity=digest_a)
    matching = candidate("matching", 3_595_501_360, source="two", integrity=digest_a)
    mismatch = candidate(
        "mismatch",
        3_595_501_360,
        source="three",
        integrity=(IntegrityMetadata("sha256", "b" * 64),),
    )
    registry = Registry(SamplingExecutor({}))

    matched = await shared_evidence(left, matching, registry)
    contradicted = await shared_evidence(left, mismatch, registry)

    assert matched.kind == EvidenceKind.STRONG_INTEGRITY
    assert contradicted.kind == EvidenceKind.UNAVAILABLE
    assert contradicted.reason == "integrity_mismatch"


def test_candidate_cannot_pair_with_itself_or_same_source():
    left = candidate("left", 100 * GIB, source="same")
    assert pairing_failure(left, left) == "same_candidate"

    other = replace(left, id="other")
    assert pairing_failure(left, other) == "non_independent_source"


class RealDebridUnrestrict:
    """In-memory Real-Debrid client: each hoster link's documented
    ``/unrestrict/link`` answer. No network, no credential."""
    configured = True

    def __init__(self, answers):
        self.answers = answers

    def secrets(self):
        return ()

    async def unrestrict_link(self, link):
        return self.answers[link]


async def realdebrid_mirrors():
    from providers.realdebrid.provider import RealDebridProvider
    from transfers.models import TransferRequest

    size = 3_595_501_360
    links = {"left": "https://1fichier.com/?abc", "right": "https://rapidgator.net/file/abc"}
    provider = RealDebridProvider(RealDebridUnrestrict({
        link: {"id": key, "filename": "GF200826-TMNTSFS-RN.rar", "filesize": size,
               "download": f"https://cdn.real-debrid.example/d/{key}/GF200826-TMNTSFS-RN.rar"}
        for key, link in links.items()}))
    resolved = []
    for key, link in links.items():
        (item,) = (await provider.resolve(TransferRequest("https", link, name="guess.bin"))).candidates
        resolved.append(replace(item, id=key))
    return size, resolved


@pytest.mark.asyncio
async def test_realdebrid_same_name_and_reported_size_is_not_identity_without_content_evidence():
    """C3 (b): two hoster links Real-Debrid unrestricts to the same filename
    and ``filesize`` are reported-size compatible only. The pair is decided
    by content evidence -- different content stays separate -- never proven
    one artifact from the reported size alone."""
    size, (left, right) = await realdebrid_mirrors()
    assert pairing_failure(left, right) == ""
    executor = SamplingExecutor({
        "left": ArtifactFingerprint(size, "left-content"),
        "right": ArtifactFingerprint(size, "right-content"),
    })

    evidence = await shared_evidence(left, right, Registry(executor))

    assert evidence.kind == EvidenceKind.UNAVAILABLE
    assert evidence.reason == "sample_mismatch"


@pytest.mark.asyncio
async def test_realdebrid_same_name_and_reported_size_with_matching_content_is_proven_by_sampling():
    """Positive control for C3 (b): the same pair with the same content is
    proven -- by sampling, not by resolver attestation."""
    size, (left, right) = await realdebrid_mirrors()
    executor = SamplingExecutor({
        "left": ArtifactFingerprint(size, "same-content"),
        "right": ArtifactFingerprint(size, "same-content"),
    })

    evidence = await shared_evidence(left, right, Registry(executor))

    assert evidence.kind == EvidenceKind.FULL_CONTENT_SAMPLE
    assert evidence.total_bytes == size
