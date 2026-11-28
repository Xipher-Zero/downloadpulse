"""DP 1.0.13 *arr compatibility adapter, SABnzbd dialect.

Discriminating proofs of the SABnzbd-shaped facade (``api.arr_sabnzbd``) over
the real application, middleware, native external contract
(``external.service``), canonical engine, demand ledger, staged NZB ingress and
filesystem: what Sonarr and Radarr send (upstream wire evidence in
``tests/fixtures/arr_sabnzbd``), answered in shapes their parsers accept,
with every decision made by an existing owner.

No live Sonarr or Radarr runs here: their parsing rules are restated below
from their source (``arr_*_accepts``) and every response is checked against
them.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest
import pytest_asyncio

import core.config as config
import db.database as database
from auth import accounts
from auth.permissions import ACTIONS, Capability, ROLE_CAPABILITIES
from auth.accounts import Role
from api import arr_sabnzbd
from core.version import read_version
from external import arr
from external.intake import MAX_NZB_BYTES
from external.profiles import ExternalDeliverySettings
from external.service import ExternalRefused
from integrations.usenet.nzb import read as read_nzb
from test_external_client_foundation import complete, demands, http, transfer_of, world  # noqa: F401 - fixtures
from test_universal_lifecycle import failure
from test_v113_nzb_link_ingress import nzb as posting
from transfers.errors import Category, Recovery, Retryability
from transfers.models import ResolutionResult, ResourceState, TransferState
from transfers.staged_input import StagedInputStore

pytestmark = pytest.mark.asyncio

API = "/api/sabnzbd/api"
FIXTURES = Path(__file__).parent / "fixtures" / "arr_sabnzbd"
NZB = posting()
OTHER_NZB = posting(2)

# ── what Sonarr/Radarr's SABnzbd client parses (Sonarr 57816c14, Radarr
#    df2faa64; src/NzbDrone.Core/Download/Clients/Sabnzbd/) ─────────────────
# SabnzbdDownloadStatus.cs: any other string fails the WHOLE poll.
ARR_STATUSES = {"Grabbing", "Queued", "Paused", "Checking", "Downloading", "QuickCheck", "Verifying", "Repairing",
                "Fetching", "Extracting", "Moving", "Running", "Completed", "Failed", "Deleted", "Propagating"}
# SabnzbdQueueTimeConverter.cs:15-28: H:M:S or D:H:M:S integers, never null.
ARR_TIMELEFT = re.compile(r"\d+:\d+:\d+(:\d+)?")
# SabnzbdPriority.cs, read by name (SabnzbdPriorityTypeConverter.cs).
ARR_PRIORITIES = {"Default", "Paused", "Low", "Normal", "High", "Force"}
# Sabnzbd.cs:38, 334-404: unanchored, minimum 0.7.0.
ARR_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+|x)")


def arr_queue_accepts(body: dict) -> list[dict]:
    """``SabnzbdQueue``/``SabnzbdQueueItem`` deserialization (``queue`` token)."""
    queue = body["queue"]
    assert isinstance(queue["paused"], bool)
    for slot in queue["slots"]:
        assert slot["status"] in ARR_STATUSES, slot
        assert isinstance(slot["index"], int)
        assert ARR_TIMELEFT.fullmatch(slot["timeleft"]), slot
        Decimal(slot["mb"]), Decimal(slot["mbleft"])
        int(slot["percentage"])
        assert slot["priority"] in ARR_PRIORITIES
        assert all(isinstance(slot[key], str) and slot[key] for key in ("nzo_id", "filename", "cat"))
    return queue["slots"]


def arr_history_accepts(body: dict) -> list[dict]:
    """``SabnzbdHistory``/``SabnzbdHistoryItem`` deserialization (``history`` token)."""
    for slot in body["history"]["slots"]:
        assert slot["status"] in ARR_STATUSES, slot
        assert isinstance(slot["bytes"], int)
        assert all(isinstance(slot[key], str) for key in ("nzo_id", "name", "category", "storage", "fail_message"))
        # "Unpacking failed, write error or disk is full?" turns Failed into a
        # Warning (Sabnzbd.cs:140-148): never produced by the facade.
        assert slot["fail_message"].lower() != "unpacking failed, write error or disk is full?"
    return body["history"]["slots"]


def arr_error(body: dict) -> str:
    """``SabnzbdProxy.CheckForError``: ``status`` false carries ``error``."""
    assert body["status"] is False and isinstance(body["error"], str) and body["error"]
    return body["error"]


def fixture_request(name: str, key="request") -> tuple[str, dict]:
    """The upstream fixture's recorded request: method and query parameters."""
    request = json.loads((FIXTURES / name).read_text())[key]
    return request["method"], dict(parse_qsl(urlsplit(request["url"]).query))


# ── harness ─────────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def sab(http, world, tmp_path):
    """The foundation's HTTP harness (password mode, real middleware and
    application) plus the staged NZB ingress the composition root wires and a
    provider that takes the canonical ``nzb`` request. ``key``/``other`` are
    the raw tokens of two clients of the Sonarr Integration account."""
    world.application.staged_input = StagedInputStore(str(tmp_path / "staged"))
    world.application.nzb_reader = read_nzb
    world.provider.descriptor = replace(world.provider.descriptor,
                                        request_types=world.provider.descriptor.request_types | {"nzb"})
    # The harness's second token is another client of the same account; both
    # may use the tv profile.
    other_client = next(token["client_id"] for token in await accounts.list_tokens(world.accounts.sonarr.id)
                        if token["label"] == "http-other")
    profiles = [profile.model_copy(update={"clients": [*profile.clients, other_client]}) if profile.id == "tv"
                else profile for profile in config.get_settings().external_delivery.profiles]
    config.apply_settings(config.get_settings().model_copy(update={
        "external_delivery": ExternalDeliverySettings(profiles=profiles)}))
    yield SimpleNamespace(client=http.client, http=http, store=world.application.staged_input,
                          key=http.client_headers["Authorization"].split(" ", 1)[1],
                          other=http.other_headers["Authorization"].split(" ", 1)[1])


async def call(sab, mode, *, key=None, method="GET", files=None, **params):
    query = {"mode": mode, **params, "apikey": sab.key if key is None else key, "output": "json"}
    if key == "":
        query.pop("apikey")
    return await sab.client.request(method, API, params=query, files=files)


async def addfile(sab, data=NZB, *, filename="Show.S01E01.nzb", cat="tv", key=None, field="name", **params):
    params.setdefault("priority", "-100")
    return await call(sab, "addfile", key=key, method="POST", cat=cat,
                      files={field: (filename, data, "application/x-nzb")}, **params)


async def submitted(sab, **kwargs) -> str:
    response = await addfile(sab, **kwargs)
    body = response.json()
    assert response.status_code == 200 and body["status"] is True, body
    assert len(body["nzo_ids"]) == 1
    return body["nzo_ids"][0]


async def queue(sab, key=None, **params) -> list[dict]:
    return arr_queue_accepts((await call(sab, "queue", key=key, **{"start": "0", "limit": "0", **params})).json())


async def history(sab, key=None, **params) -> list[dict]:
    return arr_history_accepts((await call(sab, "history", key=key, **{"start": "0", "limit": "60", **params})).json())


async def jobs():
    async with database.get_db() as db:
        return await db.fetchall("SELECT * FROM external_jobs ORDER BY created_at")


async def fail(world, transfer_id, *, terminal=False):
    """Fail one transfer through the core: a resolution refusal it does not
    retry by itself -- an obstruction an operator can clear (the provider's
    credentials were refused), or, ``terminal``, a source that does not
    exist, which invalidates the submission."""
    world.provider.responses = [ResolutionResult(ResourceState.UNKNOWN, error=failure(
        Category.SOURCE_NOT_FOUND, retryability=Retryability.NEVER) if terminal else failure(
        Category.AUTHENTICATION_FAILED, retryability=Retryability.AFTER_REAUTH, recovery=Recovery.REAUTHENTICATE))]
    for _ in range(3):
        await world.engine.tick()
        world.now[0] += 1000
    assert (await world.repository.get(transfer_id)).state == TransferState.FAILED


# ── 1. connection and authentication ────────────────────────────────────────

async def test_connection_test_answers_what_arr_reads_with_the_integration_token(sab):
    method, params = fixture_request("connection_version.json")
    version = (await sab.client.request(method, API, params={**params, "apikey": sab.key})).json()
    # The dialect's fixed SABnzbd compatibility version (never DownloadPulse's release number).
    assert version == {"version": arr_sabnzbd.SABNZBD_VERSION}
    major, minor, patch = ARR_VERSION.search(version["version"]).groups()
    assert (int(major), int(minor), int(patch)) >= (0, 7, 0)
    method, params = fixture_request("connection_get_config.json")
    body = (await sab.client.request(method, API, params={**params, "apikey": sab.key})).json()
    misc = body["config"]["misc"]
    assert misc["complete_dir"].startswith("/") and misc["pre_check"] is False
    # The shortest profile retention (168 h) is SABnzbd "days-7": *arr knows
    # completed items leave the history (RemovesCompletedDownloads, <14 days).
    assert (misc["history_retention_option"], misc["history_retention_number"]) == ("days-delete", 7)
    assert body["config"]["sorters"] == []
    # SABnzbd's default category first, as SABnzbd always lists it (its empty
    # folder is ``complete_dir``), then exactly this client's NZB-permitted
    # categories, each at its import root: a rooted dir is the category's full
    # path to *arr (OsPath +).
    assert [(item["name"], item["dir"]) for item in body["config"]["categories"]] == [("*", ""), ("tv", "/imports/tv")]
    assert not any(item["dir"].endswith("*") for item in body["config"]["categories"])


@pytest.mark.parametrize("variant", ["missing", "wrong", "whitespace", "revoked", "disabled"])
async def test_an_absent_or_invalid_key_is_refused_in_the_form_arr_reports(sab, world, variant):
    key = {"missing": "", "wrong": "dp_wrong", "whitespace": "dp_a b"}.get(variant)
    if variant == "revoked":
        await accounts.revoke_token(world.accounts.sonarr.id, sab.http.token["id"])
    if variant == "disabled":
        await accounts.set_enabled(accounts.DEFAULT_ADMIN_ID, world.accounts.sonarr.id, False)
    for mode in ("get_config", "get_cats", "queue", "history", "addurl"):
        response = await call(sab, mode, key=key)
        assert response.status_code == 200
        assert arr_error(response.json()) == ("API Key Required" if variant == "missing" else "API Key Incorrect")
    # SABnzbd's keyless modes answer a request that presents no key; a key
    # that IS presented is still verified, and a bad one refused.
    for mode in ("version", "auth"):
        body = (await call(sab, mode, key=key)).json()
        if variant == "missing":
            assert body == ({"version": arr_sabnzbd.SABNZBD_VERSION} if mode == "version" else {"auth": "apikey"})
        else:
            assert arr_error(body) == "API Key Incorrect"
    refused = await addfile(sab, key=key)
    assert refused.json()["status"] is False
    assert await jobs() == []


@pytest.mark.parametrize("mode", ["open", "password"])
async def test_no_session_cookie_or_open_mode_ever_stands_in_for_the_key(sab, mode):
    if mode == "open":
        current = config.get_settings().model_copy(update={"auth_password_enabled": False})
        config.apply_settings(current)
        config.save_settings(current)
    for headers in ({}, sab.http.admin_headers):
        response = await sab.client.get(API, params={"mode": "queue", "output": "json"}, headers=headers)
        assert arr_error(response.json()) == "API Key Required"
    # The same token as a Bearer header is the same client.
    bearer = await sab.client.get(API, params={"mode": "queue", "output": "json"}, headers=sab.http.client_headers)
    assert arr_queue_accepts(bearer.json()) == []


async def test_the_query_key_authenticates_nothing_but_the_protocol_endpoint(sab, world):
    nzo_id = await submitted(sab)
    transfer_id = await transfer_of(nzo_id)
    for method, path in (("GET", f"/api/torrents/{transfer_id}"), ("DELETE", f"/api/torrents/{transfer_id}"),
                         ("POST", f"/api/torrents/{transfer_id}/pause"), ("GET", "/api/torrents"),
                         ("POST", "/api/processing/pause"), ("GET", "/api/external/v1/jobs"),
                         ("GET", "/api/external/profiles")):
        response = await sab.client.request(method, path, params={"apikey": sab.key})
        assert response.status_code == 401, (method, path, response.text)
    # The facade is the external-client capability and nothing more.
    assert ACTIONS["api.arr_sabnzbd.sabnzbd_api"] is Capability.EXTERNAL_CLIENT
    assert Capability.EXTERNAL_CLIENT not in ROLE_CAPABILITIES[Role.ADMIN]
    assert not {Capability.TRANSFERS_READ, Capability.TRANSFERS_OPERATE, Capability.TRANSFERS_DESTROY,
                Capability.ADMINISTER} & ROLE_CAPABILITIES[Role.INTEGRATION]
    assert (await world.repository.get(transfer_id)).state not in {TransferState.CANCELLED, TransferState.DELETED}


async def test_the_key_never_reaches_a_log_or_a_response(sab, caplog):
    caplog.set_level(logging.DEBUG)
    responses = [await call(sab, "get_config"), await addfile(sab), await addfile(sab, data=b"not a posting"),
                 await call(sab, "queue", name="delete", value="job_x", del_files="1"),
                 await call(sab, "history"), await call(sab, "nonsense"),
                 await addfile(sab, filename="bad.nzb", cat="unknown"),
                 await call(sab, "queue", key=sab.key + "x")]
    for response in responses:
        assert sab.key not in response.text and sab.key[8:] not in response.text
    assert sab.key not in caplog.text and sab.key[8:] not in caplog.text
    # The application's own log sanitizer redacts a logged protocol URL.
    from core.logging_utils import sanitize_log_value
    assert sab.key not in sanitize_log_value(f"GET {API}?mode=queue&apikey={sab.key}&output=json")


# ── 2. submission and retry identity ────────────────────────────────────────

async def test_addfile_admits_one_job_and_one_demand_through_the_staged_nzb_ingress(sab, world):
    method, params = fixture_request("submit_addfile.json")
    assert (method, params["cat"], params["priority"]) == ("POST", "tv", "-100")
    response = await sab.client.post(API, params={**params, "apikey": sab.key},
                                     files={"name": ("Show.S01E01.nzb", NZB, "application/x-nzb")})
    body = response.json()
    assert body["status"] is True and body["nzo_ids"][0].startswith("job_")
    [job] = await jobs()
    assert (job["id"], job["category"], job["source_kind"], job["display_name"]) == (
        body["nzo_ids"][0], "tv", "nzb", "Show.S01E01")
    assert json.loads(job["source_summary"]) == {"kind": "nzb", "name": "Show.S01E01.nzb"}
    transfer_id = await transfer_of(job["id"])
    [demand] = await demands(transfer_id)
    assert demand["id"] == job["demand_id"] and demand["withdrawn_at"] is None
    # The canonical nzb request carries a staged reference, never the bytes.
    records = await world.repository.requests(transfer_id)
    assert [record.request.kind for record in records] == ["nzb"]
    assert not isinstance(records[0].request.payload, (bytes, str))
    assert len(list(Path(sab.store.root).iterdir())) == 1
    # The answer is the logical job alone: no transfer, demand or path.
    assert body == {"status": True, "nzo_ids": [job["id"]]}


@pytest.mark.parametrize("data,expected", [
    (b"", "invalid_source"), (b"<nzb>not a posting", "invalid_source"),
    (b"<html><body>an indexer error page</body></html>", "invalid_source"),
    (NZB[: len(NZB) // 2], "invalid_source"), (b"x" * (MAX_NZB_BYTES + 1), "source_too_large")],
    # Named: an id built from the oversized body would be a single multi-megabyte line in every log.
    ids=["empty", "not_xml", "indexer_error_page", "truncated", "oversized"])
async def test_an_invalid_truncated_or_oversized_nzb_is_refused_with_nothing_admitted(sab, data, expected):
    error = arr_error((await addfile(sab, data=data)).json())
    assert expected in error
    assert await jobs() == [] and await demands() == []
    # A refused posting's staged bytes are discarded at once.
    assert (list(Path(sab.store.root).iterdir()) if Path(sab.store.root).exists() else []) == []


async def test_a_body_beyond_the_upload_ceiling_is_refused_before_it_is_read(sab):
    response = await addfile(sab, data=b"x" * (MAX_NZB_BYTES + 128 * 1024))
    assert response.status_code == 413
    assert await jobs() == []


@pytest.mark.parametrize("variant", ["field", "missing", "get", "paused", "pp", "password", "no_category",
                                     "default_category", "unknown_category", "foreign_category", "malformed"])
async def test_an_unsupported_or_malformed_submission_is_declined_explicitly(sab, variant):
    if variant == "field":
        # Neither of SABnzbd's own file fields (``name``, ``nzbfile``).
        response = await addfile(sab, field="upload")
    elif variant == "missing":
        response = await call(sab, "addfile", method="POST", cat="tv", priority="0")
    elif variant == "get":
        response = await call(sab, "addfile", cat="tv")
    elif variant == "paused":
        response = await addfile(sab, priority="-2")
    elif variant == "pp":
        # A valid level is accepted (test_post_processing_*); this is none.
        response = await addfile(sab, pp="7")
    elif variant == "password":
        response = await addfile(sab, password="3")
    elif variant in {"no_category", "default_category"}:
        response = await addfile(sab, cat="" if variant == "no_category" else "*")
    elif variant == "malformed":
        response = await sab.client.post(API, params={"mode": "addfile", "cat": "tv", "apikey": sab.key},
                                         content=b"--x\r\nbroken", headers={"Content-Type": "multipart/form-data; boundary=x"})
    else:
        # "movies" exists but names a profile this client may not use: the
        # same answer as a category nobody configured.
        response = await addfile(sab, cat="nonexistent" if variant == "unknown_category" else "movies")
    error = arr_error(response.json())
    if variant in {"unknown_category", "foreign_category"}:
        assert error == "This category selects no delivery profile for this client (unknown_category)"
    if variant in {"no_category", "default_category"}:
        assert "DownloadPulse has no default category" in error
    assert await jobs() == [] and await demands() == []


async def test_every_unimplemented_mode_is_declined(sab):
    # (``addurl`` is answered from 1.0.9: test_addurl_*.)
    for mode, extra in (("pause", {}), ("resume", {}), ("retry", {"value": "job_x"}), ("change_cat", {}),
                        ("queue", {"name": "pause", "value": "job_x"}), ("queue", {"name": "priority"}),
                        ("server_stats", {}), ("warnings", {}), ("addlocalfile", {}), ("", {})):
        arr_error((await call(sab, mode, **extra)).json())
    assert await jobs() == []


async def test_an_identical_resubmission_answers_the_same_job_while_it_is_live(sab):
    first = await submitted(sab)
    # A lost reply: *arr parks the release and sends it again later.
    assert await submitted(sab) == first
    concurrent = await asyncio.gather(*(addfile(sab) for _ in range(4)))
    assert {response.json()["nzo_ids"][0] for response in concurrent} == {first}
    assert len(await jobs()) == 1 and len(await demands()) == 1


async def test_concurrent_identical_first_submissions_resolve_to_one_job_and_one_demand(sab):
    responses = await asyncio.gather(*(addfile(sab) for _ in range(5)))
    assert len({response.json()["nzo_ids"][0] for response in responses}) == 1
    assert len(await jobs()) == 1 and len(await demands()) == 1


@pytest.mark.parametrize("change", ["bytes", "filename", "category", "client"])
async def test_a_different_identity_is_a_different_job(sab, world, change):
    profiles = [profile.model_copy(update={"clients": [*profile.clients, sab.http.token["client_id"]]})
                for profile in config.get_settings().external_delivery.profiles]
    config.apply_settings(config.get_settings().model_copy(update={
        "external_delivery": ExternalDeliverySettings(profiles=profiles)}))
    first = await submitted(sab)
    second = await submitted(sab, **{"bytes": {"data": OTHER_NZB}, "filename": {"filename": "Other.nzb"},
                                     "category": {"cat": "movies"}, "client": {"key": sab.other}}[change])
    assert first != second
    assert len(await jobs()) == 2 and len(await demands()) == 2


@pytest.mark.parametrize("ended", ["withdrawn", "acknowledged", "failed"])
async def test_a_job_that_left_the_view_is_never_reused(sab, world, ended):
    first = await submitted(sab)
    transfer_id = await transfer_of(first)
    if ended == "failed":
        await fail(world, transfer_id, terminal=True)
        assert arr_history_accepts((await call(sab, "history")).json())[0]["status"] == "Failed"
    else:
        if ended == "acknowledged":
            await complete(world, transfer_id)
        assert (await call(sab, "queue" if ended == "withdrawn" else "history", name="delete", value=first,
                           del_files="1")).json()["status"] is True
    second = await submitted(sab)
    assert second != first
    assert len(await jobs()) == 2


async def test_an_admission_that_fails_is_never_answered_as_success_and_a_retry_admits_once(sab, world, monkeypatch):
    original = world.application.submit

    async def broken(*args, **kwargs):
        raise RuntimeError("storage went away")

    monkeypatch.setattr(world.application, "submit", broken)
    assert "submission_outcome_unknown" in arr_error((await addfile(sab)).json())
    assert await demands() == []
    monkeypatch.setattr(world.application, "submit", original)
    nzo_id = await submitted(sab)
    assert len(await jobs()) == 1 and len(await demands()) == 1
    assert nzo_id == (await jobs())[0]["id"]


async def test_the_keyed_native_contract_is_unchanged_and_takes_the_nzb_kind(sab, world):
    import base64

    source = {"kind": "nzb", "nzb_base64": base64.b64encode(NZB).decode(), "filename": "Show.S01E01.nzb"}
    created = await sab.client.post("/api/external/v1/jobs", headers=sab.http.client_headers,
                                    json={"idempotency_key": "k-1", "category": "tv", "source": source})
    assert created.status_code == 201, created.text
    replay = await sab.client.post("/api/external/v1/jobs", headers=sab.http.client_headers,
                                   json={"idempotency_key": "k-1", "category": "tv", "source": source})
    assert (replay.status_code, replay.json()["id"]) == (200, created.json()["id"])
    keyless = await sab.client.post("/api/external/v1/jobs", headers=sab.http.client_headers,
                                    json={"category": "tv", "source": source})
    assert keyless.json()["detail"]["code"] == "idempotency_key_required"
    # The live derivation is not reachable over the native API, and never
    # takes a caller key or another source kind.
    external = world.external
    with pytest.raises(ExternalRefused) as caught:
        await external.submit_live(world.clients.a, {"idempotency_key": "x", "category": "tv", "source": source})
    assert caught.value.code == "invalid_request"
    with pytest.raises(ExternalRefused) as caught:
        await external.submit_live(world.clients.a, {"category": "tv", "source": {"kind": "links", "links":
                                                                                   ["https://example.com/a.mkv"]}})
    assert caught.value.code == "unsupported_source"
    capabilities = (await sab.client.get("/api/external/v1/capabilities", headers=sab.http.client_headers)).json()
    assert capabilities["limits"]["nzb_bytes"] == MAX_NZB_BYTES and "nzb" in capabilities["source_kinds"]


# ── 3. queue and history projection ─────────────────────────────────────────

async def test_the_queue_is_truthful_and_parseable_through_every_phase(sab, world):
    nzo_id = await submitted(sab)
    transfer_id = await transfer_of(nzo_id)
    [slot] = await queue(sab, category="tv")
    assert (slot["nzo_id"], slot["filename"], slot["cat"], slot["status"]) == (nzo_id, "Show.S01E01", "tv", "Grabbing")
    # No invented size, speed or time left.
    assert (slot["mb"], slot["mbleft"], slot["timeleft"]) == ("0.00", "0.00", "0:00:00")
    await world.engine.tick()
    [slot] = await queue(sab)
    assert slot["status"] in {"Downloading", "Queued", "Grabbing"} and slot["nzo_id"] == nzo_id
    assert await history(sab) == []
    await complete(world, transfer_id)
    assert await queue(sab) == []
    [slot] = await history(sab, category="tv")
    assert (slot["nzo_id"], slot["status"], slot["category"]) == (nzo_id, "Completed", "tv")
    assert slot["storage"] == "/imports/tv/Show.S01E01.nzb" and slot["bytes"] == 4


async def test_a_torrent_the_same_client_submitted_in_the_same_category_is_never_a_sabnzbd_item(sab, world):
    """The dialect lists only what it accepts (FUNC-A02): a magnet this same
    client submitted in the same category -- the qBittorrent dialect's item --
    is in neither the queue nor the history, while the NZB is."""
    from auth.models import Principal

    nzo_id = await submitted(sab)
    principal = Principal.integration_token(world.accounts.sonarr, sab.http.token["id"],
                                            sab.http.token["client_id"])
    torrent, _ = await world.external.submit(principal, {
        "idempotency_key": "magnet-1", "category": "tv",
        "source": {"kind": "magnet", "magnet": "magnet:?xt=urn:btih:" + "e" * 40 + "&dn=episode.mkv"}})
    assert [slot["nzo_id"] for slot in await queue(sab)] == [nzo_id]
    await complete(world, await transfer_of(nzo_id))
    await complete(world, await transfer_of(torrent["id"]))
    assert [(slot["nzo_id"], slot["status"]) for slot in await history(sab)] == [(nzo_id, "Completed")]
    assert await queue(sab) == []


async def test_a_retried_completed_item_returns_to_the_queue_and_is_completed_again_once_re_verified(sab, world):
    """A reopened delivery is never offered (FUNC-A01, D-X1): an operator
    Retry of the completed, not yet removed item moves it from history back
    to the queue under the same ``nzo_id`` -- never ``Completed`` with a
    storage path while its material is acquired again -- and it is Completed
    again once the work completes and is re-verified."""
    nzo_id = await submitted(sab)
    transfer_id = await transfer_of(nzo_id)
    await complete(world, transfer_id)
    [done] = await history(sab)
    assert (done["nzo_id"], done["status"]) == (nzo_id, "Completed") and done["storage"]
    await world.application.retry(transfer_id)
    # The queue is polled first, right after the Retry: the reopen is seen at
    # once (never missed for up to the re-verification interval), and the item
    # is never in both listings or in neither.
    [slot] = await queue(sab)
    assert slot["nzo_id"] == nzo_id and slot["status"] in {"Grabbing", "Queued", "Downloading"}
    assert await history(sab) == []
    await complete(world, transfer_id)
    assert await queue(sab) == []
    [again] = await history(sab)
    assert (again["nzo_id"], again["status"], again["storage"]) == (nzo_id, "Completed", done["storage"])


async def test_an_operator_pause_reads_paused_and_a_global_pause_flags_the_queue(sab, world):
    nzo_id = await submitted(sab)
    transfer_id = await transfer_of(nzo_id)
    await world.engine.tick()
    await world.application.pause(transfer_id)
    [slot] = await queue(sab)
    assert slot["status"] == "Paused"
    await world.application.resume(transfer_id)
    await world.application.pause_all()
    body = (await call(sab, "queue", start="0", limit="0")).json()
    arr_queue_accepts(body)
    assert body["queue"]["paused"] is True


@pytest.mark.parametrize("terminal", [True, False], ids=["release-invalidating", "operator-correctable"])
async def test_a_failure_reaches_history_only_when_the_core_says_failed(sab, world, terminal):
    """A core failure reaches history, but it is Failed -- on which *arr
    blocklists the release -- unless it is positively an obstruction an
    operator clears (here: the provider refused its credentials), which is
    Paused: *arr keeps waiting, nothing is blocklisted, and the same job
    continues once the operator fixes it (D-X2 / FUNC-A10). A source that
    does not exist stays Failed. The native job is unchanged by either."""
    nzo_id = await submitted(sab)
    transfer_id = await transfer_of(nzo_id)
    await fail(world, transfer_id, terminal=terminal)
    assert await queue(sab) == []
    [slot] = await history(sab)
    job = await world.external.job(sab_principal(world, sab), nzo_id)
    assert (job["phase"], job["reason"], job["actionability"]) == ("failed", "acquisition_failed", "operator")
    if terminal:
        assert (slot["nzo_id"], slot["status"], slot["storage"]) == (nzo_id, "Failed", "")
        assert slot["fail_message"] == "DownloadPulse: acquisition_failed"
    else:
        assert (slot["nzo_id"], slot["status"], slot["storage"], slot["fail_message"]) == (nzo_id, "Paused", "", "")


async def test_a_download_clients_own_failure_with_its_retries_spent_stays_failed(sab, world):
    """The Usenet service's own failure (missing articles, a repair that
    failed: ``TRANSFER_FAILED``, which the core retries with backoff) ends
    the job once its retries are spent, and stays Failed -- *arr must
    blocklist that release and search again; it never waits forever."""
    from transfers.errors import Domain, NormalizedError, Stage

    nzo_id = await submitted(sab)
    transfer_id = await transfer_of(nzo_id)
    native = NormalizedError(Domain.EXECUTOR, Category.TRANSFER_FAILED, Stage.EXECUTION, Retryability.BACKOFF)
    assert await world.repository.state(transfer_id, TransferState.FAILED, error=native)
    [slot] = await history(sab)
    assert (slot["nzo_id"], slot["status"]) == (nzo_id, "Failed")


async def test_only_a_positive_operator_obstruction_is_kept_from_failed():
    """The one rule both dialects share (``arr.release_failed``): every
    failed job is final -- what *arr may blocklist -- except a positive
    obstruction an operator clears with the release never at fault: an
    acquisition failure of an obstruction category, or a delivery-side
    reason. Anything unknown, missing or ambiguous stays final."""
    def job(reason, category=None, phase="failed"):
        return {"phase": phase, "reason": reason, "actionability": "operator",
                **({"error": {"category": category}} if category else {})}

    final = [job("acquisition_failed", category) for category in (
        "source_not_found", "source_unavailable", "resource_not_found", "transfer_failed", "content_invalid",
        "checksum_mismatch", "size_mismatch", "destination_blocked", "no_transfer_candidate", "")]
    final += [job("acquisition_failed"), job("finalization_failed"), job("shared_transfer_failed"),
              job("demand_missing"), {"phase": "failed", "reason": "cancelled", "actionability": "resubmit"},
              {"phase": "failed", "reason": "deleted", "actionability": "resubmit"}]
    clearable = [job("acquisition_failed", category) for category in (
        "authentication_failed", "credential_missing", "invalid_configuration", "provider_unavailable",
        "provider_maintenance", "executor_unavailable", "quota_exceeded", "disk_full",
        "download_storage_unavailable")]
    clearable += [job(reason) for reason in (
        "profile_unavailable", "profile_root_outside_downloads", "outside_export_root", "material_missing",
        "extraction_outputs_unrecorded", "extraction_outputs_unattributable", "nothing_delivered")]
    other = [job("delivered", phase="completed"), job("downloading", phase="processing"),
             job("withdrawn_by_client", phase="withdrawn")]
    assert [arr.release_failed(item) for item in final] == [True] * len(final)
    assert [arr.release_failed(item) for item in clearable + other] == [False] * len(clearable + other)


async def test_each_client_and_category_sees_only_its_own_items_and_ids_survive_restart(sab, world):
    mine = await submitted(sab)
    other = await submitted(sab, key=sab.other, data=OTHER_NZB)
    assert [slot["nzo_id"] for slot in await queue(sab)] == [mine]
    assert [slot["nzo_id"] for slot in await queue(sab, key=sab.other)] == [other]
    assert await queue(sab, category="movies") == []
    # Another client's ID cannot be removed (nor learned to exist).
    removed = (await call(sab, "queue", name="delete", value=mine, del_files="1", key=sab.other)).json()
    assert removed == {"status": True, "nzo_ids": []}
    assert [row["withdrawn_at"] for row in await demands()] == [None, None]
    # A restart rebuilds the same view from durable state.
    from application.service import ApplicationService
    from external.service import ExternalClients

    restarted = ExternalClients(ApplicationService(world.engine))
    listing = await restarted.visible(sab_principal(world, sab), settled=False)
    assert [job["id"] for job in listing["jobs"]] == [mine]


def sab_principal(world, sab):
    from auth.models import Principal

    token = sab.http.token
    return Principal.integration_token(world.accounts.sonarr, token["id"], token["client_id"])


async def test_completion_is_advertised_only_as_one_complete_location(sab, world):
    assert arr.output_location({"state": "partial", "files": []}) is None
    files = [{"import_path": "/imports/tv/Show.S01/e1.mkv"}, {"import_path": "/imports/tv/Show.S01/sub/e1.srt"}]
    available = {"state": "available", "import_root": "/imports/tv", "files": files, "total_bytes": 12}
    assert arr.output_location(available) == ("/imports/tv/Show.S01", 12)
    # Two files directly in the shared root: no single folder is this job's.
    loose = {**available, "files": [{"import_path": "/imports/tv/a.mkv"}, {"import_path": "/imports/tv/b.mkv"}]}
    assert arr.output_location(loose) is None
    assert arr.output_location({**available, "state": "unavailable"}) is None
    nzo_id = await submitted(sab)
    transfer_id = await transfer_of(nzo_id)
    await complete(world, transfer_id)
    assert (await history(sab))[0]["status"] == "Completed"
    # The committed material disappears before *arr removed the item: no
    # longer importable, never Completed, and not a failure either.
    (world.payloads / "Show.S01E01.nzb").unlink()
    [slot] = await history(sab)
    assert (slot["nzo_id"], slot["status"], slot["storage"]) == (nzo_id, "Verifying", "")
    # Material lost before any delivery was ever committed is the native
    # verdict -- failed, operator action -- which never invalidates the
    # release: Paused, never Failed (*arr would blocklist it; D-X2).
    lost = await submitted(sab, data=OTHER_NZB, filename="Lost.nzb")
    await complete(world, await transfer_of(lost))
    (world.payloads / "Lost.nzb").unlink()
    assert {slot["nzo_id"]: slot["status"] for slot in await history(sab)}[lost] == "Paused"


# ── 4. removal, post-import and del_files ───────────────────────────────────

@pytest.mark.parametrize("del_files", ["0", "1"])
async def test_removing_a_completed_item_acknowledges_it_and_keeps_dp_history(sab, world, del_files):
    nzo_id = await submitted(sab)
    transfer_id = await transfer_of(nzo_id)
    await complete(world, transfer_id)
    assert (await history(sab))[0]["status"] == "Completed"
    material = world.payloads / "Show.S01E01.nzb"
    # *arr imports by moving, then removes the item from its client.
    material.rename(world.payloads / "imported.nzb")
    method, params = fixture_request("remove_history_delete.json", "request_completed")
    removed = await sab.client.request(method, API, params={**params, "value": nzo_id, "del_files": del_files,
                                                            "apikey": sab.key})
    assert removed.json() == {"status": True, "nzo_ids": [nzo_id]}
    assert await history(sab) == [] and await queue(sab) == []
    async with database.get_db() as db:
        delivery = await db.fetchone("SELECT acknowledged_at FROM external_deliveries WHERE job_id=?", (nzo_id,))
    assert delivery["acknowledged_at"] is not None
    # DownloadPulse's transfer, demand and the moved file are untouched; nothing
    # is reacquired or reclassified as failed.
    for _ in range(3):
        await world.engine.tick()
    assert (await world.repository.get(transfer_id)).state == TransferState.COMPLETED
    assert [row["withdrawn_at"] for row in await demands(transfer_id)] == [None]
    assert (world.payloads / "imported.nzb").exists()
    assert len(await world.repository.requests(transfer_id)) == 1
    # A retried remove is idempotent.
    again = await sab.client.request(method, API, params={**params, "value": nzo_id, "apikey": sab.key})
    assert again.json()["status"] is True


@pytest.mark.parametrize("del_files", ["0", "1"])
async def test_removing_exclusive_active_work_cancels_it_through_the_core(sab, world, del_files):
    nzo_id = await submitted(sab)
    transfer_id = await transfer_of(nzo_id)
    await world.engine.tick()
    method, params = fixture_request("remove_queue_delete.json")
    removed = await sab.client.request(method, API, params={**params, "value": nzo_id, "del_files": del_files,
                                                            "apikey": sab.key})
    assert removed.json() == {"status": True, "nzo_ids": [nzo_id]}
    # Stopped by the core, and -- needed by nobody -- retired from the
    # ordinary transfer lists by the canonical (soft) delete.
    assert (await world.repository.get(transfer_id)).state == TransferState.DELETED
    assert await queue(sab) == [] and await history(sab) == []


async def shared_magnet(world, sab):
    """This SABnzbd client's job and another client's job on ONE canonical
    transfer. Uploaded NZBs carry no canonical fingerprint, so shared work is
    built from a magnet submitted through the native contract; removal acts on
    any of the client's jobs by its ID alike."""
    from test_external_client_foundation import body

    mine, _ = await world.external.submit(sab_principal(world, sab), body("shared-mine"))
    theirs, _ = await world.external.submit(world.clients.r, body("shared-theirs", category="movies"))
    transfer_id = await transfer_of(mine["id"])
    assert await transfer_of(theirs["id"]) == transfer_id
    return mine["id"], theirs["id"], transfer_id


async def test_removing_shared_active_work_withdraws_only_the_callers_demand(sab, world):
    mine, theirs, transfer_id = await shared_magnet(world, sab)
    assert (await call(sab, "queue", name="delete", value=mine, del_files="1")).json()["nzo_ids"] == [mine]
    state = (await world.repository.get(transfer_id)).state
    assert state not in {TransferState.CANCELLED, TransferState.DELETED}
    assert sorted(row["withdrawn_at"] is None for row in await demands(transfer_id)) == [False, True]
    assert (await world.external.job(world.clients.r, theirs))["phase"] != "withdrawn"
    assert await queue(sab) == []


async def test_removing_a_failed_item_follows_the_core_failure_policy(sab, world):
    nzo_id = await submitted(sab)
    transfer_id = await transfer_of(nzo_id)
    await fail(world, transfer_id)
    method, params = fixture_request("remove_history_delete.json", "request_failed")
    assert (await sab.client.request(method, API, params={**params, "value": nzo_id, "apikey": sab.key})).json() \
        == {"status": True, "nzo_ids": [nzo_id]}
    assert await history(sab) == []
    # The core decides what an unneeded failed transfer becomes.
    assert (await world.repository.get(transfer_id)).state in {TransferState.CANCELLED, TransferState.FAILED}


async def test_a_requester_arriving_during_removal_keeps_the_work(sab, world, monkeypatch):
    from test_external_client_foundation import body

    job, _ = await world.external.submit(sab_principal(world, sab), body("racing-mine"))
    transfer_id = await transfer_of(job["id"])
    original = world.application.withdraw_demand

    async def racing(demand_ids, *, by, **options):
        # Another client's demand on the same work lands after the facade
        # read the job and before the core settles the withdrawal.
        await world.external.submit(world.clients.r, body("racing-theirs", category="movies"))
        return await original(demand_ids, by=by, **options)

    monkeypatch.setattr(world.application, "withdraw_demand", racing)
    assert (await call(sab, "queue", name="delete", value=job["id"], del_files="1")).json()["status"] is True
    assert (await world.repository.get(transfer_id)).state not in {TransferState.CANCELLED, TransferState.DELETED}
    assert [row["withdrawn_at"] is None for row in await demands(transfer_id)].count(True) == 1


@pytest.mark.parametrize("value,del_files", [("", "1"), ("all", "1"), ("job_x", "yes")])
async def test_a_malformed_removal_is_refused_and_changes_nothing(sab, value, del_files):
    nzo_id = await submitted(sab)
    arr_error((await call(sab, "queue", name="delete", value=value, del_files=del_files)).json())
    assert [slot["nzo_id"] for slot in await queue(sab)] == [nzo_id]


# ── 5. identity continuity, sharing and robustness ─────────────────────────

async def test_rotation_keeps_the_items_and_a_shared_key_is_one_client(sab, world):
    nzo_id = await submitted(sab)
    successor, raw = await accounts.create_token(world.accounts.sonarr.id, "rotated", succeeds=sab.http.token["id"])
    assert arr_error((await call(sab, "queue")).json()) == "API Key Incorrect"
    assert [slot["nzo_id"] for slot in await queue(sab, key=raw)] == [nzo_id]
    # Two *arr instances deliberately given one key are one client: they see
    # one view, and an identical NZB from either is the same live job.
    assert await submitted(sab, key=raw) == nzo_id
    # The other token of the same account is a different client throughout.
    assert await queue(sab, key=sab.other) == []
    assert (await call(sab, "queue", name="delete", value=nzo_id, key=sab.other)).json()["nzo_ids"] == []


async def test_no_parameter_selects_another_client_and_paging_is_bounded(sab):
    mine = await submitted(sab)
    # The other client names this client's ID: it still sees only its own.
    mine_client = sab.http.token["client_id"]
    for spoof in ({"client_id": mine_client}, {"client": mine_client}, {"cat": "tv"}):
        assert [slot["nzo_id"] for slot in await queue(sab, key=sab.other, **spoof)] == []
    assert [slot["nzo_id"] for slot in await queue(sab, start="1")] == []
    assert [slot["nzo_id"] for slot in await queue(sab, limit="1")] == [mine]
    for bad in ({"start": "-1"}, {"limit": "x"}, {"start": "1e9"}):
        assert "invalid_request" in arr_error((await call(sab, "queue", **bad)).json())
    body = (await call(sab, "history", limit="100000")).json()
    assert arr_history_accepts(body) == []


async def test_every_native_condition_reads_as_a_status_arr_parses(sab):
    from api.arr_sabnzbd import _QUEUE_STATUS

    assert set(_QUEUE_STATUS.values()) <= ARR_STATUSES
    # Every native unfinished reason, including the two a completed-phase
    # refresh can leave while material is not yet verifiable or shared work
    # is still running, maps to a parseable non-terminal status.
    for reason in ("awaiting_resolution", "queued", "resolving", "input_required", "downloading", "verifying",
                   "finalizing", "paused", "processing", "served_by_shared_transfer", "verifying_material"):
        assert _QUEUE_STATUS.get(reason, "Downloading") in ARR_STATUSES - {"Completed", "Failed", "Deleted"}


# ── 1.0.9: the rest of SABnzbd's submission surface other clients use ──────

def _served_nzb(monkeypatch, data=NZB, filename="Show.S01E01.nzb"):
    """The NZB link's fetch, served without a network (the native fetch's own
    owner, ``services.artifact_sampling.http_body``, replaced), and the test
    indexer's name taken as public."""
    import application.service as service_module
    import services.artifact_sampling as sampling
    fetched = []

    def served(address, **kwargs):
        fetched.append(address)
        if kwargs.get("facts") is not None:
            kwargs["facts"]["filename"] = filename

        async def body():
            yield data
        return body()

    async def consent(self, addresses, allow_local_network=False):
        return set()

    monkeypatch.setattr(sampling, "http_body", served)
    monkeypatch.setattr(service_module.ApplicationService, "_local_network_consent", consent)
    return fetched


async def _permit(kinds, profile_id="tv"):
    settings = config.get_settings()
    profiles = [profile.model_copy(update={"source_kinds": kinds}) if profile.id == profile_id else profile
                for profile in settings.external_delivery.profiles]
    config.apply_settings(settings.model_copy(update={"external_delivery": ExternalDeliverySettings(profiles=profiles)}))


async def test_addurl_admits_the_nzb_link_as_a_native_job_listed_like_an_upload(sab, monkeypatch):
    fetched = _served_nzb(monkeypatch)
    url = "https://indexer.example/api?t=get&id=abc&apikey=indexer-secret"
    response = await call(sab, "addurl", name=url, cat="tv", nzbname="Show S01E01", priority="0")
    body = response.json()
    assert response.status_code == 200 and body["status"] is True, body
    [nzo_id] = body["nzo_ids"]
    [job] = await jobs()
    assert (job["id"], job["source_kind"], job["category"]) == (nzo_id, "nzb_link", "tv")
    assert len(await demands()) == 1
    # DownloadPulse fetched it, once, through its own fetch owner; the dialect fetched nothing.
    assert fetched == [url]
    # Listed in the queue as an uploaded NZB is, under the client's own name for it.
    [slot] = await queue(sab)
    assert (slot["nzo_id"], slot["filename"], slot["cat"]) == (nzo_id, "Show S01E01", "tv")
    # The indexer's key in the link is never shown back, nor stored in the clear.
    assert "indexer-secret" not in json.dumps(await queue(sab)) + json.dumps(dict(job))
    # The same link again, while the job lives: the same item, no second job.
    again = await call(sab, "addurl", name=url, cat="tv", nzbname="Show S01E01")
    assert again.json()["nzo_ids"] == [nzo_id] and len(await jobs()) == 1
    # Removed as any item is (its demand withdrawn).
    removed = await call(sab, "queue", name="delete", value=nzo_id)
    assert removed.json() == {"status": True, "nzo_ids": [nzo_id]}


async def test_addurl_needs_a_profile_that_permits_nzb_links(sab, monkeypatch):
    fetched = _served_nzb(monkeypatch)
    await _permit(["nzb"])                      # NZB files, not NZB links
    error = arr_error((await call(sab, "addurl", name="https://indexer.example/get/1.nzb", cat="tv")).json())
    assert "source_kind_not_permitted" in error
    assert await jobs() == [] and await demands() == [] and fetched == []
    # ... while addfile still works under that profile.
    assert (await addfile(sab)).json()["status"] is True


@pytest.mark.parametrize("variant", ["no_name", "not_http", "credential", "paused", "pp", "script", "password",
                                     "no_category", "unknown_category"])
async def test_an_unsupported_or_malformed_addurl_admits_nothing(sab, monkeypatch, variant):
    fetched = _served_nzb(monkeypatch)
    params = {"name": "https://indexer.example/get/1.nzb", "cat": "tv"}
    if variant == "no_name":
        params.pop("name")
    elif variant == "not_http":
        params["name"] = "ftp://indexer.example/get/1.nzb"
    elif variant == "credential":
        params["name"] = "https://user:secret@indexer.example/get/1.nzb"
    elif variant == "paused":
        params["priority"] = "-2"
    elif variant in {"script", "password"}:
        params[variant] = "1"
    elif variant == "pp":
        params[variant] = "7"
    elif variant == "no_category":
        params["cat"] = ""
    else:
        params["cat"] = "nonexistent"
    arr_error((await call(sab, "addurl", **params)).json())
    assert await jobs() == [] and await demands() == [] and fetched == []


async def test_addlocalfile_is_never_answered_and_reads_no_server_file(sab, monkeypatch):
    """A server-side path is never read for a client (``addlocalfile``):
    declined like any unimplemented mode, nothing admitted."""
    _served_nzb(monkeypatch)
    error = arr_error((await call(sab, "addlocalfile", name="/etc/passwd", cat="tv")).json())
    assert error == "not implemented" and await jobs() == [] and await demands() == []


async def test_addurl_and_its_queue_and_history_are_the_callers_alone(sab, monkeypatch):
    _served_nzb(monkeypatch)
    nzo_id = (await call(sab, "addurl", name="https://indexer.example/get/1.nzb", cat="tv")).json()["nzo_ids"][0]
    assert [slot["nzo_id"] for slot in await queue(sab, key=sab.other)] == []
    other = await call(sab, "queue", key=sab.other, name="delete", value=nzo_id)
    assert other.json() == {"status": True, "nzo_ids": []}
    assert [slot["nzo_id"] for slot in await queue(sab)] == [nzo_id]


@pytest.mark.parametrize("field,filename", [("nzbfile", "Show.S01E01.nzb"), ("name", "tmp3f9c2a1b"),
                                            ("name", "Show.S01E01.NZB")])
async def test_addfile_takes_sabnzbds_own_file_fields_and_any_file_name(sab, field, filename):
    response = await addfile(sab, field=field, filename=filename, nzbname="Show S01E01")
    body = response.json()
    assert body["status"] is True, body
    [job] = await jobs()
    assert job["source_kind"] == "nzb"
    [slot] = await queue(sab)
    # nzbname is the job's name as the client lists it.
    assert slot["filename"] == "Show S01E01"


async def test_addfile_still_judges_the_bytes_whatever_the_file_is_called(sab):
    error = arr_error((await addfile(sab, data=b"<not an nzb/>", filename="tmp3f9c2a1b")).json())
    assert error and await jobs() == []


# ── 1.0.9: connection, filters, and independently developed SABnzbd clients ─
# Each client's requests are restated from its own source (provenance:
# tests/fixtures/arr_clients/<client>.json and .md, file:line per claim). Only
# what a client can authenticate with is replayed as working: the API key.

async def test_auth_and_get_cats_answer_a_clients_connection_check(sab):
    assert (await call(sab, "auth", output="json")).json() == {"auth": "apikey"}
    cats = (await call(sab, "get_cats", output="json")).json()["categories"]
    config = (await call(sab, "get_config")).json()["config"]["categories"]
    assert cats == sorted({entry["name"] for entry in config}) and "tv" in cats
    # Another client's categories are not this one's.
    assert "movies" not in cats


async def test_nzo_ids_and_search_narrow_the_queue_and_history_to_the_callers_matches(sab, world):
    first = await submitted(sab)
    second = await submitted(sab, data=posting(2), filename="Other.Show.S02E05.nzb")
    assert [slot["nzo_id"] for slot in await queue(sab, nzo_ids=second)] == [second]
    assert [slot["nzo_id"] for slot in await queue(sab, nzo_ids=f"{first},{second}")] == [first, second]
    assert [slot["nzo_id"] for slot in await queue(sab, search="other.show")] == [second]
    assert await queue(sab, nzo_ids="job_unknown") == []
    body = (await call(sab, "queue", search="other.show", limit="50")).json()["queue"]
    assert (body["noofslots_total"], body["noofslots"]) == (1, 1)
    # Paged after filtering: the page and the total are the filtered ones.
    assert [slot["nzo_id"] for slot in await queue(sab, nzo_ids=f"{first},{second}", start="1", limit="1")] == [second]
    await complete(world, await transfer_of(first))
    assert [slot["nzo_id"] for slot in await history(sab, nzo_ids=first)] == [first]
    assert await history(sab, nzo_ids=second) == []
    assert [slot["nzo_id"] for slot in await history(sab, search="show.s01e01")] == [first]
    # Another client's ID filters to nothing.
    assert await queue(sab, key=sab.other, nzo_ids=second) == []


def _client_fixture(name: str) -> dict:
    return json.loads((Path(__file__).parent / "fixtures" / "arr_clients" / f"{name}.json").read_text())


async def test_flexget_submits_by_url_with_its_own_name_for_the_job(sab, monkeypatch):
    """FlexGet's sabnzbd output (plugins/output/sabnzbd.py:80-94): GET addurl,
    the key and everything else in the query, no ``output``, ``nzbname``
    always."""
    recorded = _client_fixture("flexget")["sabnzbd"]["calls"][0]["query"]
    assert {"apikey", "cat", "nzbname", "name"} <= set(recorded) and "output" not in recorded
    _served_nzb(monkeypatch)
    response = await sab.client.get(API, params={"mode": "addurl", "name": "https://indexer.example/get/1.nzb",
                                                 "nzbname": "Show S01E01", "cat": "tv", "apikey": sab.key})
    body = response.json()
    assert body["status"] is True and len(body["nzo_ids"]) == 1
    assert [slot["filename"] for slot in await queue(sab)] == ["Show S01E01"]


async def test_lazylibrarian_connects_submits_by_url_follows_by_search_and_removes(sab, world, monkeypatch):
    """LazyLibrarian's sabnzbd.py (fixture: SAB:25-48, 165-184; DC:296-337):
    auth, version, get_cats (must list its category); addurl with
    ``output=json``; then queue and history narrowed by ``nzo_ids`` (its
    choice above SABnzbd 3.2.0, which the dialect's fixed 5.1.3 is) or
    ``search`` (below it), ``limit=50``; removal by queue and history delete."""
    _served_nzb(monkeypatch)
    q = lambda **extra: {"output": "json", "apikey": sab.key, **extra}  # noqa: E731
    assert (await sab.client.get(API, params=q(mode="auth"))).json()      # any truthy JSON
    assert "version" in (await sab.client.get(API, params=q(mode="version"))).json()
    assert "tv" in (await sab.client.get(API, params=q(mode="get_cats"))).json()["categories"]
    added = (await sab.client.get(API, params=q(mode="addurl", name="https://indexer.example/api?t=get&id=7",
                                                nzbname="A Book Title", cat="tv"))).json()
    assert added["status"] is True
    nzo_id = added["nzo_ids"][0]
    for selector in ({"search": "A Book Title"}, {"nzo_ids": nzo_id}):
        slots = (await sab.client.get(API, params=q(mode="queue", limit="50", **selector))).json()["queue"]["slots"]
        assert [(slot["nzo_id"], slot["filename"]) for slot in slots] == [(nzo_id, "A Book Title")]
        assert all(key in slots[0] for key in ("nzo_id", "filename", "percentage"))
    await complete(world, await transfer_of(nzo_id))
    slots = (await sab.client.get(API, params=q(mode="history", limit="50", search="A Book Title",
                                                category="tv"))).json()["history"]["slots"]
    assert [(slot["nzo_id"], slot["status"], slot["fail_message"]) for slot in slots] == [(nzo_id, "Completed", "")]
    assert slots[0]["storage"]
    assert (await sab.client.get(API, params=q(mode="history", name="delete", value=nzo_id, del_files="1"))).json()[
        "status"] is True


async def test_questarr_uploads_with_its_name_and_follows_by_id(sab, world):
    """Questarr's SABnzbd client (fixture: sabnzbd submit/poll): version; a
    POST addfile with the key, ``nzbname``, ``cat`` and ``priority=0`` in the
    query and the NZB in field ``name`` as ``<title>.nzb``; then the queue,
    history by ``nzo_ids`` and ``limit=1000``, each also with ``archive=1``."""
    assert "version" in (await call(sab, "version", output="json")).json()
    response = await sab.client.post(API, params={"apikey": sab.key, "mode": "addfile", "output": "json",
                                                  "nzbname": "Some Game", "cat": "tv", "priority": "0"},
                                     files={"name": ("Some Game.nzb", NZB, "application/x-nzb")})
    nzo_id = response.json()["nzo_ids"][0]
    assert [slot["filename"] for slot in await queue(sab, output="json")] == ["Some Game"]
    await complete(world, await transfer_of(nzo_id))
    for extra in ({}, {"archive": "1"}):
        assert [slot["nzo_id"] for slot in await history(sab, nzo_ids=nzo_id, **extra)] == [nzo_id]
        assert nzo_id in [slot["nzo_id"] for slot in await history(sab, limit="1000", **extra)]
    # An archive password is never taken (DownloadPulse owns archive passwords): refused, nothing admitted.
    refused = await sab.client.post(API, params={"apikey": sab.key, "mode": "addfile", "nzbname": "Other",
                                                 "cat": "tv", "password": "secret"},
                                    files={"name": ("Other.nzb", posting(2), "application/x-nzb")})
    assert "password" in arr_error(refused.json())


# ── the SABnzbd request representation: query string and POST form body ────
# SABnzbd reads every parameter, ``apikey`` among them, from the query string
# or a POST form body alike (inventory §SABnzbd). The dialect's one reader
# (``api.arr_sabnzbd_request``) gives the authentication boundary the key and
# the dialect the parameters, from one parse of the body.

@pytest.mark.parametrize("shape", ["urlencoded_addurl", "multipart_addfile"])
async def test_the_key_and_every_parameter_may_be_carried_in_a_post_form_body(sab, monkeypatch, caplog, shape):
    """A url-encoded POST of ``addurl`` (Mylar3's form) and a multipart
    ``addfile`` with an empty query (ReadMeABook's) authenticate the same
    Integration token and submit the same native job as the query form. The
    body-carried key is logged nowhere."""
    caplog.set_level(logging.DEBUG)
    fetched = _served_nzb(monkeypatch)
    if shape == "urlencoded_addurl":
        response = await sab.client.post(API, data={
            "apikey": sab.key, "mode": "addurl", "name": "https://indexer.example/get/7.nzb", "nzbname": "Comic 001",
            "cat": "tv", "priority": "0", "output": "json"})
        kind, name = "nzb_link", "Comic 001"
    else:
        response = await sab.client.post(API, data={
            "apikey": sab.key, "mode": "addfile", "cat": "tv", "priority": "0", "output": "json"},
            files={"nzbfile": ("Book.nzb", NZB, "application/x-nzb")})
        kind, name = "nzb", "Book"
    body = response.json()
    assert response.status_code == 200 and body["status"] is True, body
    [job] = await jobs()
    assert (job["id"], job["source_kind"], job["category"]) == (body["nzo_ids"][0], kind, "tv")
    assert len(await demands()) == 1 and fetched == ([] if kind == "nzb" else ["https://indexer.example/get/7.nzb"])
    # The client that authenticated is the job's: the listing, read with the
    # key in a form body too, is that client's.
    listed = (await sab.client.post(API, data={"apikey": sab.key, "mode": "queue", "output": "json"})).json()
    assert [(slot["nzo_id"], slot["filename"]) for slot in arr_queue_accepts(listed)] == [(job["id"], name)]
    assert await queue(sab, key=sab.other) == []
    # A refused body key too (wrong, and conflicting) is logged nowhere.
    await sab.client.post(API, data={"apikey": sab.key + "x", "mode": "queue"})
    await sab.client.post(API, params={"apikey": sab.other}, data={"apikey": sab.key, "mode": "queue"})
    assert sab.key not in caplog.text and sab.other not in caplog.text


@pytest.mark.parametrize("variant", ["wrong", "whitespace", "revoked", "browser_token"])
async def test_a_body_key_is_verified_exactly_as_a_query_key(sab, world, variant):
    key = {"wrong": "dp_wrong", "whitespace": "dp_a b"}.get(variant, sab.key)
    if variant == "revoked":
        await accounts.revoke_token(world.accounts.sonarr.id, sab.http.token["id"])
    if variant == "browser_token":
        # A person's browser token is not an Integration token: refused as an unknown key is.
        key = (await accounts.issue_browser_token(accounts.DEFAULT_ADMIN_ID, "browser"))[1]
    for mode in ("get_config", "queue", "history", "version"):
        body = (await sab.client.post(API, data={"apikey": key, "mode": mode, "output": "json"})).json()
        assert arr_error(body) == "API Key Incorrect"
    refused = await sab.client.post(API, data={"apikey": key, "mode": "addfile", "cat": "tv"},
                                    files={"nzbfile": ("Book.nzb", NZB, "application/x-nzb")})
    assert arr_error(refused.json()) == "API Key Incorrect"
    assert await jobs() == []


def _form(pairs) -> tuple[bytes, dict]:
    from urllib.parse import urlencode
    return urlencode(pairs).encode(), {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.mark.parametrize("presentation", ["query_and_body", "header_and_query", "header_and_body",
                                          "query_twice", "body_twice"])
async def test_two_different_keys_are_refused_never_chosen_between(sab, presentation):
    """Both keys are valid tokens (of two clients): whichever were chosen
    would authenticate someone. Different keys in one request are refused,
    whatever their positions, and nothing is admitted."""
    query, body, headers = [("mode", "addurl"), ("cat", "tv"), ("name", "https://indexer.example/get/1.nzb")], [], {}
    if presentation == "query_and_body":
        query.append(("apikey", sab.key))
        body.append(("apikey", sab.other))
    elif presentation == "header_and_query":
        headers["Authorization"] = f"Bearer {sab.key}"
        query.append(("apikey", sab.other))
    elif presentation == "header_and_body":
        headers["Authorization"] = f"Bearer {sab.key}"
        body.append(("apikey", sab.other))
    elif presentation == "query_twice":
        query += [("apikey", sab.key), ("apikey", sab.other)]
    else:
        body += [("apikey", sab.key), ("apikey", sab.other)]
    content, form_headers = _form(body)
    response = await sab.client.post(API, params=query, content=content, headers={**headers, **form_headers})
    assert arr_error(response.json()) == "API Key Incorrect"
    assert await jobs() == []


@pytest.mark.parametrize("presentation", ["query_and_body", "header_and_query", "header_and_body", "query_twice",
                                          "body_twice"])
async def test_the_same_key_presented_more_than_once_is_that_key(sab, presentation):
    query, body, headers = [("mode", "queue"), ("output", "json")], [], {}
    if presentation == "query_and_body":
        query.append(("apikey", sab.key))
        body.append(("apikey", sab.key))
    elif presentation == "header_and_query":
        headers["Authorization"] = f"Bearer {sab.key}"
        query.append(("apikey", sab.key))
    elif presentation == "header_and_body":
        headers["Authorization"] = f"Bearer {sab.key}"
        body.append(("apikey", sab.key))
    elif presentation == "query_twice":
        query += [("apikey", sab.key), ("apikey", sab.key)]
    else:
        body += [("apikey", sab.key), ("apikey", sab.key)]
    content, form_headers = _form(body)
    response = await sab.client.post(API, params=query, content=content, headers={**headers, **form_headers})
    assert arr_queue_accepts(response.json()) == []


@pytest.mark.parametrize("name", ["mode", "cat", "name", "nzbname"])
async def test_a_parameter_given_twice_with_different_values_is_refused(sab, monkeypatch, name):
    """In the query and in the body, with different values: ambiguous, so
    refused -- never resolved by position -- and nothing is admitted or fetched."""
    fetched = _served_nzb(monkeypatch)
    query = {"apikey": sab.key, "mode": "addurl", "cat": "tv", "name": "https://indexer.example/get/1.nzb",
             "nzbname": "One"}
    other = {"mode": "queue", "cat": "movies", "name": "https://indexer.example/get/2.nzb", "nzbname": "Two"}
    response = await sab.client.post(API, params=query, data={name: other[name]})
    assert arr_error(response.json()) == f"{name} is given more than once with different values"
    assert await jobs() == [] and fetched == []
    # The same value twice is that value.
    again = await sab.client.post(API, params=query, data={name: query[name]})
    assert again.json()["status"] is True, again.json()


async def test_an_authorization_header_of_another_scheme_is_no_credential_here(sab):
    """Only a Bearer header carries a key on this endpoint. Basic (a password
    scheme) is not read, so it neither authenticates nor conflicts: the key
    the request presents decides, as it did before form bodies were read."""
    basic = {"Authorization": "Basic b3BlcmF0b3I6ZXh0ZXJuYWwtc2VjcmV0"}
    assert arr_error((await sab.client.post(API, data={"mode": "queue"}, headers=basic)).json()) == "API Key Required"
    listed = await sab.client.post(API, data={"apikey": sab.key, "mode": "queue", "output": "json"}, headers=basic)
    assert arr_queue_accepts(listed.json()) == []


async def test_a_wrong_header_or_query_key_is_refused_with_its_body_unread(sab):
    """A presented key is verified before the body is read: an unauthenticated
    caller's form body is never parsed while it presents a wrong key."""
    import main
    body = b"mode=addurl&cat=tv&name=https%3A%2F%2Findexer.example%2Fget%2F1.nzb"
    for query, extra in ((b"apikey=dp_wrong", []), (b"", [(b"authorization", b"Bearer dp_wrong")])):
        received, sent = [], []

        async def receive():
            received.append("body")
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                 "scheme": "http", "path": API, "raw_path": API.encode(), "query_string": query, "root_path": "",
                 "server": ("127.0.0.1", 80), "client": ("127.0.0.1", 5000),
                 "headers": [(b"host", b"127.0.0.1"), (b"content-type", b"application/x-www-form-urlencoded"),
                             (b"content-length", str(len(body)).encode()), *extra]}
        await main.app(scope, receive, send)
        answer = json.loads(b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"))
        assert answer == {"status": False, "error": "API Key Incorrect"}
        assert received == []
    assert await jobs() == []


@pytest.mark.parametrize("shape", ["too_many_fields", "two_files", "not_a_form", "declared_over_ceiling",
                                   "streamed_over_ceiling"])
async def test_an_unauthenticated_body_is_bounded_before_and_while_it_is_parsed(sab, shape):
    """A body whose request presents no key in its header or query is read
    under the dialect's own upload ceiling (``external.arr.UPLOAD_CEILINGS``,
    enforced before authentication) and the reader's field and file limits;
    any violation is refused, with nothing parsed into a job."""
    if shape == "too_many_fields":
        response = await sab.client.post(API, data={**{f"f{index}": "x" for index in range(40)},
                                                    "apikey": sab.key, "mode": "queue"})
        assert arr_error(response.json()) == "API Key Required"
    elif shape == "two_files":
        response = await sab.client.post(API, data={"apikey": sab.key, "mode": "addfile", "cat": "tv"},
                                         files=[("nzbfile", ("a.nzb", NZB, "application/x-nzb")),
                                                ("name", ("b.nzb", OTHER_NZB, "application/x-nzb"))])
        assert arr_error(response.json()) == "API Key Required"
    elif shape == "not_a_form":
        response = await sab.client.post(API, json={"apikey": sab.key, "mode": "queue"})
        assert arr_error(response.json()) == "API Key Required"
    else:
        ceiling = arr.UPLOAD_CEILINGS[API]
        payload = b"apikey=" + sab.key.encode() + b"&mode=queue&pad=" + b"x" * ceiling
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if shape == "declared_over_ceiling":
            response = await sab.client.post(API, content=payload, headers=headers)
        else:
            # Streamed with no declared length: a file part (which no field
            # size limit bounds) carried past the ceiling is cut off there.
            boundary = "dpboundary"
            framed = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"apikey\"\r\n\r\n{sab.key}\r\n"
                      f"--{boundary}\r\nContent-Disposition: form-data; name=\"nzbfile\"; filename=\"a.nzb\"\r\n"
                      f"Content-Type: application/x-nzb\r\n\r\n").encode() + b"x" * ceiling + \
                f"\r\n--{boundary}--\r\n".encode()

            async def chunks():
                for offset in range(0, len(framed), 65536):
                    yield framed[offset:offset + 65536]
            response = await sab.client.post(API, params={"mode": "addfile", "cat": "tv"}, content=chunks(),
                                             headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        assert response.status_code == 413, (response.status_code, response.text[:300])
    assert await jobs() == []
    # A single over-long field is refused by the reader's field size limit
    # before the ceiling is reached.
    if shape == "too_many_fields":
        long_field = await sab.client.post(API, data={"apikey": sab.key, "mode": "queue", "pad": "x" * (2 << 20)})
        assert arr_error(long_field.json()) == "API Key Required"
    # With a verified query key the same malformed body is the dialect's to
    # report (the caller is known); still nothing is admitted.
    if shape == "too_many_fields":
        response = await sab.client.post(API, params={"apikey": sab.key},
                                         data={**{f"f{index}": "x" for index in range(40)}, "mode": "queue"})
        assert arr_error(response.json()) == "The request body is not a valid form"


async def test_a_file_is_taken_only_by_addfile(sab, monkeypatch):
    fetched = _served_nzb(monkeypatch)
    response = await sab.client.post(API, params={"apikey": sab.key, "mode": "addurl", "cat": "tv",
                                                  "name": "https://indexer.example/get/1.nzb"},
                                     files={"nzbfile": ("Book.nzb", NZB, "application/x-nzb")})
    assert arr_error(response.json()) == "Only addfile takes a file"
    assert await jobs() == [] and fetched == []


@pytest.mark.parametrize("carried", ["query", "body"])
async def test_a_sabnzbd_key_authenticates_nothing_beyond_the_sabnzbd_endpoint(sab, carried):
    """``apikey`` is SABnzbd's credential on SABnzbd's two exact paths only:
    on the native API, the qBittorrent dialect or any other path, in the query
    or a form body, it is no credential at all."""
    for method, path in (("POST", "/api/external/v1/jobs"), ("GET", "/api/external/v1/jobs"),
                         ("POST", "/api/v2/torrents/add"), ("GET", "/api/v2/app/webapiVersion"),
                         ("GET", "/api/settings"), ("POST", "/api/sabnzbd/api/extra"), ("POST", "/api/api")):
        form = {"apikey": sab.key, "mode": "queue"}
        kwargs = {"params": form} if carried == "query" else {"data": form}
        response = await sab.client.request(method, path, **kwargs)
        assert response.status_code in (401, 403, 404, 405), (method, path, response.status_code)
    assert await jobs() == []


async def test_keyless_modes_answer_without_a_key_and_reach_no_client(sab):
    """``version`` and ``auth``, which SABnzbd answers without a key (a
    connection test may send none: Mylar3's), in the query or a form body. The
    request stays anonymous: no other mode is reachable that way."""
    expected = {"version": {"version": arr_sabnzbd.SABNZBD_VERSION}, "auth": {"auth": "apikey"}}
    for mode, answer in expected.items():
        assert (await sab.client.get(API, params={"mode": mode, "output": "json"})).json() == answer
        assert (await sab.client.post(API, data={"mode": mode, "output": "json"})).json() == answer
    for mode in ("get_config", "get_cats", "queue", "history", "addurl", "addfile", "nonsense", ""):
        assert arr_error((await sab.client.post(API, data={"mode": mode})).json()) == "API Key Required"
    # An ambiguous mode is no keyless mode.
    ambiguous = await sab.client.post(API, params={"mode": "version"}, data={"mode": "queue"})
    assert arr_error(ambiguous.json()) == "API Key Required"


async def test_the_compatibility_versions_are_independent_of_the_release_version(sab, monkeypatch):
    """The dialects answer their fixed protocol identities; DownloadPulse's
    own interfaces answer its release version. Changing the release changes
    only the latter."""
    import api.routes as routes
    from api import arr_qbittorrent, arr_sabnzbd_protocol
    for release in (read_version(), "3.2.1", "9.0.0"):
        monkeypatch.setattr(routes, "read_version", lambda release=release: release)
        assert (await sab.client.get("/api/version")).json() == {"version": release}
        assert (await call(sab, "version")).json() == {"version": arr_sabnzbd.SABNZBD_VERSION}
        bearer = {"Authorization": f"Bearer {sab.key}"}
        assert (await sab.client.get("/api/v2/app/version", headers=bearer)).text == arr_qbittorrent.APP_VERSION
    # The values themselves, so a requalification is a visible test change.
    assert (arr_sabnzbd.SABNZBD_VERSION, arr_qbittorrent.APP_VERSION, arr_qbittorrent.WEBAPI_VERSION) == (
        "5.1.3", "v5.2.0", "2.15.1")
    # Neither dialect reads the release version at all.
    for module in (arr_sabnzbd, arr_sabnzbd_protocol, arr_qbittorrent):
        assert "read_version" not in Path(module.__file__).read_text()


# ── further SABnzbd coverage, derived only from DownloadPulse's own state ──

@pytest.mark.parametrize("level", ["", "-1", "0", "1", "2", "3"])
async def test_post_processing_levels_are_accepted_and_decided_by_downloadpulse(sab, level):
    """``pp`` is the level a client asks SABnzbd for (ReadMeABook always sends
    3). It is accepted, as ``priority`` is, and not honored: the same job, with
    nothing recorded from it; DownloadPulse's own extraction setting decides."""
    nzo_id = await submitted(sab, pp=level)
    [job] = await jobs()
    assert job["id"] == nzo_id and "pp" not in json.dumps(dict(job))
    assert [slot["nzo_id"] for slot in await queue(sab)] == [nzo_id]


async def test_the_status_modes_state_only_the_completed_folder(sab):
    """``status`` (SABnzbd 3.4+, Mylar3's choice above that version) and
    ``fullstatus`` (Sonarr and Radarr's, for a relative ``complete_dir``):
    ``completedir`` is ``get_config``'s ``complete_dir``; no other figure is
    stated, none being DownloadPulse's."""
    complete_dir = (await call(sab, "get_config")).json()["config"]["misc"]["complete_dir"]
    for mode in ("status", "fullstatus"):
        assert (await call(sab, mode, skip_dashboard="1")).json() == {"status": {"completedir": complete_dir}}
        assert arr_error((await call(sab, mode, key="dp_wrong")).json()) == "API Key Incorrect"


async def test_the_queue_wide_figures_are_the_slots_own(sab, world):
    """SABnzbd's queue-level ``status``, ``mb``, ``mbleft`` and ``timeleft``
    (Mylar3 reads them) are derived from the slots: an unknown size adds
    nothing and an unknown estimate is SABnzbd's unknown form."""
    empty = (await call(sab, "queue")).json()["queue"]
    assert (empty["status"], empty["mb"], empty["mbleft"], empty["timeleft"]) == ("Idle", "0.00", "0.00", "0:00:00")
    await submitted(sab)
    await submitted(sab, data=posting(2), filename="Other.nzb")
    body = (await call(sab, "queue")).json()["queue"]
    slots = arr_queue_accepts({"queue": body})
    # Downloading only while an item is; otherwise SABnzbd's Idle.
    assert body["status"] == ("Downloading" if any(slot["status"] == "Downloading" for slot in slots) else "Idle")
    assert Decimal(body["mb"]) == sum(Decimal(slot["mb"]) for slot in slots)
    assert Decimal(body["mbleft"]) == sum(Decimal(slot["mbleft"]) for slot in slots)
    longest = max(sum(int(part) * unit for part, unit in zip(slot["timeleft"].split(":"), (3600, 60, 1)))
                  for slot in slots)
    hours, minutes, seconds = (int(part) for part in body["timeleft"].split(":"))
    assert hours * 3600 + minutes * 60 + seconds == longest
    await world.engine.pause_all()
    paused = (await call(sab, "queue")).json()["queue"]
    assert (paused["paused"], paused["status"]) == (True, "Paused")


async def test_history_slots_carry_sabnzbds_fields_from_the_delivery(sab, world):
    """``completed`` is when the delivery was committed (Completed only; 0,
    SABnzbd's unknown, otherwise); ``nzb_name`` the uploaded NZB's name;
    ``script`` SABnzbd's "None" (DownloadPulse runs no client script);
    ``stage_log`` empty (no SABnzbd stages run)."""
    nzo_id = await submitted(sab, filename="Comic.001.nzb")
    await complete(world, await transfer_of(nzo_id))
    [slot] = await history(sab)
    assert (slot["status"], slot["nzb_name"], slot["script"], slot["stage_log"]) == ("Completed", "Comic.001.nzb",
                                                                                   "None", [])
    native = (await sab.client.get(f"/api/external/v1/jobs/{nzo_id}",
                                   headers={"Authorization": f"Bearer {sab.key}"})).json()
    committed = native["delivery"]["committed_at"]
    assert committed and slot["completed"] == arr_sabnzbd._unix(committed) > 0


async def test_a_submission_to_sabnzbds_default_category_is_refused(sab, monkeypatch):
    """``*`` is listed, as SABnzbd always lists it, and is no category of
    DownloadPulse's: refused for both submissions, never mapped to one."""
    fetched = _served_nzb(monkeypatch)
    assert (await call(sab, "get_cats")).json()["categories"][0] == "*"
    for response in (await addfile(sab, cat="*"),
                     await call(sab, "addurl", name="https://indexer.example/get/1.nzb", cat="*")):
        assert "DownloadPulse has no default category" in arr_error(response.json())
    assert await jobs() == [] and fetched == []


async def test_mylar3_connects_submits_by_form_and_follows_by_id(sab, world, monkeypatch):
    """Mylar3's sabnzbd.py and its SAB test (fixture mylar3: WS:7421-7507,
    SB:41-339, CDH:134-149), with Completed Download Handling on: keyless
    ``version``; ``get_config`` (whose ``misc.api_key`` is not given: the key
    is never disclosed, so Mylar3's Test reports the key as unconfirmed and
    keeps its own); ``addurl`` POSTed as a form with every field in the body;
    the queue by ``nzo_ids`` and ``category``; history by ``nzo_ids`` (above
    3.2.0) with no ``limit``; ``status`` for ``completedir`` (above 3.4.0);
    and acknowledgement with ``del_files=1``, which deletes nothing."""
    fetched = _served_nzb(monkeypatch, filename="Comic 001 (2026).nzb")
    version = (await sab.client.get(API, params={"mode": "version"})).json()["version"]
    assert tuple(int(part) for part in version.split(".")) >= (3, 4, 0)
    config_body = (await sab.client.get(API, params={"mode": "get_config", "section": "misc", "output": "json",
                                                     "keyword": "api_key", "apikey": sab.key})).json()
    assert "api_key" not in config_body["config"]["misc"] and sab.key not in json.dumps(config_body)
    link = "http://mylar.example:8090/api?apikey=mylar-download-key&cmd=downloadNZB&nzbname=Comic%20001"
    added = (await sab.client.post(API, data={"apikey": sab.key, "mode": "addurl", "name": link,
                                              "cmd": "downloadNZB", "nzbname": "Comic 001 (2026)", "output": "json",
                                              "priority": "0", "cat": "tv"})).json()
    assert added["status"] is True
    nzo_id = "".join(added["nzo_ids"])
    assert fetched == [link]
    waiting = (await sab.client.get(API, params={"mode": "queue", "output": "json", "nzo_ids": nzo_id,
                                                 "category": "tv", "apikey": sab.key})).json()["queue"]
    assert all(key in waiting for key in ("status", "mbleft", "timeleft"))
    assert [slot["nzo_id"] for slot in waiting["slots"]] == [nzo_id]
    await complete(world, await transfer_of(nzo_id))
    [slot] = (await sab.client.get(API, params={"mode": "history", "failed": "0", "output": "json", "apikey": sab.key,
                                                "category": "tv", "nzo_ids": nzo_id})).json()["history"]["slots"]
    assert slot["status"] == "Completed"
    for key in ("script", "storage", "nzb_name", "stage_log", "bytes"):
        assert key in slot
    status = (await sab.client.get(API, params={"mode": "status", "output": "json", "apikey": sab.key})).json()
    assert status["status"]["completedir"] == config_body["config"]["misc"]["complete_dir"]
    deleted = (await sab.client.get(API, params={"mode": "history", "name": "delete", "value": nzo_id,
                                                 "output": "json", "apikey": sab.key, "del_files": "1"})).json()
    assert deleted["status"] is True
    # Mylar3's indexer link carried its own key: never shown back.
    assert "mylar-download-key" not in json.dumps(slot) + json.dumps(waiting)


async def test_readmeabook_connects_syncs_categories_uploads_by_form_and_follows(sab, world):
    """ReadMeABook's sabnzbd.service.ts (fixture readmeabook: sab:180-895):
    the queue and ``version`` test; ``get_config`` with the ``*`` entry its
    category sync requires (an operator-configured category already present,
    so no ``set_config``); ``addfile`` as multipart with an empty query and
    ``apikey``, ``mode``, ``cat``, ``priority``, ``pp=3`` in the body, the NZB
    in ``nzbfile``; queue and history polling (``limit=100``, then
    ``nzo_ids`` with ``limit=20`` and ``archive=1``); acknowledgement."""
    test = (await sab.client.get(API, params={"mode": "queue", "output": "json", "apikey": sab.key})).json()
    assert "error" not in test and test.get("status") is not False
    assert (await sab.client.get(API, params={"mode": "version", "output": "json", "apikey": sab.key})).json()["version"]
    categories = (await sab.client.get(API, params={"mode": "get_config", "output": "json",
                                                    "apikey": sab.key})).json()["config"]["categories"]
    assert "*" in [item["name"] for item in categories] and "tv" in [item["name"] for item in categories]
    added = (await sab.client.post(API, data={"mode": "addfile", "cat": "tv", "priority": "0", "pp": "3",
                                              "output": "json", "apikey": sab.key},
                                   files={"nzbfile": ("Some Audiobook.nzb", NZB, "application/x-nzb")})).json()
    assert added.get("status") is not False and added["nzo_ids"]
    nzo_id = added["nzo_ids"][0]
    [slot] = (await sab.client.get(API, params={"mode": "queue", "output": "json", "apikey": sab.key})).json()[
        "queue"]["slots"]
    assert slot["nzo_id"] == nzo_id and slot["status"] != "Paused"
    for key in ("filename", "cat", "mb", "mbleft", "percentage", "timeleft"):
        assert key in slot
    await complete(world, await transfer_of(nzo_id))
    for params in ({"limit": "100"}, {"nzo_ids": nzo_id, "limit": "20"}, {"nzo_ids": nzo_id, "limit": "20",
                                                                         "archive": "1"}):
        slots = (await sab.client.get(API, params={"mode": "history", "output": "json", "apikey": sab.key,
                                                   **params})).json()["history"]["slots"]
        [done] = [item for item in slots if item["nzo_id"] == nzo_id]
        assert "completed" in done["status"].lower() and done["storage"] and done["category"] == "tv"
    acknowledged = (await sab.client.get(API, params={"mode": "history", "name": "delete", "value": nzo_id,
                                                      "output": "json", "apikey": sab.key})).json()
    assert acknowledged["status"] is True
