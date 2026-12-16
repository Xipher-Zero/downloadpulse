"""DP 1.0.17 objective F: a transfer is named as the resource it acquires.

The acquisition endpoint and the resource's file name are distinct facts. A
link that leads (an HTTP redirect) to an endpoint whose own path is an opaque
identifier -- a release asset's signed storage address -- is still named as
the resource:

* by the name its server declares for it (``Content-Disposition``), which the
  general HTTP provider reads through the one guarded location read
  (``artifact_sampling.resolve_location``) and reports as its candidate's name;
* and, at admission, by the address the resource was asked for at
  (``resource_addresses``, a browser download's first address), when that
  names a file and the link alone does not.

The expected names here are the literal names the fixtures serve or address,
never computed by the code under test.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from aiohttp import web

import db.database as database
from application.service import ApplicationService
from external.service import ExternalClients, ExternalRefused
from providers.general_http.provider import GeneralHttpProvider
from test_multi_mirror_general_http_convergence import MirrorFixtureServer, _build_runtime
from test_v113_transport_evidence_sampling import loopback  # noqa: F401
from transfers.models import TransferRequest
from transfers.presentation_repository import transfer_display_names
from transfers.request_context import RequestContext

pytestmark = pytest.mark.asyncio

ASSET = "vodka-v0.7.5-linux-amd.tar.gz"
OPAQUE = "4c4cb977-3e5e-4e22-b9e4-4e230440fcd8"
RELEASE_PATH = f"/Mhyster/vodka-linux-amd/releases/download/v0.7.5-linux-amd.1/{ASSET}"


class NamingOrigin:
    """Hosts of one loopback server (any name reaches it through ``loopback``):
    ``code.test`` redirects a release path to ``assets.test``'s signed opaque
    endpoint, which declares the asset's name, and other endpoints declare
    nothing, something unsafe, an encoded name, or a name behind a sign-in."""

    def __init__(self):
        self.runner = None
        self.port = 0
        self.seen: list[tuple[str, str]] = []

    async def start(self):
        app = web.Application()
        app.router.add_route("GET", "/{tail:.*}", self._get)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = self.runner.addresses[0][1]
        return self

    async def close(self):
        await self.runner.cleanup()

    def url(self, host: str, path: str) -> str:
        return f"http://{host}:{self.port}{path}"

    async def _get(self, request: web.Request) -> web.Response:
        self.seen.append((request.host.split(":")[0], request.path_qs))
        path = request.path
        if path == RELEASE_PATH:
            raise web.HTTPFound(self.url("assets.test", f"/{OPAQUE}?X-Signature=signed-capability"))
        declared = {
            f"/{OPAQUE}": f"attachment; filename={ASSET}",
            "/opaque/abc123": None,
            "/unsafe": 'attachment; filename="../../etc/evil.sh"',
            "/dots": 'attachment; filename=".."',
            "/encoded": "attachment; filename*=UTF-8''r%C3%A9sum%C3%A9%202026.pdf",
            "/missing": f"attachment; filename={ASSET}",
            "/signed-in": "attachment; filename=statement-2026-12.pdf",
        }
        if path not in declared:
            return web.Response(status=404)
        if path == "/missing":
            return web.Response(status=404, headers={"Content-Disposition": declared[path]})
        if path == "/signed-in" and "SID=signed-in-as-una" not in request.headers.get("Cookie", ""):
            return web.Response(status=403, text="sign in first")
        headers = {"Content-Range": "bytes 0-0/4"}
        if declared[path]:
            headers["Content-Disposition"] = declared[path]
        return web.Response(status=206, body=b"x", headers=headers)


async def resolved_name(request: TransferRequest) -> str:
    [candidate] = (await GeneralHttpProvider().resolve(request)).candidates
    return candidate.name


async def test_a_link_is_named_as_its_server_declares_the_resource_wherever_it_leads(loopback):  # noqa: F811
    origin = await NamingOrigin().start()
    try:
        endpoint = origin.url("assets.test", f"/{OPAQUE}?X-Signature=signed-capability")
        original = origin.url("code.test", RELEASE_PATH)
        # The incident: the redirected endpoint, named at admission by its opaque path ...
        assert await resolved_name(TransferRequest("http", endpoint, name=OPAQUE)) == ASSET
        # ... and the address it was asked for at: the same resource, the same name.
        assert await resolved_name(TransferRequest("http", original, name=ASSET)) == ASSET
        # Declared nothing: the name its address carries stays, as it always was -- nothing invented.
        assert await resolved_name(TransferRequest("http", origin.url("files.test", "/opaque/abc123"),
                                                   name="abc123")) == "abc123"
        # Unsafe: only its last path component, made safe; a name of dots names nothing.
        assert await resolved_name(TransferRequest("http", origin.url("files.test", "/unsafe"),
                                                   name="unsafe")) == "evil.sh"
        assert await resolved_name(TransferRequest("http", origin.url("files.test", "/dots"), name="dots")) == "dots"
        # An encoded declaration (RFC 6266 ``filename*``) is read as the name it encodes.
        assert await resolved_name(TransferRequest("http", origin.url("files.test", "/encoded"),
                                                   name="encoded")) == "résumé 2026.pdf"
        # Only a successful answer declares a name: a refusal's header names nothing.
        assert await resolved_name(TransferRequest("http", origin.url("files.test", "/missing"),
                                                   name="missing")) == "missing"
        # A name the input itself declared keeps its authority over the served one.
        assert await resolved_name(TransferRequest("http", endpoint, name="operator-named.tar.gz",
                                                   name_supplied=True)) == "operator-named.tar.gz"
        # Nothing answers: still resolved, by the name its address carries -- naming never stops it.
        nowhere = TransferRequest("http", "http://unanswered.test:9/files/kept.bin", name="kept.bin")
        result = await GeneralHttpProvider().resolve(nowhere)
        assert [item.name for item in result.candidates] == ["kept.bin"]
        # Behind a sign-in: read with this request's own sign-in, and only then declared.
        signed = origin.url("private.test", "/signed-in")
        assert await resolved_name(TransferRequest("http", signed, name="signed-in")) == "signed-in"
        context = RequestContext.from_submission(
            [{"name": "SID", "value": "signed-in-as-una", "domain": "private.test"}], None, [signed])
        assert await resolved_name(TransferRequest("http", signed, name="signed-in",
                                                   context=context)) == "statement-2026-12.pdf"
        # One single-byte read per resolution, never the body; the signed endpoint is read as given.
        assert ("assets.test", f"/{OPAQUE}?X-Signature=signed-capability") in origin.seen
    finally:
        await origin.close()


async def test_admission_names_a_redirected_link_by_where_its_resource_was_asked_for():
    submitted = []

    class Recorder(ApplicationService):
        def __init__(self):
            self.engine = SimpleNamespace()  # no registry: no link here asks an acquisition scope

        async def _local_network_consent(self, urls, *, allow_local_network):
            return frozenset()

        async def submit(self, requests, **kwargs):
            submitted.append((requests, kwargs))
            return {"ok": True, "id": 1}

    asked = f"https://code.example{RELEASE_PATH}"
    # Led to an endpoint whose path names nothing: named by where it was asked for.
    bare = "https://cdn.example/?X-Signature=signed-capability"
    await Recorder().submit_links([bare], resource_addresses={bare: asked})
    await Recorder().submit_links([bare])
    # Led to an address that names a file: that name is never overridden by where it was asked for.
    mirror = "https://mirror.example/files/app-1.2.zip"
    await Recorder().submit_links([mirror], resource_addresses={mirror: "https://example.org/download.php?id=123"})
    opaque = f"https://release-assets.example/{OPAQUE}?X-Signature=signed-capability"
    await Recorder().submit_links([opaque], resource_addresses={opaque: asked})
    named, alone, mirrored, kept = submitted
    assert [(request.payload, request.name, request.name_supplied) for request in named[0]] == [(bare, ASSET, False)]
    assert named[1]["name"] == ASSET
    # Without it, the endpoint names only its host, as it always did.
    assert [request.name for request in alone[0]] == ["cdn.example"] and alone[1]["name"] == "cdn.example"
    assert [request.name for request in mirrored[0]] == ["app-1.2.zip"] and mirrored[1]["name"] == "app-1.2.zip"
    # The incident's endpoint names its identifier: kept at admission, and named by what its
    # server declares at resolution (above).
    assert [request.name for request in kept[0]] == [OPAQUE]


def test_a_browser_links_job_takes_resource_addresses_as_naming_context_only():
    clients = ExternalClients(SimpleNamespace())
    endpoint = f"https://release-assets.example/{OPAQUE}?X-Signature=signed-capability"
    asked = f"https://code.example{RELEASE_PATH}"
    source = {"kind": "links", "links": [endpoint]}
    plain = clients._browser_intent({"source": source})
    named = clients._browser_intent({"source": source, "resource_addresses": {endpoint: asked}})
    assert named["resource_addresses"] == {endpoint: asked} and plain["resource_addresses"] is None
    # Not the request's identity: the same link is the same submission.
    assert named["digest"] == plain["digest"]
    for refused in ({"source": {"kind": "magnet", "magnet": "magnet:?xt=urn:btih:" + "a" * 40},
                     "resource_addresses": {endpoint: asked}},
                    {"source": source, "resource_addresses": {"https://other.example/x.bin": asked}},
                    {"source": source, "resource_addresses": {endpoint: "javascript:alert(1)"}},
                    {"source": source, "resource_addresses": [asked]}):
        with pytest.raises(ExternalRefused):
            clients._browser_intent(refused)


class _ReleaseMirror(MirrorFixtureServer):
    """The real-runtime fixture server with a release path that redirects to
    its signed opaque endpoint, which declares the asset's name."""

    def __init__(self):
        super().__init__()
        self.redirects: dict[str, str] = {}
        self.dispositions: dict[str, str] = {}

    async def _handle(self, request):
        if request.path in self.redirects:
            self.hits.append(request.path)
            raise web.HTTPFound(self.redirects[request.path])
        response = await super()._handle(request)
        if request.path in self.dispositions and 200 <= response.status < 300:
            response.headers["Content-Disposition"] = self.dispositions[request.path]
        return response


@pytest.mark.real_runtime
async def test_redirected_and_original_links_materialize_as_the_resource_with_collision_kept(tmp_path, monkeypatch):
    import services.network_safety as network_safety
    import test_multi_mirror_general_http_convergence as harness
    monkeypatch.setattr(harness, "MirrorFixtureServer", _ReleaseMirror)
    # As the harness defeats the public-destination guard for its loopback mirrors only, the
    # redirect-target check lets a hop to one of them (127.0.0.n) through; anything else is
    # still judged by the real check.
    checked = network_safety.validate_provider_download_url

    def redirect_target(url, *args, **kwargs):
        if urlsplit(url).hostname and urlsplit(url).hostname.startswith("127.0.0."):
            return url
        return checked(url, *args, **kwargs)

    monkeypatch.setattr(network_safety, "validate_provider_download_url", redirect_target)
    runtime = await _build_runtime(tmp_path, monkeypatch)
    server = runtime.server
    # Two distinct releases' bytes (separate objects, distinct content), the same asset name.
    first, second = b"first-release-bytes-" * 2048, b"second-release-bytes" * 2048
    server.route(f"/{OPAQUE}", first)
    server.dispositions[f"/{OPAQUE}"] = f"attachment; filename={ASSET}"
    server.route("/b6a0d1e2-0000-4000-8000-000000000002", second)
    server.dispositions["/b6a0d1e2-0000-4000-8000-000000000002"] = f"attachment; filename={ASSET}"
    server.redirects[RELEASE_PATH] = server.url(2, "/b6a0d1e2-0000-4000-8000-000000000002?X-Signature=s")
    try:
        # As admission names them: the redirected endpoint by its opaque path, the original by its own.
        endpoint = await runtime.engine.submit(
            (TransferRequest("http", server.url(2, f"/{OPAQUE}?X-Signature=s"), name=OPAQUE),),
            name=OPAQUE, source="direct_link", deduplicate=False)
        original = await runtime.engine.submit(
            (TransferRequest("http", server.url(1, RELEASE_PATH), name=ASSET),),
            name=ASSET, source="direct_link", deduplicate=False)

        async def done(transfer_id):
            async def check():
                async with database.get_db() as db:
                    row = await db.fetchone("SELECT status FROM torrents WHERE id=?", (transfer_id,))
                return row and row["status"] == "completed"
            return check

        await runtime.until(await done(endpoint.id), label="redirected endpoint completed", ticks=1500)
        await runtime.until(await done(original.id), label="original address completed", ticks=1500)
        async with database.get_db() as db:
            files = {int(row["torrent_id"]): dict(row) for row in await db.fetchall(
                "SELECT torrent_id, filename FROM download_files WHERE torrent_id IN (?,?)", (endpoint.id, original.id))}
            titles = await transfer_display_names(db, (endpoint.id, original.id))
        on_disk = sorted(path.name for path in runtime.downloads.iterdir() if path.is_file())
        # Both named as the resource; the second never overwrites the first: kept apart as before.
        assert on_disk == sorted([ASSET, "vodka-v0.7.5-linux-amd.tar (2).gz"])
        assert (runtime.downloads / ASSET).read_bytes() in (first, second)
        assert {(runtime.downloads / name).read_bytes() for name in on_disk} == {first, second}
        # Each artifact is the resource's own name; only its place on disk is kept apart.
        assert files[endpoint.id]["filename"] == files[original.id]["filename"] == ASSET
        # What the person is shown is the resource's name, whichever address was sent.
        assert titles[endpoint.id].startswith("vodka-v0.7.5-linux-amd.tar") and OPAQUE not in titles[endpoint.id]
        assert titles[original.id].startswith("vodka-v0.7.5-linux-amd.tar")
        # The signed endpoint was fetched as given; aria2 still never followed the redirect itself.
        assert f"/{OPAQUE}" in server.hits and RELEASE_PATH in server.hits
    finally:
        await runtime.close()
        await asyncio.sleep(0)
