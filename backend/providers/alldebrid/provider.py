"""AllDebrid resolution implementation; no transfer state or policy ownership."""
from __future__ import annotations

import time
from dataclasses import replace
from functools import wraps
from urllib.parse import urlsplit

from providers.alldebrid.account import (
    ACTIVE_MAGNET_MAXIMUM, ACTIVE_MAGNET_STATUS_CODES, FREE_HOST, HOSTERS, refused_family,
)
from providers.alldebrid.client import AllDebridService, API_V4, delayed_address, parse_delayed_address
from services.network_safety import validate_provider_download_url
from providers.alldebrid.translation import (
    DELAYED_GENERATION_SECONDS, cache_presence_from_upload, collection_root_name, delayed_generation,
    delayed_generation_error, delayed_manifest, delayed_observation, delayed_resource, delayed_status,
    file_manifest_from_files_response, native_members, observation_from_native, resource_from_native,
    translate_error,
)
from transfers.applicability import ProviderApplicability
from transfers.entitlement import AccountServiceClass, ProviderEntitlements
from transfers.errors import Category, Domain, NormalizedError, Origin, Retryability, Stage, TransferError
from transfers.models import (
    BITTORRENT_REQUEST_KINDS, ActiveCapacity, Capability, CleanupAuthority, CleanupDirective, DeliveryKind, Endpoint, HealthObservation,
    IntegrationDescriptor, OutcomeKind, Ownership, ProviderObservation,
    ProviderResource, ResolutionResult, ResourceSnapshot, ResourceState,
    SourceEntry, SourceIdentity, TransferCandidate, TransferOutcome, TransferRequest,
)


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
                    origin=Origin.PROVIDER, integration_id=self.descriptor.id,
                )) from None
            except Exception as exc:
                raise TransferError(translate_error(exc, stage=stage, secrets=self._secrets)) from None
        return invoke
    return decorate


class AllDebridProvider:
    # HTTP(S) applicability is runtime-derived from AllDebrid's own validated
    # supported-host snapshot. Magnet/torrent remain descriptor request types.
    applicability = ProviderApplicability()

    def __init__(self, api_key: str = "", agent: str = "DownloadPulse", *, client=None,
                 rate_limit_per_minute: int = 60, prepare_backup_torrents: bool = False,
                 max_active_torrents: int | None = None, clock=time.time):
        self.client = client if client is not None else AllDebridService(
            api_key, agent, rate_limit_per_minute=rate_limit_per_minute,
        )
        self._secrets = (api_key,)
        # Every delayed generation is durable core state, never kept here: a
        # resolution's is its PREPARING resource, a refresh's is core's refresh
        # preparation (``refresh`` / ``refresh_prepared``). This provider holds
        # no generation of its own between calls.
        self._clock = clock
        self._prepare_backup_torrents = bool(prepare_backup_torrents)
        self._max_active_torrents = max_active_torrents
        self.descriptor = IntegrationDescriptor(
            "alldebrid", "AllDebrid",
            frozenset({Capability.RESOLVE, Capability.REFRESH, Capability.METADATA,
                       Capability.FILE_MANIFEST, Capability.RESOURCE_CREATION,
                       Capability.RESOURCE_LOOKUP, Capability.INVENTORY,
                       Capability.CLEANUP, Capability.HEALTH}),
            request_types=frozenset({"magnet", "torrent", "http", "https"}),
            enabled=bool(api_key) or client is not None,
        )

    def speculative_preparation_allowed(self, request: TransferRequest) -> bool:
        """Only a magnet or torrent, and only while the operator allows
        "Prepare Backup Torrents": a backup magnet occupies an active slot."""
        return (self._prepare_backup_torrents and request.kind in BITTORRENT_REQUEST_KINDS
                and request.kind in self.descriptor.request_types)

    async def active_capacity(self, request: TransferRequest) -> ActiveCapacity | None:
        """Active magnets: AllDebrid's documented maximum, lowered by the
        operator's "Maximum Active Torrents" when set; occupancy is every
        magnet on the account still processing (statusCode 0-3), including
        ones DownloadPulse did not add. Unknown -- never zero -- when the
        account's magnet list cannot be read or is not a well-formed list.
        Not a torrent: ``None``."""
        if request.kind not in BITTORRENT_REQUEST_KINDS or request.kind not in self.descriptor.request_types:
            return None
        maximum = ACTIVE_MAGNET_MAXIMUM
        if self._max_active_torrents is not None:
            maximum = min(maximum, self._max_active_torrents)
        try:
            codes = await self._call(self.client.account_magnet_status_codes, stage=Stage.RECONCILIATION)
        except TransferError:
            return ActiveCapacity(maximum, None)
        occupancy = sum(1 for code in codes if code in ACTIVE_MAGNET_STATUS_CODES)
        return ActiveCapacity(maximum, occupancy)

    async def _call(self, operation, *args, stage=Stage.RESOLUTION, **kwargs):
        try:
            return await operation(*args, **kwargs)
        except Exception as exc:
            raise TransferError(translate_error(exc, stage=stage, secrets=self._secrets)) from None

    @property
    def entitlements(self):
        """What the connected account may begin now, kept by its account
        owner (``integrations.account_entitlement``) from AllDebrid's own
        account semantics (``providers.alldebrid.account``); ``None`` -- no
        account dimension -- for an instance built without one."""
        owner = getattr(self, "account", None)
        current = owner.entitlements if owner is not None else None
        if isinstance(current, ProviderEntitlements) and current.service_class == AccountServiceClass.STANDARD:
            # The same per-host narrowing ``entitlement_for`` applies, stated
            # for the account as a whole: what a non-premium account can still use.
            surface = getattr(getattr(self, "applicability_for", None), "free_surface", None)
            if callable(surface):
                current = current.with_surface(HOSTERS, surface())
        return current

    def entitlement_for(self, request: TransferRequest) -> bool | None:
        """The account's entitlement, narrowed per host: a non-premium
        account may unlock only links of hosts AllDebrid types ``free``.
        Which host a link belongs to is the host inventory's structural
        answer; it never widens what the account is entitled to."""
        current = self.entitlements
        if not isinstance(current, ProviderEntitlements):
            return True
        admitted = current.admits(request.kind)
        if admitted and request.kind in HOSTERS and current.service_class == AccountServiceClass.STANDARD:
            host_type = getattr(getattr(self, "applicability_for", None), "host_type", None)
            matched = host_type(request) if callable(host_type) else None
            if matched is not None:
                return matched == FREE_HOST
        return admitted

    # No early identification (``Capability.IDENTIFICATION``; AUDIT-1.0.18
    # R1-2, as C1/C3 decided for Debrid-Link and Real-Debrid): what
    # ``link/infos`` states -- a file name and a size -- is metadata, not proof
    # that two links are one file, and an identity-only answer could only ever
    # join an owner on exactly that. A hoster link is resolved, and proven
    # equal to another source only by core's content, fingerprint or integrity
    # evidence (``transfers.mirrors``).

    @normalized_boundary(Stage.RESOLUTION)
    async def resolve(self, request: TransferRequest) -> ResolutionResult:
        if request.kind in {"http", "https"}:
            member = parse_delayed_address(request.payload) if request.kind == "https" else None
            if member is not None:
                return await self._delayed_member(request, *self._bound_member(request, *member))
            link = str(request.payload)
            native = await self._call(self.client.unlock_link, link)
            if native.get("delayed"):
                return self._preparing(
                    request, link, native["delayed"], deadline=self._clock() + DELAYED_GENERATION_SECONDS,
                    name=native.get("filename") or native.get("name"),
                    size=native.get("filesize") or native.get("size"))
            return ResolutionResult(ResourceState.AVAILABLE, (self._unlocked(request, link, native),))
        try:
            if request.kind == "magnet":
                native = await self._call(self.client.upload_magnet, str(request.payload))
            elif request.kind == "torrent" and isinstance(request.payload, bytes):
                native = await self._call(self.client.upload_torrent_file, request.payload, request.name)
            else:
                native = None
        except TransferError as exc:
            # A refusal of the torrent feature itself still fails this route
            # the ordinary way; it only also tells the account owner.
            # A speculative backup's refusal never contracts anything: it
            # says only that the backup could not be made now.
            family, owner = refused_family(exc.error.native_code, request.kind), getattr(self, "account", None)
            if family and owner is not None and not request.speculative:
                await owner.contract(family)
            raise
        if native is None:
            raise TransferError(NormalizedError(Domain.REQUEST, Category.UNSUPPORTED_REQUEST,
                                                Stage.SUBMISSION, Retryability.NEVER,
                                                origin=Origin.USER, integration_id=self.descriptor.id))
        resource = resource_from_native(native, ownership=Ownership.CREATED)
        observation = replace(observation_from_native(native, resource=resource, request=request),
                              cache_presence=cache_presence_from_upload(native))
        return ResolutionResult(observation.state, observation=observation, error=observation.error)

    def _unlocked(self, request: TransferRequest, link: str, native: dict) -> TransferCandidate:
        """The candidate of a link AllDebrid generated for hoster ``link``:
        at once (``link/unlock``) or by a delayed generation (``link/delayed``)."""
        try:
            endpoint = validate_provider_download_url(native.get("link"))
            size = max(0, int(native.get("filesize") or native.get("size") or 0))
        except Exception as exc:
            raise TransferError(translate_error(exc, secrets=self._secrets)) from None
        # AllDebrid's ``filename`` and ``filesize`` are metadata -- the
        # candidate's name and its reported ``expected_bytes`` (a plausibility
        # size) -- never resolver-attested identity (AUDIT-1.0.18 R1-2, as
        # C1/C3): AllDebrid does not state that ``filesize`` is the exact byte
        # count of what its link delivers, and an equal name and size are no
        # proof that two links are one file. Equivalence with another source
        # is proven only by core's content, fingerprint or integrity evidence
        # (``transfers.mirrors``). This holds for every path that reaches
        # here: an immediate unlock, a delayed member, a refresh's re-issue and
        # a refresh preparation's generated link.
        native_name = native.get("filename") or native.get("name")
        return TransferCandidate(
            str(native_name or request.name),
            (Endpoint(urlsplit(endpoint).scheme, endpoint),), size,
            provider_id=self.descriptor.id, refresh_request=request,
            source_identity=SourceIdentity("host", str(urlsplit(link).hostname or "").casefold().removeprefix("www.").rstrip(".")),
            # The unlocked endpoint is AllDebrid's own delivery capability;
            # the requested hoster is identified by ``source_identity``.
            delivery=DeliveryKind.PROVIDER_ISSUED,
        )

    def _preparing(self, request: TransferRequest, link: str, delayed_id: str, *, deadline: float,
                   name=None, size=0) -> ResolutionResult:
        """A delayed generation handed to core's preparation contract: its
        durable resource carries the id, so every later poll, retry or
        restart reads this generation; nothing here waits for it."""
        resource = delayed_resource(delayed_id, link, deadline=deadline, name=name or request.name, size=size)
        observation = ProviderObservation(resource, ResourceState.PREPARING, delayed_generation(resource).name,
                                          request=request, file_manifest=delayed_manifest(resource))
        # The generation's bound is a preparation fact core may use when this
        # answer is new material for an artifact that already exists (a
        # re-resolution of a materialized request): core's refresh preparation.
        return ResolutionResult(ResourceState.PREPARING, observation=observation,
                                preparation_deadline_seconds=max(0.0, float(deadline) - self._clock()) or None)

    def _bound_member(self, request: TransferRequest, delayed_id: str, link: str) -> tuple[str, str]:
        """The generation a delayed member names, only as its own parent
        resource states it (AUDIT-1.0.18 R1-1 (c)): a member AllDebrid's own
        manifest produced (``producer``) whose parent resource core handed over
        (``produced_from``) is exactly that generation -- same id, same hoster
        link. Anything else of this shape (a submitted link, another
        integration's member, a member of a different generation) is refused
        here, with no ``link/delayed`` read and no unlock: an address names no
        authority of its own. Core's claim point refuses such a request first
        (``ProviderApplicability.member_hosts``); this is the provider's own
        binding, not a second policy."""
        parent = request.produced_from
        generation = (delayed_generation(parent) if request.producer == self.descriptor.id
                      and isinstance(parent, ProviderResource) and parent.provider_id == self.descriptor.id
                      else None)
        if generation is None or generation.delayed_id != delayed_id or generation.link != link:
            raise self._foreign_member(Stage.RESOLUTION)
        return generation.delayed_id, generation.link

    def _foreign_member(self, stage: Stage) -> TransferError:
        return TransferError(NormalizedError(Domain.REQUEST, Category.UNSUPPORTED_REQUEST, stage,
                                             Retryability.NEVER, origin=Origin.USER,
                                             integration_id=self.descriptor.id))

    async def _delayed_member(self, request: TransferRequest, delayed_id: str, link: str) -> ResolutionResult:
        """The one member of a generated delayed link: one ``link/delayed``
        read. A generation AllDebrid no longer knows or has ended is never
        retried forever and never re-issued here: the member is described by
        its durable refresh identity alone (the fact of transient material,
        no address), so core issues it when it is
        executed -- through ``refresh``, whose delayed answer core then waits
        out in its own refresh preparation (``refresh_prepared``), bounded by
        the generation's deadline and free of the member's resolution budget."""
        try:
            native = await self._call(self.client.delayed_link, delayed_id)
        except TransferError as exc:
            if exc.error.category != Category.CANDIDATE_EXPIRED:
                raise
            return self._reissued_member(request, link)
        state, error = delayed_status(native, now=self._clock(), deadline=float("inf"), stage=Stage.RESOLUTION)
        if error is not None:
            return self._reissued_member(request, link)
        if state != ResourceState.AVAILABLE:
            raise TransferError(delayed_generation_error("pending", stage=Stage.RESOLUTION))
        return ResolutionResult(ResourceState.AVAILABLE, (self._unlocked(request, link, native),))

    def _reissued_member(self, request: TransferRequest, link: str) -> ResolutionResult:
        """A member whose generation is gone: its durable form only -- the
        fact of transient material and the refresh identity that issues it
        anew from ``link`` -- with no unlock now."""
        return ResolutionResult(ResourceState.AVAILABLE, (TransferCandidate(
            str(request.name or "download"), (Endpoint("https", "", transient=True),), 0,
            provider_id=self.descriptor.id, refresh_request=request,
            source_identity=SourceIdentity("host", str(urlsplit(link).hostname or "").casefold().removeprefix("www.").rstrip(".")),
            delivery=DeliveryKind.PROVIDER_ISSUED,
        ),))

    def _refresh_preparing(self, request: TransferRequest, link: str, delayed_id: str, *,
                           name=None, size=0) -> ResolutionResult:
        """A refresh's delayed answer as the core refresh-preparation fact:
        PREPARING on the generation's resource, bounded by AllDebrid's
        generation time. Core persists it and hands it back to
        ``refresh_prepared``; nothing here waits or remembers it."""
        resource = delayed_resource(delayed_id, link, deadline=self._clock() + DELAYED_GENERATION_SECONDS,
                                    name=name or request.name, size=size)
        observation = ProviderObservation(resource, ResourceState.PREPARING, delayed_generation(resource).name,
                                          request=request)
        return ResolutionResult(ResourceState.PREPARING, observation=observation,
                                preparation_deadline_seconds=DELAYED_GENERATION_SECONDS)

    async def _issue(self, request: TransferRequest, link: str) -> ResolutionResult:
        """A fresh link for hoster ``link``, for a refresh -- one unlock, never
        a wait: the link at once, or AllDebrid's delayed generation as a
        refresh preparation for core to continue."""
        native = await self._call(self.client.unlock_link, link, stage=Stage.CANDIDATE_PREPARATION)
        if native.get("delayed"):
            return self._refresh_preparing(request, link, str(native["delayed"]),
                                           name=native.get("filename") or native.get("name"),
                                           size=native.get("filesize") or native.get("size"))
        return ResolutionResult(ResourceState.AVAILABLE, (self._unlocked(request, link, native),))

    def _native_id(self, resource: ProviderResource) -> str:
        if resource.provider_id != self.descriptor.id or not resource.context.get("id"):
            raise TransferError(NormalizedError(Domain.PROVIDER, Category.INVALID_ADAPTER_RESPONSE,
                                                Stage.RECONCILIATION, integration_id=self.descriptor.id))
        return str(resource.context["id"])

    @normalized_boundary(Stage.RECONCILIATION)
    async def observe(self, resource: ProviderResource) -> ProviderObservation:
        generation = delayed_generation(resource)
        if generation is not None:
            # One ``link/delayed`` read per core poll. A generation AllDebrid
            # no longer knows (``DELAYED_INVALID_ID``) is expired: only a new
            # resolution -- a new unlock -- can follow it.
            try:
                native = await self._call(self.client.delayed_link, generation.delayed_id,
                                          stage=Stage.RECONCILIATION)
            except TransferError as exc:
                if exc.error.category == Category.CANDIDATE_EXPIRED:
                    return ProviderObservation(resource, ResourceState.EXPIRED, generation.name, error=exc.error)
                raise
            return delayed_observation(native, resource, now=self._clock())
        native_id = self._native_id(resource)
        try:
            records = await self._call(self.client.get_magnet_status, native_id, stage=Stage.RECONCILIATION)
        except TransferError as exc:
            if exc.error.category == Category.RESOURCE_NOT_FOUND:
                return ProviderObservation(resource, ResourceState.ABSENT, error=exc.error)
            raise
        matches = [record for record in records if str(record.get("id")) == native_id]
        if not matches:
            if records:
                raise TransferError(NormalizedError(Domain.PROVIDER, Category.INVALID_ADAPTER_RESPONSE,
                                                    Stage.RECONCILIATION, integration_id=self.descriptor.id))
            return ProviderObservation(resource, ResourceState.ABSENT)
        observation = observation_from_native(matches[0], resource=resource)
        # Provider-local fallback: an AVAILABLE status without an inline file tree
        # can still yield the complete neutral manifest from the existing file
        # endpoint. Core never learns which endpoint produced the facts.
        if observation.state == ResourceState.AVAILABLE and observation.file_manifest is None:
            try:
                files = await self._call(self.client.get_magnet_files, [native_id],
                                         stage=Stage.CANDIDATE_PREPARATION)
            except TransferError:
                files = None
            tree = file_manifest_from_files_response(files, native_id,
                                                     root_name=observation.name)
            if tree is not None:
                observation = replace(observation, file_manifest=tree)
        return observation

    @normalized_boundary(Stage.RECONCILIATION)
    async def inventory(self) -> ResourceSnapshot:
        records = await self._call(self.client.get_magnet_status, stage=Stage.RECONCILIATION)
        if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
            raise TransferError(NormalizedError(Domain.PROVIDER, Category.INVALID_ADAPTER_RESPONSE,
                                                Stage.RECONCILIATION, integration_id=self.descriptor.id))
        # Ordering and the provider's limited bulk window terminate here.
        records = sorted(records, key=lambda item: int(item.get("id") or 0))
        return ResourceSnapshot(tuple(observation_from_native(record) for record in records), complete=False)

    @normalized_boundary(Stage.CANDIDATE_PREPARATION)
    async def manifest(self, resource: ProviderResource) -> tuple[SourceEntry, ...]:
        """Executable members, in the SAME collection-root-relative coordinate
        system the early ``FileManifest`` already published.

        A generated delayed link is one member, the generation itself,
        addressed by its ``delayed_address``: resolving it reads the link
        AllDebrid generated, never unlocks again.

        ``/v4/magnet/files`` carries no name fact of its own, so the
        authoritative root name comes from this provider's own resource
        context, which its observations enrich (``translation.with_root_name``).
        """
        generation = delayed_generation(resource)
        if generation is not None:
            return (SourceEntry(generation.name, generation.size, generation.name,
                                TransferRequest("https", delayed_address(generation.delayed_id, generation.link),
                                                generation.name, preferred_provider=self.descriptor.id)),)
        native_id = self._native_id(resource)
        root_name = collection_root_name(resource)
        records = await self._call(self.client.get_magnet_files, [native_id], stage=Stage.CANDIDATE_PREPARATION)
        entries = []
        try:
            for record in records:
                if str(record.get("id")) != native_id:
                    continue
                for member in native_members(record.get("files") or [], root_name=root_name,
                                             require_link=True):
                    request = TransferRequest(urlsplit(member.link).scheme, member.link, member.name,
                                              preferred_provider=self.descriptor.id)
                    entries.append(SourceEntry(member.name, member.expected_bytes,
                                               member.relative_path, request))
        except Exception as exc:
            raise TransferError(translate_error(exc, stage=Stage.CANDIDATE_PREPARATION,
                                                secrets=self._secrets)) from None
        return tuple(entries)

    @normalized_boundary(Stage.CANDIDATE_PREPARATION)
    async def refresh(self, candidate: TransferCandidate) -> ResolutionResult:
        if candidate.provider_id != self.descriptor.id or candidate.refresh_request is None:
            raise TransferError(NormalizedError(Domain.RESOLUTION, Category.UNSUPPORTED_CAPABILITY,
                                                Stage.CANDIDATE_PREPARATION, Retryability.NEVER,
                                                integration_id=self.descriptor.id))
        refresh_request = candidate.refresh_request
        if refresh_request.kind in {"http", "https"}:
            # Re-issued from the hoster link, as at first: a delayed
            # generation's member refreshes the link it was generated for --
            # only a member AllDebrid's own manifest produced (core's durable
            # ``producer``), whose candidate only a bound resolution made.
            member = parse_delayed_address(refresh_request.payload) if refresh_request.kind == "https" else None
            if member is not None and refresh_request.producer != self.descriptor.id:
                raise self._foreign_member(Stage.CANDIDATE_PREPARATION)
            result = await self._issue(refresh_request, member[1] if member else str(refresh_request.payload))
        else:
            result = await self.resolve(refresh_request)
        return replace(result, candidates=tuple(replace(item, relative_path=candidate.relative_path,
                                                        resource=candidate.resource,
                                                        id=candidate.id if index == 0 else item.id) for index, item in enumerate(result.candidates)))

    @normalized_boundary(Stage.CANDIDATE_PREPARATION)
    async def refresh_prepared(self, candidate: TransferCandidate, resource: ProviderResource) -> ResolutionResult:
        """One ``link/delayed`` read of the generation a refresh started
        (``CandidateRefreshContinuation``): the generated link as the refreshed
        candidate, the same preparation while AllDebrid still generates, or the
        generation's typed end (status 3; an id AllDebrid no longer knows is
        expired). Core owns the deadline, so none is applied here."""
        generation = delayed_generation(resource) if resource.provider_id == self.descriptor.id else None
        if (candidate.provider_id != self.descriptor.id or candidate.refresh_request is None
                or generation is None):
            raise TransferError(NormalizedError(Domain.RESOLUTION, Category.UNSUPPORTED_CAPABILITY,
                                                Stage.CANDIDATE_PREPARATION, Retryability.NEVER,
                                                integration_id=self.descriptor.id))
        stage = Stage.CANDIDATE_PREPARATION
        native = await self._call(self.client.delayed_link, generation.delayed_id, stage=stage)
        state, error = delayed_status(native, now=self._clock(), deadline=float("inf"), stage=stage)
        if error is not None:
            raise TransferError(error)
        if state != ResourceState.AVAILABLE:
            return ResolutionResult(ResourceState.PREPARING, observation=ProviderObservation(
                resource, ResourceState.PREPARING, generation.name, request=candidate.refresh_request))
        refreshed = self._unlocked(candidate.refresh_request, generation.link, native)
        return ResolutionResult(ResourceState.AVAILABLE, (replace(
            refreshed, id=candidate.id, relative_path=candidate.relative_path, resource=candidate.resource),))

    @normalized_boundary(Stage.CLEANUP)
    async def cleanup(self, directive: CleanupDirective) -> TransferOutcome:
        resource = directive.resource
        if delayed_generation(resource) is not None:
            # A delayed generation leaves nothing on the account to delete.
            return TransferOutcome(OutcomeKind.SUCCESS)
        if (directive.authority == CleanupAuthority.OWNED
                and resource.ownership not in {Ownership.CREATED, Ownership.ADOPTED}):
            return TransferOutcome(OutcomeKind.SKIPPED, detail="Observed provider resource retained")
        native_id = self._native_id(resource)
        try:
            await self._call(self.client._post, API_V4, "magnet/delete", {"id": native_id}, stage=Stage.CLEANUP)
        except TransferError as exc:
            if exc.error.category != Category.RESOURCE_NOT_FOUND:
                return TransferOutcome(OutcomeKind.FAILURE, exc.error)
        return TransferOutcome(OutcomeKind.SUCCESS)

    @normalized_boundary(Stage.RESOLUTION)
    async def health(self) -> HealthObservation:
        try:
            await self._call(self.client.get_user)
        except TransferError as exc:
            return HealthObservation(False, exc.error)
        return HealthObservation(True)
