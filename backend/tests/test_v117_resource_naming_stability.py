"""DP 1.0.17 objective F residual: a served name, once observed, is not lost
to a later naming read that could not be made.

An artifact rebuilt from ``unresolved`` with no execution pointer takes the
coordinate its new candidates derive (``_engine_base._materialize``). A naming
read that is unavailable on that re-resolution is no observation at all, never
evidence that the resource is called something else.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from aiohttp import web

from fake_integrations import MemoryExecutor
from providers.general_http.provider import GeneralHttpProvider
from test_v113_transport_evidence_sampling import loopback  # noqa: F401
from transfers.models import TransferRequest
from transfers.policy import TransferPolicy
from transfers.convergence_engine import TransferEngine
from transfers.registry import IntegrationRegistry
from transfers.repository import TransferRepository
import db.database as database

pytestmark = pytest.mark.asyncio

ASSET = "vodka-v0.7.5-linux-amd.tar.gz"
OPAQUE = "4c4cb977-3e5e-4e22-b9e4-4e230440fcd8"


class Storage:
    """A signed storage endpoint declaring the asset's name, which can stop
    answering (``down``) or answer without declaring one (``plain``)."""

    def __init__(self):
        self.mode = "declares"
        self.runner = None
        self.port = 0

    async def start(self):
        app = web.Application()
        app.router.add_route("GET", "/{tail:.*}", self._get)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = self.runner.addresses[0][1]
        return self

    async def _get(self, request):
        if self.mode == "down":
            return web.Response(status=503)
        headers = {"Content-Range": "bytes 0-0/4"}
        if self.mode == "declares":
            headers["Content-Disposition"] = f"attachment; filename={ASSET}"
        elif self.mode == "renamed":
            headers["Content-Disposition"] = "attachment; filename=vodka-v0.7.6-linux-amd.tar.gz"
        return web.Response(status=206, body=b"x", headers=headers)


async def test_a_naming_read_without_a_declared_name_never_renames_a_rebuilt_artifact(tmp_path, monkeypatch, loopback):  # noqa: F811
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "naming.sqlite3")
    await database.init_db()
    repository, registry = TransferRepository(), IntegrationRegistry()
    executor = MemoryExecutor(repository.authorize_execution)
    executor.claim_schemes = frozenset({"http"})
    registry.register_provider(GeneralHttpProvider())
    registry.register_executor(executor)
    engine = TransferEngine(repository, registry, download_root=str(tmp_path / "payloads"),
                            policy=TransferPolicy(retry_delay=0, adoption_stability_seconds=0))
    await engine.initialize()
    storage = await Storage().start()
    try:
        endpoint = f"http://assets.test:{storage.port}/{OPAQUE}?X-Signature=signed-capability"
        transfer = await engine.submit((TransferRequest("http", endpoint, name=OPAQUE),), name=OPAQUE,
                                       source="direct_link", deduplicate=False)

        async def rebuilt(mode):
            storage.mode = mode
            [artifact] = await repository.artifacts(transfer.id)
            await repository.artifact_state(artifact.id, "unresolved", release=True)
            await repository.retry_requests(transfer.id, request_id=artifact.request_id)
            [record] = await repository.requests(transfer.id)
            await engine._resolve(record)
            [artifact] = await repository.artifacts(transfer.id)
            return Path(artifact.target).name, artifact.candidates[0].name

        [record] = await repository.requests(transfer.id)
        await engine._resolve(record)
        [artifact] = await repository.artifacts(transfer.id)
        assert (Path(artifact.target).name, artifact.name) == (ASSET, ASSET)
        # The server could not be asked this time: no observation, so nothing is renamed.
        assert await rebuilt("down") == (ASSET, ASSET)
        # It answers but declares no name: still no evidence of another, so nothing is renamed.
        assert await rebuilt("plain") == (ASSET, ASSET)
        # It answers and declares the same: unchanged.
        assert await rebuilt("declares") == (ASSET, ASSET)
        # It now declares another name: a real change of the resource, which a rebuild still follows.
        assert await rebuilt("renamed") == ("vodka-v0.7.6-linux-amd.tar.gz", "vodka-v0.7.6-linux-amd.tar.gz")
    finally:
        await storage.runner.cleanup()
