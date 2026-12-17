"""DP 1.0.17 audit correctives WS1: the HTTP naming read's bounds.

R1-1   The advisory naming read (``GeneralHttpProvider._served_name``) runs inside one
       of core's shared resolution slots, so the WHOLE read -- DNS, connection, hops,
       response -- has ``NAMING_DEADLINE_SECONDS`` together. A lookup that never
       answers, or a server that never responds, ends at the deadline: the slot is
       free again, the request is cancelled (its connection closed), the name is
       unobserved, and a lookup answer that arrives later starts no I/O. The
       resolver's worker thread itself finishes on its own (disclosed residual).
R1-D1  The naming read's private-LAN permission is core's, for this call: the
       admission consent only while the Local Network Connections policy is on now
       (``TransferRequest.local_network_permitted``). Proven by an unprivileged
       dial-recording hook BELOW the real guard (URL validation, the pre-read
       resolution check and the connect-time resolver all run unchanged): a denied
       read records no dial; an allowed one records exactly the validated private
       dial. The synthetic private target is never connected to.
R1-D2  ``ResolutionResult.identification`` is core's classification: a provider that
       sets it returns an invalid answer (``INVALID_ADAPTER_RESPONSE``).

Only disposable databases under ``tmp_path``, fabricated ``.test`` names, a
controlled resolver and loopback listeners on OS-chosen ports.
"""
from __future__ import annotations

import asyncio
import socket
import threading
import time

import aiohttp.connector
import pytest

import db.database as database
import providers.general_http.provider as general_http
import services.network_safety as safety
from fake_integrations import MemoryExecutor
from providers.general_http.provider import GeneralHttpProvider
from transfers.convergence_engine import TransferEngine
from transfers.errors import Category, TransferError
from transfers.models import ResolutionResult, ResourceState, TransferRequest
from transfers.policy import TransferPolicy
from transfers.registry import IntegrationRegistry
from transfers.repository import TransferRepository

SLOW = "slow-dns.test"           # its lookup answers only when the test releases it
SILENT = "silent.test"           # resolves at once to a listener that never answers
NAS = "nas.lan.test"             # resolves to a synthetic RFC1918 address, never dialled
NAS_ADDRESS = "192.168.77.10"
HOPS = "hops.test"               # resolves at once to a loopback server that redirects slowly
REBIND = "rebind.lan.test"       # private when checked before the read, metadata at connect time
OTHER_NAS = "other.lan.test"     # another private host, never the one consented
DEADLINE = 0.4


class Resolver:
    """The system resolver, controlled: ``socket.getaddrinfo`` as the event loop's
    executor thread calls it (the real ``loop.getaddrinfo`` path)."""

    def __init__(self, monkeypatch):
        self.release = threading.Event()
        self.finished = threading.Event()
        self.rebind_calls = 0
        self.rebind_after = 2
        real = socket.getaddrinfo

        def answer(address, port, family=0, type=0, proto=0, flags=0):
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port or 0))]

        def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
            if host == SLOW:
                self.release.wait(10)
                self.finished.set()
                return answer("127.0.0.1", port)
            if host in {SILENT, HOPS}:
                return answer("127.0.0.1", port)
            if host == REBIND:
                self.rebind_calls += 1
                # Private for the two validations before the request; metadata at connect.
                return answer(NAS_ADDRESS if self.rebind_calls <= self.rebind_after else "169.254.169.254", port)
            if host == OTHER_NAS:
                return answer("192.168.77.11", port)
            if host == NAS:
                return answer(NAS_ADDRESS, port)
            return real(host, port, family, type, proto, flags)

        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


class Listener:
    """A raw loopback listener: counts connections, never answers, and records
    when a peer closes its connection."""

    def __init__(self):
        self.accepted = 0
        self.closed = asyncio.Event()
        self.server = None

    async def start(self):
        async def handle(reader, writer):
            self.accepted += 1
            while await reader.read(1024):
                pass
            self.closed.set()
            writer.close()

        self.server = await asyncio.start_server(handle, "127.0.0.1", 0)
        return self

    @property
    def port(self):
        return self.server.sockets[0].getsockname()[1]

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()


def admit_loopback(monkeypatch):
    """R1-1 only (not the network-policy proof): the loopback listener stands in for a
    public server, so 127.0.0.1 is judged public; every other judgement is unchanged."""
    public = safety._public_ip
    monkeypatch.setattr(safety, "_public_ip", lambda address: address == "127.0.0.1" or public(address))


async def build(tmp_path, monkeypatch, *, private_lan_connections=False):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "naming-bounds.sqlite3")
    await database.init_db()
    repository, registry = TransferRepository(), IntegrationRegistry()
    executor = MemoryExecutor(repository.authorize_execution)
    executor.claim_schemes = frozenset({"http"})
    registry.register_provider(GeneralHttpProvider())
    registry.register_executor(executor)
    engine = TransferEngine(repository, registry, download_root=str(tmp_path / "payloads"),
                            policy=TransferPolicy(retry_delay=0, adoption_stability_seconds=0,
                                                  resolution_concurrency=1,
                                                  private_lan_connections=private_lan_connections))
    await engine.initialize()
    return repository, engine


async def resolve_once(repository, engine, url, **request):
    transfer = await engine.submit((TransferRequest("http", url, **request),), source="direct_link",
                                   deduplicate=False)
    [record] = await repository.requests(transfer.id)
    started = time.monotonic()
    # A bound of its own, so a read with no deadline fails here instead of hanging.
    await asyncio.wait_for(engine._resolve(record), DEADLINE + 3)
    elapsed = time.monotonic() - started
    [artifact] = await repository.artifacts(transfer.id)
    return artifact, elapsed, transfer.id


def test_the_naming_deadline_is_five_seconds_overall():
    assert general_http.NAMING_DEADLINE_SECONDS == 5.0


@pytest.mark.asyncio
async def test_a_lookup_that_never_answers_ends_at_the_deadline_and_its_late_answer_starts_nothing(
        tmp_path, monkeypatch):
    monkeypatch.setattr(general_http, "NAMING_DEADLINE_SECONDS", DEADLINE, raising=False)
    resolver = Resolver(monkeypatch)
    admit_loopback(monkeypatch)
    listener = await Listener().start()
    repository, engine = await build(tmp_path, monkeypatch)
    try:
        artifact, elapsed, _transfer = await resolve_once(repository, engine,
                                               f"http://{SLOW}:{listener.port}/files/object.bin")
        # Ended at the deadline, still waiting on the lookup; the slot is free again.
        assert elapsed < DEADLINE + 1.0
        assert not resolver.finished.is_set()
        assert engine._resolution_slots._value == 1
        # Named from its address, as unobserved: a rebuild never takes it as evidence.
        assert artifact.name == "object.bin" and artifact.candidates[0].name_unobserved is True
        # The lookup answers late: its worker thread finishes, and nothing connects.
        resolver.release.set()
        assert await asyncio.to_thread(resolver.finished.wait, 5)
        await asyncio.sleep(0.3)
        assert listener.accepted == 0
    finally:
        resolver.release.set()
        await listener.stop()


@pytest.mark.asyncio
async def test_a_server_that_never_answers_is_cancelled_at_the_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(general_http, "NAMING_DEADLINE_SECONDS", DEADLINE, raising=False)
    Resolver(monkeypatch)
    admit_loopback(monkeypatch)
    listener = await Listener().start()
    repository, engine = await build(tmp_path, monkeypatch)
    try:
        artifact, elapsed, _transfer = await resolve_once(repository, engine,
                                               f"http://{SILENT}:{listener.port}/files/object.bin")
        assert elapsed < DEADLINE + 1.0
        assert engine._resolution_slots._value == 1
        assert artifact.name == "object.bin" and artifact.candidates[0].name_unobserved is True
        # The one connection it made was closed by the cancelled request.
        assert listener.accepted == 1
        await asyncio.wait_for(listener.closed.wait(), 2)
    finally:
        await listener.stop()


class Dials:
    """Unprivileged dial recorder below every guard: aiohttp hands the connect-time
    resolver's validated answers to ``start_connection``; this records them and
    refuses, so no socket is ever opened toward the synthetic private target."""

    def __init__(self, monkeypatch, answer_port=None):
        self.made = []

        async def start_connection(addr_infos, **_kwargs):
            self.made.extend(info[4][:2] for info in addr_infos)
            if answer_port is None:
                raise OSError("synthetic target: no route")
            # An isolated synthetic response: the validated dial is answered by a
            # loopback server instead of the private address it names.
            sock = socket.create_connection(("127.0.0.1", answer_port))
            sock.setblocking(False)
            return sock

        monkeypatch.setattr(aiohttp.connector.aiohappyeyeballs, "start_connection", start_connection)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_on,expected", [
    (False, []),                                    # consented at admission, policy off now: no dial
    (True, [(NAS_ADDRESS, 8080)]),                  # consented and on: the validated private dial
])
async def test_the_naming_reads_lan_permission_is_consent_only_while_the_policy_is_on(
        tmp_path, monkeypatch, policy_on, expected):
    Resolver(monkeypatch)
    dials = Dials(monkeypatch)
    repository, engine = await build(tmp_path, monkeypatch, private_lan_connections=policy_on)
    artifact, _elapsed, transfer_id = await resolve_once(repository, engine, f"http://{NAS}:8080/share/object.bin",
                                            local_network_consent=True)
    assert dials.made == expected
    assert artifact.name == "object.bin" and artifact.candidates[0].name_unobserved is True
    # The durable consent is exactly what admission recorded, whatever the policy.
    [record] = await repository.requests(transfer_id)
    assert record.request.local_network_consent is True
    assert record.request.local_network_permitted is False


@pytest.mark.asyncio
async def test_without_consent_the_policy_alone_permits_no_private_dial(tmp_path, monkeypatch):
    Resolver(monkeypatch)
    dials = Dials(monkeypatch)
    repository, engine = await build(tmp_path, monkeypatch, private_lan_connections=True)
    await resolve_once(repository, engine, f"http://{NAS}:8080/share/object.bin")
    assert dials.made == []


@pytest.mark.asyncio
async def test_the_permission_is_call_scoped_and_core_supplied(tmp_path, monkeypatch):
    _repository, engine = await build(tmp_path, monkeypatch, private_lan_connections=True)
    consented = TransferRequest("http", f"http://{NAS}/a.bin", local_network_consent=True)
    handed = await engine._with_context(None, consented)
    assert handed.local_network_permitted is True and consented.local_network_permitted is False
    assert engine._without_context(handed) == consented
    assert engine._without_context(handed).local_network_permitted is False
    assert (await engine._with_context(None, TransferRequest("http", f"http://{NAS}/a.bin"))
            ).local_network_permitted is False
    engine.policy = TransferPolicy(private_lan_connections=False)
    assert (await engine._with_context(None, consented)).local_network_permitted is False
    # Whatever a copy says, core decides again; and storage never restores it.
    assert (await engine._with_context(None, handed)).local_network_permitted is False
    from transfers import codec
    assert codec.request({"kind": "http", "payload": "http://x/y", "local_network_permitted": True}
                         ).local_network_permitted is False


def test_a_provider_set_identification_flag_is_an_invalid_answer():
    with pytest.raises(TransferError) as raised:
        TransferEngine._authoritative_provider_result(
            "general_http", ResolutionResult(ResourceState.UNKNOWN, identification=True), request_kind="http")
    assert raised.value.error.category == Category.INVALID_ADAPTER_RESPONSE
    # Core's own classification is stamped, and only from core's argument.
    plain = ResolutionResult(ResourceState.UNKNOWN)
    assert TransferEngine._authoritative_provider_result(
        "general_http", plain, request_kind="http", identification=True).identification is True
    assert TransferEngine._authoritative_provider_result(
        "general_http", plain, request_kind="http").identification is False


class Redirector:
    """A loopback HTTP server: each hop waits ``delay`` then redirects to the next
    path on the same host; ``/target/<n>`` redirects to ``location`` instead."""

    def __init__(self, delay=0.0, location=None):
        self.delay, self.location, self.requests = delay, location, []
        self.runner = None

    async def start(self):
        from aiohttp import web

        async def hop(request):
            self.requests.append(request.path)
            await asyncio.sleep(self.delay)
            if self.location is not None:
                raise web.HTTPFound(self.location)
            step = int(request.match_info["n"])
            raise web.HTTPFound(f"/hop/{step + 1}/object.bin")

        app = web.Application()
        app.router.add_get("/hop/{n}/object.bin", hop)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = self.runner.addresses[0][1]
        return self


@pytest.mark.asyncio
async def test_the_deadline_is_overall_across_redirect_hops_not_per_hop(tmp_path, monkeypatch):
    """Every hop answers well inside any per-request timeout; together they pass the deadline."""
    monkeypatch.setattr(general_http, "NAMING_DEADLINE_SECONDS", DEADLINE, raising=False)
    Resolver(monkeypatch)
    admit_loopback(monkeypatch)
    server = await Redirector(delay=DEADLINE * 0.75).start()
    repository, engine = await build(tmp_path, monkeypatch)
    try:
        artifact, elapsed, _transfer = await resolve_once(repository, engine,
                                                          f"http://{HOPS}:{server.port}/hop/1/object.bin")
        assert elapsed < DEADLINE + 0.5
        # Stopped mid-chain: without an overall deadline all four hops would run.
        assert server.requests[0] == "/hop/1/object.bin" and len(server.requests) < 4
        assert engine._resolution_slots._value == 1
        assert artifact.name == "object.bin" and artifact.candidates[0].name_unobserved is True
    finally:
        await server.runner.cleanup()


@pytest.mark.asyncio
async def test_an_outer_cancellation_is_never_turned_into_a_resolution(monkeypatch):
    admit_loopback(monkeypatch)
    resolver_gate = Resolver(monkeypatch)
    request = TransferRequest("http", f"http://{SLOW}:1/files/object.bin")
    task = asyncio.create_task(GeneralHttpProvider().resolve(request))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    resolver_gate.release.set()


@pytest.mark.asyncio
async def test_a_permitted_lan_read_redirected_to_another_private_host_is_refused_before_its_dial(
        tmp_path, monkeypatch):
    Resolver(monkeypatch)
    server = await Redirector(location=f"http://{OTHER_NAS}:8080/share/object.bin").start()
    dials = Dials(monkeypatch, answer_port=server.port)
    repository, engine = await build(tmp_path, monkeypatch, private_lan_connections=True)
    try:
        artifact, _elapsed, _transfer = await resolve_once(repository, engine, f"http://{NAS}:8080/hop/1/object.bin",
                                                           local_network_consent=True)
        # The consented host was dialled (answered synthetically); the redirect's
        # private host was refused by the guard, so it was never dialled.
        assert dials.made == [(NAS_ADDRESS, 8080)] and server.requests == ["/hop/1/object.bin"]
        assert artifact.candidates[0].name_unobserved is True
    finally:
        await server.runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("rebind_after,lookups", [
    (2, 3),     # private at both validations before the request, metadata at connect: the connector refuses
    (1, 2),     # metadata already at the per-hop validation: refused there, before any connection
])
async def test_a_permitted_lan_name_rebinding_is_refused_before_its_dial(tmp_path, monkeypatch, rebind_after,
                                                                         lookups):
    resolver = Resolver(monkeypatch)
    resolver.rebind_after = rebind_after
    dials = Dials(monkeypatch)
    repository, engine = await build(tmp_path, monkeypatch, private_lan_connections=True)
    artifact, _elapsed, _transfer = await resolve_once(repository, engine, f"http://{REBIND}:8080/share/object.bin",
                                                       local_network_consent=True)
    # Lookups: resolve_location's validation, _guarded_request's per-hop validation, then
    # the connect-time resolver (PublicDestinationResolver). Whichever answers metadata
    # refuses it, and nothing is dialled.
    assert resolver.rebind_calls == lookups and dials.made == []
    assert artifact.candidates[0].name_unobserved is True
