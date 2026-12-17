"""Resolution-only provider for ordinary HTTP and HTTPS resources."""
import asyncio
from pathlib import PurePosixPath
from urllib.parse import urlparse

from services.artifact_sampling import resolve_location
from transfers.applicability import ProviderApplicability
from transfers.errors import Category, Confidence, Domain, EvidenceBasis, NormalizedError, Retryability, Stage, TransferError
from transfers.filesystem import safe_name
from transfers.models import (
    Capability, Endpoint, InputMethod, IntegrationDescriptor, ResolutionResult, ResolverArtifactIdentityEvidence,
    ResourceState, SourceIdentity, TransferCandidate, TransferRequest,
)
from transfers.requests import direct_link_filename, remote_object_coordinate

# The whole advisory naming read, collectively: every lookup, hop and response.
NAMING_DEADLINE_SECONDS = 5.0


class GeneralHttpProvider:
    applicability = ProviderApplicability(
        generic_schemes=frozenset({"http", "https"}),
    )
    descriptor = IntegrationDescriptor(
        "general_http", "HTTP(S)", frozenset({Capability.RESOLVE}),
        request_types=frozenset({"http", "https"}),
    )

    def _failure(self, category: Category, *, domain=Domain.REQUEST) -> TransferError:
        return TransferError(NormalizedError(
            domain, category, Stage.RESOLUTION, retryability=Retryability.NEVER,
            integration_id=self.descriptor.id, confidence=Confidence.HIGH,
            evidence_basis=EvidenceBasis.STRUCTURED,
        ))

    async def resolve(self, request: TransferRequest) -> ResolutionResult:
        if not isinstance(request, TransferRequest) or request.kind not in self.descriptor.request_types:
            raise self._failure(Category.UNSUPPORTED_REQUEST)
        if not isinstance(request.payload, str):
            raise self._failure(Category.INVALID_REQUEST)

        address = request.payload
        parsed = urlparse(address)
        scheme = parsed.scheme.lower()
        if scheme != request.kind or scheme not in self.descriptor.request_types or not parsed.netloc:
            raise self._failure(Category.INVALID_REQUEST)
        if parsed.username is not None or parsed.password is not None:
            raise self._failure(Category.SECURITY_POLICY_REJECTED, domain=Domain.SECURITY)

        host = str(parsed.hostname or "").strip().lower().rstrip(".")
        if not host:
            raise self._failure(Category.INVALID_REQUEST)

        name = safe_name(request.name or direct_link_filename(address))
        if not name:
            name = direct_link_filename(address)
        observed = True
        if not request.name_supplied:
            # The name the resource is served under, when its server declares one: what it
            # is, wherever this address leads (a redirect to an endpoint whose own path is an
            # opaque identifier names nothing). A name the input itself declared keeps its
            # authority; one only derived from an address yields to it.
            served = await self._served_name(request, address)
            # Only a valid declared file name is evidence of what the resource is called;
            # a read that failed, or an answer that declared none, is no such evidence.
            observed = bool(served)
            name = served or name
        candidate = TransferCandidate(
            name=name,
            endpoints=(Endpoint(scheme, address),),
            provider_id=self.descriptor.id,
            accepted_input_methods=(InputMethod.USERNAME_PASSWORD,),
            source_identity=SourceIdentity("host", host),
            # The exact resource this address asks its server for: the same link sent
            # again (another transfer) is then PAIRABLE with this one for ordinary
            # material proof -- never equivalent by the address alone.
            resolver_identity_evidence=ResolverArtifactIdentityEvidence(
                "", 0, object_coordinate=remote_object_coordinate(address)),
            # Named from its address for want of a declared name: no evidence of what the
            # resource is called, which a rebuilt artifact does not take as a new name.
            name_unobserved=not observed,
        )
        return ResolutionResult(ResourceState.AVAILABLE, (candidate,))

    @staticmethod
    async def _served_name(request: TransferRequest, address: str) -> str:
        """The file name the answering response declares (``Content-Disposition``), read
        by the one guarded location read (``artifact_sampling.resolve_location``): a
        ranged request for a single byte whose body is never read, every hop and
        redirect (at most three) and every address validated as for every other read,
        with this request's own sign-in and referrer (``request.context``), the
        local-network permission core gives this call (``local_network_permitted``),
        and no credential; it never asks for a sign-in.

        It runs while the resolution holds one of core's shared resolution slots, so
        the WHOLE read -- every DNS lookup, connection, hop and response -- has
        ``NAMING_DEADLINE_SECONDS`` together. At the deadline it is cancelled (its
        session and any connection closed; a lookup still running in the resolver's
        worker thread finishes there, and its answer starts nothing) and the name is
        unobserved. Only the declared name's last path component, made safe; nothing
        when the read fails, is refused, runs out of time or the server declares none
        -- naming never stops an acquisition, and has no retry of its own."""
        facts: dict = {}
        try:
            async with asyncio.timeout(NAMING_DEADLINE_SECONDS):
                await resolve_location(address, context=request.context,
                                       private_lan=request.local_network_permitted, facts=facts)
        except TimeoutError:
            return ""
        served = PurePosixPath(str(facts.get("filename") or "").replace("\\", "/")).name.strip()
        return safe_name(served) if served.strip(". ") else ""
