"""Real-Debrid resolution implementation; no transfer state or policy ownership."""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from functools import wraps
from urllib.parse import urlsplit

from providers.realdebrid.account import refused_family
from providers.realdebrid.client import RealDebridAPIError, RealDebridService
from providers.realdebrid.translation import (
    AMBIGUOUS_MEMBER, AWAITING_SELECTION, CONVERTING, INTEGRATION_ID, MEMBER_ALREADY_PROVEN, NO_MEMBER,
    NativeFileIdsAmbiguous, archive_indicated, creation_error, link_identity_evidence, malformed_links_evidence,
    manifest_evidence, native_file_ids, native_members, native_name, observation_from_native, protocol_error,
    resource_from_native,
    selection_error, selection_evidence, status_label, translate_error, unrestricted_matches,
)
from services.network_safety import validate_provider_download_url
from transfers.applicability import ApplicabilityReadiness, ProviderApplicability
from transfers.errors import (
    Category, Domain, EvidenceBasis, NormalizedError, Origin, Permanence, Retryability, Stage, TransferError,
)
from transfers.file_selection import ManifestInvalid
from transfers.models import (
    BITTORRENT_REQUEST_KINDS, ActiveCapacity, Capability, CleanupAuthority, CleanupDirective, DeliveryKind, Endpoint, HealthObservation,
    FileManifestEntry, IntegrationDescriptor, OutcomeKind, Ownership, ProviderObservation, ProviderResource,
    ResolutionResult, ResourceSnapshot, ResourceState, SourceEntry,
    SourceIdentity, TransferCandidate, TransferOutcome, TransferRequest,
)

logger = logging.getLogger(__name__)

# Real-Debrid's own "this torrent is already on the account" refusal.
_ALREADY_ACTIVE = 33
# Real-Debrid's "File unavailable". From a hoster link it describes the
# hoster's file (the source); from a torrent's own member link, the file is
# Real-Debrid's hosted copy (``manifest``).
_HOSTED_FILE_UNAVAILABLE = 24
# Native parameter refusals of a file selection: Real-Debrid will not select
# those ids on this torrent.
_SELECTION_REFUSED_CODES = frozenset({1, 2})
# Inventory pages a complete scan may take before it is called malformed.
_MAX_INVENTORY_PAGES = 200


def normalized_boundary(stage):
    """Contain malformed native payloads as well as explicit client failures."""
    def decorate(operation):
        @wraps(operation)
        async def invoke(self, *args, **kwargs):
            try:
                return await operation(self, *args, **kwargs)
            except TransferError:
                raise
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                raise TransferError(NormalizedError(
                    Domain.PROVIDER, Category.INVALID_ADAPTER_RESPONSE, stage,
                    origin=Origin.PROVIDER, integration_id=INTEGRATION_ID,
                )) from None
            except Exception as exc:
                raise TransferError(translate_error(exc, stage=stage, secrets=self._secrets())) from None
        return invoke
    return decorate


class RealDebridProvider:
    # HTTP(S) applicability is published by this provider's own host maintenance
    # from Real-Debrid's validated host inventory; until it has a snapshot the
    # provider is an unresolved specialized competitor. Magnet/torrent remain
    # descriptor request types.
    applicability = ProviderApplicability(specialized=True, readiness=ApplicabilityReadiness.UNRESOLVED)

    def __init__(self, client: RealDebridService, *, prepare_backup_torrents: bool = False,
                 max_active_torrents: int | None = None):
        self.client = client
        self._prepare_backup_torrents = bool(prepare_backup_torrents)
        self._max_active_torrents = max_active_torrents
        self.descriptor = IntegrationDescriptor(
            INTEGRATION_ID, "Real-Debrid",
            frozenset({Capability.RESOLVE, Capability.REFRESH, Capability.METADATA,
                       Capability.FILE_MANIFEST, Capability.RESOURCE_CREATION,
                       Capability.RESOURCE_LOOKUP, Capability.INVENTORY,
                       Capability.CLEANUP, Capability.HEALTH}),
            request_types=frozenset({"magnet", "torrent", "http", "https"}),
            enabled=client.configured,
        )

    def applicability_for(self, request: TransferRequest) -> ProviderApplicability:
        # Replaced by host maintenance once it holds a snapshot.
        return self.applicability

    @property
    def entitlements(self):
        """What the connected account may begin now, kept by its account
        owner (``integrations.account_entitlement``) from Real-Debrid's own
        account semantics (``providers.realdebrid.account``); ``None`` -- no
        account dimension -- for an instance built without one."""
        owner = getattr(self, "account", None)
        return owner.entitlements if owner is not None else None

    def _secrets(self) -> tuple[str, ...]:
        return self.client.secrets()

    def speculative_preparation_allowed(self, request: TransferRequest) -> bool:
        """Only a magnet or torrent, and only while the operator allows
        "Prepare Backup Torrents": a backup torrent occupies an active slot."""
        return (self._prepare_backup_torrents and request.kind in BITTORRENT_REQUEST_KINDS
                and request.kind in self.descriptor.request_types)

    async def active_capacity(self, request: TransferRequest) -> ActiveCapacity | None:
        """Active torrents as Real-Debrid states them (``/torrents/activeCount``):
        the account's current limit, lowered by the operator's "Maximum Active
        Torrents" when set, and the account's active count. A value that is
        not a sane count is unknown, never guessed. Not a torrent: ``None``."""
        if request.kind not in BITTORRENT_REQUEST_KINDS or request.kind not in self.descriptor.request_types:
            return None
        native = await self._call(self.client.active_count, stage=Stage.RECONCILIATION)

        def count(value, *, positive):
            if isinstance(value, bool) or not isinstance(value, int) or value < (1 if positive else 0):
                return None
            return value

        maximum, occupancy = count(native.get("limit"), positive=True), count(native.get("nb"), positive=False)
        if self._max_active_torrents is not None:
            maximum = self._max_active_torrents if maximum is None else min(maximum, self._max_active_torrents)
        return ActiveCapacity(maximum, occupancy)

    async def _call(self, operation, *args, stage=Stage.RESOLUTION, **kwargs):
        try:
            return await operation(*args, **kwargs)
        except Exception as exc:
            raise TransferError(translate_error(exc, stage=stage, secrets=self._secrets())) from None

    # -- direct hoster links -----------------------------------------------------

    async def _unrestricted(self, link: str, *, stage: Stage) -> dict:
        native = await self._call(self.client.unrestrict_link, link, stage=stage)
        alternatives = native.get("alternative")
        if isinstance(alternatives, list) and alternatives:
            # Several generated outputs (for example the qualities of a video
            # page) are different content, never mirrors of one artifact.
            raise TransferError(NormalizedError(
                Domain.RESOLUTION, Category.RESOLUTION_FAILED, stage, Retryability.NEVER,
                origin=Origin.PROVIDER, permanence=Permanence.PERMANENT,
                integration_id=INTEGRATION_ID, native_code="multiple_outputs"))
        return native

    def _candidate(self, request: TransferRequest, native: dict) -> TransferCandidate:
        try:
            endpoint = validate_provider_download_url(native.get("download"), context="unrestricted download link")
        except Exception as exc:
            raise TransferError(translate_error(exc, secrets=self._secrets())) from None
        raw_size = native.get("filesize")
        size = raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size > 0 else 0
        native_name_value = native.get("filename") if isinstance(native.get("filename"), str) else ""
        # ``filesize`` is a reported size, never resolver-attested identity:
        # Real-Debrid documents its unit ("in bytes, 0 if unknown") but not that
        # it is the exact byte count of the delivered object for every hoster.
        # It stays the candidate's plausibility size; identity across sources
        # needs content evidence (``transfers.mirrors``).
        return TransferCandidate(
            native_name_value or request.name, (Endpoint(urlsplit(endpoint).scheme, endpoint),), size,
            provider_id=INTEGRATION_ID, refresh_request=request,
            source_identity=SourceIdentity("host", str(urlsplit(str(request.payload)).hostname or "")
                                           .casefold().removeprefix("www.").rstrip(".")),
            # The unrestricted endpoint is Real-Debrid's own delivery capability;
            # the requested hoster is identified by ``source_identity``.
            delivery=DeliveryKind.PROVIDER_ISSUED,
        )

    # -- resolution ---------------------------------------------------------------

    @normalized_boundary(Stage.RESOLUTION)
    async def resolve(self, request: TransferRequest) -> ResolutionResult:
        if request.kind in {"http", "https"}:
            native = await self._unrestricted(str(request.payload), stage=Stage.RESOLUTION)
            return ResolutionResult(ResourceState.AVAILABLE, (self._candidate(request, native),))
        if request.kind == "magnet":
            create = (self.client.add_magnet, str(request.payload))
        elif request.kind == "torrent" and isinstance(request.payload, bytes):
            create = (self.client.add_torrent, request.payload)
        else:
            raise TransferError(NormalizedError(Domain.REQUEST, Category.UNSUPPORTED_REQUEST,
                                                Stage.SUBMISSION, Retryability.NEVER,
                                                origin=Origin.USER, integration_id=INTEGRATION_ID))
        try:
            created = await create[0](create[1])
            resource = resource_from_native(created, ownership=Ownership.CREATED)
        except RealDebridAPIError as exc:
            if exc.error_code != _ALREADY_ACTIVE:
                # A refusal of the torrent feature itself still fails this
                # route the ordinary way; it only also tells the account owner.
                # A speculative backup's refusal never contracts anything.
                family, owner = refused_family(exc, request.kind), getattr(self, "account", None)
                if family and owner is not None and not request.speculative:
                    await owner.contract(family)
                raise TransferError(creation_error(exc, secrets=self._secrets())) from None
            resource = await self._already_active(request, exc)
        except Exception as exc:
            # Real-Debrid was asked to create the torrent and gave no usable
            # answer: whether it created it anyway is the creation's own
            # truth (``creation_error``), never decided by the exception alone.
            raise TransferError(creation_error(exc, secrets=self._secrets())) from None
        try:
            # Nothing is selected here: which files Real-Debrid fetches is
            # DownloadPulse's decision, synchronized once it is made
            # (``synchronize_selection``). The torrent waits for it as
            # ``waiting_files_selection``, its file list already selectable.
            observation = replace(await self.observe(resource), request=request)
        except TransferError as exc:
            # The torrent exists and its id is known: it reaches DownloadPulse's
            # durable provider-resource boundary unready rather than vanish
            # with this exception -- a failed first observation is no proof it
            # is gone, and only a bound resource is observed again and cleaned
            # up.
            unknown = ProviderObservation(resource, ResourceState.UNKNOWN, error=exc.error, request=request)
            return ResolutionResult(ResourceState.UNKNOWN, observation=unknown)
        return ResolutionResult(observation.state, observation=observation, error=observation.error)

    async def _already_active(self, request: TransferRequest, exc: RealDebridAPIError) -> ProviderResource:
        """Adopt the account's existing torrent when Real-Debrid refuses a
        duplicate -- only when the authoritative info-hash names exactly one.
        Anything less certain is the refusal itself, unchanged."""
        fingerprint = str(request.fingerprint or "").casefold()
        if not fingerprint:
            raise exc
        matches = [observation for observation in (await self.inventory()).observations
                   if observation.fingerprint == fingerprint]
        if len(matches) != 1:
            raise exc
        return replace(matches[0].resource, ownership=Ownership.ADOPTED)

    def _native_id(self, resource: ProviderResource) -> str:
        if resource.provider_id != INTEGRATION_ID or not resource.context.get("id"):
            raise TransferError(NormalizedError(Domain.PROVIDER, Category.INVALID_ADAPTER_RESPONSE,
                                                Stage.RECONCILIATION, integration_id=INTEGRATION_ID))
        return str(resource.context["id"])

    @normalized_boundary(Stage.RECONCILIATION)
    async def observe(self, resource: ProviderResource) -> ProviderObservation:
        native_id = self._native_id(resource)
        try:
            native = await self._call(self.client.torrent_info, native_id, stage=Stage.RECONCILIATION)
        except TransferError as exc:
            if exc.error.category == Category.RESOURCE_NOT_FOUND:
                return ProviderObservation(resource, ResourceState.ABSENT, error=exc.error)
            raise
        if str(native.get("id") or "") != native_id:
            raise TransferError(protocol_error(Stage.RECONCILIATION, "torrent identity mismatch"))
        return observation_from_native(native, resource=resource)

    # -- upstream file selection ------------------------------------------------

    @normalized_boundary(Stage.RECONCILIATION)
    async def synchronize_selection(self, resource: ProviderResource,
                                    members: tuple[FileManifestEntry, ...], *, submit: bool = True) -> bool:
        """Make this torrent's selected files exactly DownloadPulse's
        authorized ``members`` (``contracts.UpstreamSelection``), or say why
        it cannot.

        Always read first: the torrent as Real-Debrid states it now decides,
        never what an earlier request is believed to have done. Each member
        is Real-Debrid's own file of exactly that path and size
        (``native_file_ids``); its ids -- every authorized one, ALL included,
        never the literal ``all`` -- are sent only while Real-Debrid still
        waits for a selection, so a request whose answer was lost is re-sent
        only when the torrent shows it took no effect, and sending the same
        set again selects nothing new. Once Real-Debrid has a selection, it
        is compared: the same files are this selection, verified; any other
        set is a selection this torrent cannot change, refused -- never
        reselected, never reused for another subset. An acknowledgement is
        no verification: the next observation is. ``True`` only when a
        selection was sent -- or, reading back (``submit=False``, which never
        sends), when the torrent still waits for one."""
        stage = Stage.RECONCILIATION
        native_id = self._native_id(resource)
        native = await self._call(self.client.torrent_info, native_id, stage=stage)
        if str(native.get("id") or "") != native_id:
            raise TransferError(protocol_error(stage, "torrent identity mismatch"))
        status = native.get("status")
        if status == CONVERTING:
            return not submit                                          # no file list to select from yet
        try:
            listed = native_members(native.get("files"), root_name=native_name(native))
        except ManifestInvalid:
            raise TransferError(NormalizedError(Domain.SECURITY, Category.PATH_POLICY_VIOLATION, stage,
                                                integration_id=INTEGRATION_ID)) from None
        wanted = [(member.relative_path, int(member.expected_bytes)) for member in members]
        try:
            requested = native_file_ids(native, listed, wanted)
        except NativeFileIdsAmbiguous:
            raise TransferError(selection_error(
                stage, "Real-Debrid's file ids do not name each file once",
                selection_evidence(native, native_id, listed, wanted=len(wanted),
                                   outcome="ambiguous_native_ids"))) from None
        except ValueError:
            raise TransferError(selection_error(
                stage, "the selected files are not this torrent's files",
                selection_evidence(native, native_id, listed, wanted=len(wanted), outcome="unmapped"),
                category=Category.PROVIDER_PROTOCOL_VIOLATION)) from None
        if status == AWAITING_SELECTION:
            if not submit:
                return True
            started = time.monotonic()
            try:
                await self.client.select_files(native_id, ",".join(requested))
            except RealDebridAPIError as exc:
                error = translate_error(exc, stage=stage, secrets=self._secrets())
                if exc.error_code in _SELECTION_REFUSED_CODES:
                    error = replace(selection_error(
                        stage, "Real-Debrid refused the file selection",
                        selection_evidence(native, native_id, listed, wanted=len(wanted), requested=requested,
                                           outcome="refused"), category=Category.CANDIDATE_REJECTED),
                        native_code=error.native_code, evidence_basis=error.evidence_basis)
                raise TransferError(error) from None
            except Exception as exc:
                # No usable answer: whether it took effect is the mutation's
                # own truth (``creation_error``: only a request never sent or
                # never connected proves it did not). The next observation
                # reads the torrent before anything is sent again.
                raise TransferError(replace(creation_error(exc, secrets=self._secrets()), stage=stage)) from None
            logger.info("Real-Debrid selection sent: status=%s files=%d elapsed_ms=%d", status_label(status),
                        len(requested), round((time.monotonic() - started) * 1000))
            return True
        if {index for index, member in enumerate(listed) if member.selected} != {
                index for index, record in enumerate(native["files"]) if str(record.get("id")) in requested}:
            raise TransferError(selection_error(
                stage, "the torrent's selected files are not this selection",
                selection_evidence(native, native_id, listed, wanted=len(wanted), requested=requested,
                                   outcome="mismatch")))
        logger.debug("Real-Debrid selection verified: status=%s files=%d", status_label(status), len(requested))
        return False

    # -- executable members -------------------------------------------------------

    # The diagnostic each way a link's identity can fail to prove one member.
    _IDENTITY_FAILURES = {
        NO_MEMBER: "a torrent link matches no file",
        AMBIGUOUS_MEMBER: "a torrent link matches more than one file",
        MEMBER_ALREADY_PROVEN: "two torrent links match the same file",
    }

    @normalized_boundary(Stage.CANDIDATE_PREPARATION)
    async def manifest(self, resource: ProviderResource) -> tuple[SourceEntry, ...]:
        """Executable members, in the SAME collection-root-relative coordinate
        system the early ``FileManifest`` published.

        ``files[]`` describes the torrent; ``links[]`` is what Real-Debrid can
        execute now, and may hold fewer entries than its files -- even than
        the files it reports selected. Real-Debrid does not state which file
        a link is, so each link is identified by its own unrestricted answer:
        that identity must match exactly one native file, and no file twice.
        A link that matches none or several, or a file two links match, fails
        the whole manifest -- a link is never assigned by count, ordinal or
        neighbour; one that names itself an archive no file is
        (``archive_indicated``) is Real-Debrid delivering the selection as an
        archive, which is never a selected file and is never unpacked. Every
        file Real-Debrid reports selected must be proven by its own link, or
        the manifest fails: a partial delivery never passes for the selection
        DownloadPulse synchronized. The proven members are emitted in native
        ``files[]`` order; which of them the transfer materializes is core's
        selection, not this adapter's. The unrestricted answer is proof only:
        each member keeps its restricted link, which resolution unrestricts
        again."""
        stage = Stage.CANDIDATE_PREPARATION
        native_id = self._native_id(resource)
        native = await self._call(self.client.torrent_info, native_id, stage=stage)
        if str(native.get("id") or "") != native_id:
            raise TransferError(protocol_error(stage, "torrent identity mismatch"))
        links = native.get("links")
        if not isinstance(links, list) or any(not isinstance(link, str) for link in links):
            raise TransferError(protocol_error(stage, "torrent links are malformed",
                                               diagnostic_evidence=malformed_links_evidence(native, native_id)))
        try:
            members = native_members(native.get("files"), root_name=native_name(native))
        except ManifestInvalid:
            raise TransferError(NormalizedError(Domain.SECURITY, Category.PATH_POLICY_VIOLATION, stage,
                                                integration_id=INTEGRATION_ID)) from None
        if not links:
            raise TransferError(protocol_error(
                stage, "torrent has no executable links",
                diagnostic_evidence=manifest_evidence(native, native_id, members, links)))
        try:
            restricted = [validate_provider_download_url(link, context="torrent member link") for link in links]
        except Exception as exc:
            raise TransferError(translate_error(exc, stage=stage, secrets=self._secrets())) from None
        proven: dict[int, int] = {}
        for ordinal, link in enumerate(restricted):
            try:
                unrestricted = await self._unrestricted(link, stage=stage)
            except TransferError as exc:
                if (exc.error.native_code != str(_HOSTED_FILE_UNAVAILABLE)
                        or exc.error.evidence_basis != EvidenceBasis.NATIVE_CODE):
                    raise
                # "File unavailable" for a torrent's own link is about
                # Real-Debrid's hosted copy, not the torrent: a fact about this
                # torrent on this provider -- another provider may still
                # deliver the files -- never the request's source failure.
                raise TransferError(replace(selection_error(
                    stage, "Real-Debrid's copy of a torrent file is unavailable",
                    {**manifest_evidence(native, native_id, members, links), "unavailable_link_ordinal": ordinal},
                    category=Category.CANDIDATE_REJECTED),
                    native_code=exc.error.native_code, evidence_basis=exc.error.evidence_basis)) from None
            matches = [index for index, member in enumerate(members) if unrestricted_matches(member, unrestricted)]
            if len(matches) == 1 and matches[0] not in proven:
                proven[matches[0]] = ordinal
                continue
            reason = (NO_MEMBER if not matches else AMBIGUOUS_MEMBER if len(matches) > 1
                      else MEMBER_ALREADY_PROVEN)
            identity = link_identity_evidence(ordinal, link, unrestricted, native, members, matches, reason,
                                              proven_by=proven.get(matches[0]) if len(matches) == 1 else None)
            evidence = manifest_evidence(native, native_id, members, links, link_identity=identity)
            if reason == NO_MEMBER and archive_indicated(unrestricted, members):
                # Real-Debrid's answer for this torrent's selection on this
                # account, not a protocol fault: another provider may still
                # deliver the files themselves.
                raise TransferError(selection_error(
                    stage, "a torrent link is an archive, not a selected file",
                    {**evidence, "archive_indicated": True}, category=Category.CANDIDATE_REJECTED))
            raise TransferError(protocol_error(stage, self._IDENTITY_FAILURES[reason], diagnostic_evidence=evidence))
        uncovered = [index for index, member in enumerate(members) if member.selected and index not in proven]
        if uncovered:
            # Inferred from the torrent's own file and link lists alone: the
            # observation is the evidence, never a native code.
            raise TransferError(replace(protocol_error(
                stage, "torrent links do not cover its selected files",
                diagnostic_evidence={**manifest_evidence(native, native_id, members, links),
                                     "proven_member_count": len(proven), "uncovered_selected_count": len(uncovered)}),
                evidence_basis=EvidenceBasis.STRUCTURED))
        entries = []
        for index in sorted(proven):
            member, link = members[index], restricted[proven[index]]
            request = TransferRequest(urlsplit(link).scheme, link, member.name, preferred_provider=INTEGRATION_ID)
            entries.append(SourceEntry(member.name, member.expected_bytes, member.relative_path, request))
        return tuple(entries)

    @normalized_boundary(Stage.CANDIDATE_PREPARATION)
    async def refresh(self, candidate: TransferCandidate) -> ResolutionResult:
        if candidate.provider_id != INTEGRATION_ID or candidate.refresh_request is None:
            raise TransferError(NormalizedError(Domain.RESOLUTION, Category.UNSUPPORTED_CAPABILITY,
                                                Stage.CANDIDATE_PREPARATION, Retryability.NEVER,
                                                integration_id=INTEGRATION_ID))
        result = await self.resolve(candidate.refresh_request)
        return replace(result, candidates=tuple(
            replace(item, relative_path=candidate.relative_path, resource=candidate.resource,
                    id=candidate.id if index == 0 else item.id)
            for index, item in enumerate(result.candidates)))

    # -- account inventory, cleanup and health ------------------------------------

    @normalized_boundary(Stage.RECONCILIATION)
    async def inventory(self) -> ResourceSnapshot:
        """Every torrent on the account, paged locally until complete. A page
        that is not the documented shape fails the scan; it is never read as
        an empty inventory."""
        records: list[dict] = []
        page = 1
        while True:
            if page > _MAX_INVENTORY_PAGES:
                raise TransferError(protocol_error(Stage.RECONCILIATION, "torrent inventory does not end"))
            batch, total = await self._call(self.client.torrents_page, page, stage=Stage.RECONCILIATION)
            if any(not isinstance(record, dict) or not str(record.get("id") or "").strip() for record in batch):
                raise TransferError(protocol_error(Stage.RECONCILIATION, "torrent page is malformed"))
            records.extend(batch)
            if not batch or (total is not None and len(records) >= total):
                break
            page += 1
        if total is not None and len(records) != total:
            raise TransferError(protocol_error(Stage.RECONCILIATION, "torrent inventory is incomplete"))
        records.sort(key=lambda record: str(record["id"]))
        return ResourceSnapshot(tuple(observation_from_native(record) for record in records), complete=True)

    @normalized_boundary(Stage.CLEANUP)
    async def cleanup(self, directive: CleanupDirective) -> TransferOutcome:
        resource = directive.resource
        if (directive.authority == CleanupAuthority.OWNED
                and resource.ownership not in {Ownership.CREATED, Ownership.ADOPTED}):
            return TransferOutcome(OutcomeKind.SKIPPED, detail="Observed provider resource retained")
        native_id = self._native_id(resource)
        try:
            await self._call(self.client.delete_torrent, native_id, stage=Stage.CLEANUP)
        except TransferError as exc:
            if exc.error.category != Category.RESOURCE_NOT_FOUND:
                return TransferOutcome(OutcomeKind.FAILURE, exc.error)
        return TransferOutcome(OutcomeKind.SUCCESS)

    @normalized_boundary(Stage.RESOLUTION)
    async def health(self) -> HealthObservation:
        try:
            await self._call(self.client.user)
        except TransferError as exc:
            return HealthObservation(False, exc.error)
        return HealthObservation(True)
