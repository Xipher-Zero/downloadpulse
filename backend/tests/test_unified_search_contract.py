"""The one search language (core.search_contract) and its two executors.

The fixture below is a hand-written set of transfers, relations and journal
events; every expected answer is written out by hand from those facts, never
computed by the code under test. Both lists are driven through their real
routes on a real temporary SQLite database with the real FTS5 index.
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException

import api.operational_downloads as routes
from core import search_contract
from db import database, event_journal
from db.event_journal import JournalEvent

SECRET_URL = "https://host.example/file.bin?token=SECRETTOKEN123&sig=abcdef"

# id: (name, status, label, hash, error, request kind, filenames, created_at)
TRANSFERS = {
    1: ("Ubuntu 24.04 Desktop", "completed", "linux", "a" * 40, None, "magnet",
        ["ubuntu-24.04-desktop-amd64.iso"], "2026-10-01 10:00:00"),
    2: ("1fichier.com - abcd + 23 more", "downloading", "100% legit", "hash-two", None, "https",
        ["Example.Release.part01.rar", "Example.Release.part02.rar"], "2026-10-01 10:00:00"),
    3: ("movie.mkv", "error", "file_name", "hash-three", "Provider said: quota exceeded", "https",
        ["movie.mkv"], "2026-10-01 10:00:00"),
    4: ("Other 580 things", "completed", "", "hash-four", None, "https", [], "2026-10-02 10:00:00"),
    5: ("Ubuntu deleted copy", "deleted", "", "deleted:5:fp", None, "https", [], "2026-10-02 10:00:00"),
    6: ("Contributor Alpha", "consolidated", "", "hash-six", None, "https", ["alpha.bin"], "2026-10-02 10:00:00"),
    7: ('He said "hi" it\'s C:\\path [x] (y) a.b/c', "queued", "", "hash-seven", None, "https", [],
        "2026-10-03 10:00:00"),
    8: ("Ünïcode ÄBC", "queued", "", "hash-eight", None, "https", [], "2026-10-03 10:00:00"),
    9: ("secret-file.bin", "queued", "", "hash-nine", None, "https", [], "2026-10-03 10:00:00"),
    10: ("a  b   spaced", "queued", "", "hash-ten", None, "https", [], "2026-10-03 10:00:00"),
    11: ("fileXname 1000 items", "queued", "", "hash-eleven", None, "https", [], "2026-10-03 10:00:00"),
    580: ("zzz", "queued", "", "hash-580", None, "https", [], "2026-10-04 10:00:00"),
}
# Artifact consolidation: transfer 6's file was absorbed into transfer 3's.
# Source hosts of transfer 2's canonical artifacts.
HOSTS = {2: ["1fichier.com", "rapidgator.net"]}


async def _seed() -> None:
    conn = sqlite3.connect(database.DB_PATH)
    try:
        artifact_ids = {}
        for tid, (name, status, label, digest, error, kind, files, created) in TRANSFERS.items():
            conn.execute("INSERT INTO torrents(id,hash,name,status,source,label,error_message,created_at) "
                         "VALUES(?,?,?,?,?,?,?,?)",
                         (tid, digest, name, status, "direct_link", label, error, created))
            url = SECRET_URL if tid == 9 else f"https://files.example/{tid}"
            conn.execute("INSERT INTO transfer_requests(id,transfer_id,parent_id,ordinal,payload) VALUES(?,?,?,?,?)",
                         (f"req-{tid}", tid, None, 0, json.dumps({"kind": kind, "payload": url, "name": name})))
            for index, filename in enumerate(files):
                cur = conn.execute("INSERT INTO download_files(torrent_id,filename,request_id) VALUES(?,?,?)",
                                   (tid, filename, f"req-{tid}" if index == 0 else None))
                if index:
                    conn.execute("INSERT INTO transfer_requests(id,transfer_id,parent_id,ordinal,payload) "
                                 "VALUES(?,?,?,?,?)", (f"req-{tid}-{index}", tid, f"req-{tid}", index,
                                                        json.dumps({"kind": kind, "payload": "x", "name": filename})))
                    conn.execute("UPDATE download_files SET request_id=? WHERE id=?", (f"req-{tid}-{index}", cur.lastrowid))
                artifact_ids.setdefault(tid, []).append(cur.lastrowid)
        for tid, hosts in HOSTS.items():
            for order, host in enumerate(hosts, start=1):
                conn.execute("INSERT INTO canonical_candidate_bindings(canonical_artifact_id,candidate_id,provider_id,"
                             "source_scope,source_key,role,candidate_order) VALUES(?,?,?,?,?,?,?)",
                             (artifact_ids[tid][0], f"c{order}", "general_http", "host", host,
                              "canonical" if order == 1 else "alternate", order))
        conn.execute("INSERT INTO artifact_consolidations(contributing_artifact_id,source_transfer_id,source_request_id,"
                     "canonical_artifact_id) VALUES(?,?,?,?)", (artifact_ids[6][0], 6, "req-6", artifact_ids[3][0]))
        conn.commit()
    finally:
        conn.close()
    async with database.get_db() as db:
        for tid, (name, *_rest) in TRANSFERS.items():
            await event_journal.record(db, JournalEvent(
                "transfer", "transfer.synthetic", "info", f"Added {name}", "transfer", subject_id=tid,
                transfer_id=tid, subject_name=name))
        # A consolidation event names the contributor and its owner.
        await event_journal.record(db, JournalEvent(
            "consolidation", "consolidation.synthetic", "info", "Merged duplicate", "transfer", subject_id=6,
            transfer_id=6, related_transfer_id=3, subject_name="Contributor Alpha"))
        await db.commit()
    while await event_journal.catch_up():
        pass


@pytest_asyncio.fixture
async def search_db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "search.sqlite")
    await database.init_db()
    await _seed()
    return database


class _Repository:
    async def _root_route_facts_by_root(self, _db, _ids):
        return {}

    async def presentation(self, transfer_id):
        return {"id": transfer_id}


_APP = SimpleNamespace(repository=_Repository(), definitions=[], engine=None)


async def _downloads(search, **query):
    query = {"status": None, "limit": 25, "offset": 0, "order": None, **query}
    return await routes.list_operational_torrents(search=search, application=_APP, **query)


async def _events(search, **query):
    query = {"level": None, "category": None, "timeframe": "all", "limit": 100, "before": None,
             "snapshot": None, "after": None, "last": False, "window_start": None, **query}
    return await routes.list_activity_events(search=search, **query)


async def _download_ids(search, **query):
    return sorted(item["id"] for item in (await _downloads(search, **query))["items"])


async def _event_transfer_ids(search):
    return sorted({item["transfer_id"] for item in (await _events(search))["items"]})


# ── the language ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw, mode, text, transfer_id", [
    ("#580", "id", None, 580),
    ("  #580  ", "id", None, 580),
    ("#0580", "id", None, 580),
    ("580", "id_or_text", "580", 580),
    ("0580", "id_or_text", "0580", 580),
    ("58", "id", None, 58),
    ("000", "text", "000", None),
    ("1" * 19, "text", "1" * 19, None),
    ("abc#5", "text", "abc#5", None),
    ("Ubuntu   24", "text", "Ubuntu 24", None),
    ("100%", "text", "100%", None),
    ("x" * 200, "text", "x" * 200, None),
])
def test_language_interprets_ids_and_literal_text(raw, mode, text, transfer_id):
    plan = search_contract.plan(raw)
    assert (plan.mode, plan.text, plan.transfer_id) == (mode, text, transfer_id)


@pytest.mark.parametrize("raw", ["#0", "#", "#abc", "# 580", "#-5", "#+5", "#0x1F", "#١٢", "#" + "1" * 19,
                                 "0", "-5", "ab", "x" * 201, "ab\x00c", "abc\u200b"])
def test_language_rejects_what_it_cannot_answer(raw):
    with pytest.raises(search_contract.InvalidSearch):
        search_contract.plan(raw)


@pytest.mark.parametrize("raw", [None, "", "   \t "])
def test_empty_input_is_no_search(raw):
    assert search_contract.plan(raw) is None


def test_short_number_says_its_text_alternative_was_not_searched():
    meta = search_contract.plan("58").describe()
    assert meta["mode"] == "id" and "3 characters" in meta["notice"]


def test_case_fold_is_the_fts5_engines_own_fold():
    # Every character the engine folds folds the same way outside it, and
    # every character it leaves alone is left alone: compared on the engine.
    fold = search_contract.case_fold()
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE VIRTUAL TABLE f USING fts5(t, tokenize='trigram')")
    samples = "AZÄÖÜÉÑÇİẞΣΑΩДЖᎠᏴϿԨǅǄ"
    for index, char in enumerate(samples, start=1):
        conn.execute("INSERT INTO f(rowid, t) VALUES(?, ?)", (index, f"<{char}>"))
    for index, char in enumerate(samples, start=1):
        for probe in {char, char.lower()}:
            engine = bool(conn.execute("SELECT 1 FROM f WHERE f MATCH ? AND rowid = ?",
                                       (f'"<{probe}>"', index)).fetchone())
            assert engine == (search_contract.fold(f"<{probe}>") == search_contract.fold(f"<{char}>")), (char, probe)
    assert fold[ord("A")] == "a"


# ── the same answers on both lists ──────────────────────────────────────────

# query: (Downloads ids, Activity Log transfer ids), written from the fixture.
SHARED = {
    "Ubuntu 24": ([1], [1]),
    "ubuntu": ([1], [1, 5]),
    "movie.mkv": ([3], [3]),
    "100%": ([2], []),
    "file_name": ([3], []),
    '"hi"': ([7], [7]),
    "it's": ([7], [7]),
    "C:\\path": ([7], [7]),
    "[x] (y)": ([7], [7]),
    "a.b/c": ([7], [7]),
    "ünïcode äbc": ([8], [8]),
    "ÜNÏCODE": ([8], [8]),
    "a b spaced": ([10], [10]),
    "a    b spaced": ([10], [10]),
    "Contributor Alpha": ([3], [6]),
    "#580": ([580], [580]),
    "580": ([4, 580], [4, 580]),
    "#3": ([3], [3, 6]),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("query", list(SHARED))
async def test_both_lists_answer_the_same_language(search_db, query):
    downloads, events = SHARED[query]
    assert await _download_ids(query) == downloads
    assert await _event_transfer_ids(query) == events


@pytest.mark.asyncio
async def test_percent_and_underscore_are_literal(search_db):
    # "100%" is not "100 then anything"; "_" is not any one character.
    assert 11 not in await _download_ids("100%")
    assert 11 not in await _download_ids("file_name")


# ── Downloads fields, identity and visibility ──────────────────────────────


@pytest.mark.asyncio
async def test_downloads_finds_the_name_its_row_displays(search_db):
    shown = {item["id"]: item["display_name"] for item in (await _downloads(None, limit=100))["items"]}
    assert shown[2] == "Example.Release + 2 files"
    for transfer_id in (1, 2, 3, 7, 8):
        assert transfer_id in await _download_ids(shown[transfer_id])
    # A torrent's own name is its displayed name, not its member file's.
    assert await _download_ids("Example.Release + 2") == [2]


@pytest.mark.asyncio
async def test_downloads_fields_and_associations(search_db):
    assert await _download_ids("linux") == [1]                    # label
    assert await _download_ids("quota exceeded") == [3]           # current error message
    assert await _download_ids("hash-three") == [3]               # hash as displayed
    assert await _download_ids("rapidgator") == [2]               # an alternate source host
    assert await _download_ids("1fichier.com") == [2]             # root name and host: one result
    assert await _download_ids("part02.rar") == [2]               # a member file name
    assert await _download_ids("alpha.bin") == []                 # a consolidated contributor's file is not this one's


@pytest.mark.asyncio
async def test_downloads_never_matches_hidden_or_secret_material(search_db):
    # The query a link was submitted with (its token, its signature), the
    # whole raw restricted link pasted, and internal channel words never match.
    for secret in ("SECRETTOKEN123", "token=", "sig=abc", SECRET_URL, "file.bin?token", "direct_link"):
        assert await _download_ids(secret) == [], secret
    payload = await _downloads("secret-file")
    assert [item["id"] for item in payload["items"]] == [9]
    assert "SECRETTOKEN" not in json.dumps(payload)


@pytest.mark.asyncio
async def test_downloads_matches_the_complete_safe_original_resource(search_db):
    # E02: the link as Details says it in full -- scheme, host, path, never
    # its query -- whole or in part. Transfer 9's safe resource is
    # "https://host.example/file.bin?…"; every other https row's is
    # "https://files.example/<id>"; a magnet's (1) has no address.
    assert await _download_ids("host.example/file") == [9]
    assert await _download_ids("https://host.example/file.bin") == [9]
    assert await _download_ids("files.example") == [2, 3, 4, 7, 8, 10, 11, 580]
    assert await _download_ids("files.example/3") == [3]
    assert await _download_ids("https://files.example/580") == [580]
    # A removed or consolidated transfer stays out of the list as before.
    # (Removed 5's link is also the start of 580's, which alone matches.)
    assert await _download_ids("files.example/5") == [580] and await _download_ids("files.example/6") == []
    payload = await _downloads("host.example")
    assert [item["id"] for item in payload["items"]] == [9] and "SECRETTOKEN" not in json.dumps(payload)


async def _add_transfer(tid, status, links, *, name="Added later", filenames=()):
    """One more transfer, its root requests ``links`` (submission order)."""
    conn = sqlite3.connect(database.DB_PATH)
    try:
        conn.execute("INSERT INTO torrents(id,hash,name,status,source,created_at) VALUES(?,?,?,?,?,?)",
                     (tid, f"hash-{tid}", name, status, "direct_link", "2026-10-05 10:00:00"))
        for ordinal, link in enumerate(links):
            conn.execute("INSERT INTO transfer_requests(id,transfer_id,parent_id,ordinal,payload) VALUES(?,?,?,?,?)",
                         (f"req-{tid}-root{ordinal}", tid, None, ordinal,
                          json.dumps({"kind": "https", "payload": link, "name": name})))
        for filename in filenames:
            conn.execute("INSERT INTO download_files(torrent_id,filename,request_id) VALUES(?,?,?)",
                         (tid, filename, f"req-{tid}-root0"))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_downloads_matches_every_link_of_a_group_and_never_its_credentials(search_db):
    await _add_transfer(20, "queued", ["https://group.example/first-member",
                                       "https://user:hunter2@group.example/second-member?sig=ZZTOP"])
    # A group's later link matches as well as its first; its credentials and query never.
    assert await _download_ids("group.example/second-member") == [20]
    assert await _download_ids("first-member") == [20]
    for secret in ("hunter2", "user:hunter2", "ZZTOP", "second-member?sig"):
        assert await _download_ids(secret) == [], secret


@pytest.mark.asyncio
async def test_activity_finds_every_related_event_of_a_transfer_by_its_link(search_db):
    # E02 on the Activity Log: a link finds every event of the transfers it
    # was submitted as -- as subject or related transfer, as #id correlates
    # them -- not only events whose words hold it. Transfer 3's link finds its
    # own event and the consolidation that names it as the related transfer.
    found = await _events("files.example/3")
    assert sorted((item["transfer_id"], item["related_transfer_id"]) for item in found["items"]) == [(3, None), (6, 3)]
    assert found["search"]["status"] == "complete"
    # The other filters still restrict it, before the page.
    narrowed = await _events("files.example/3", category="consolidation")
    assert [(item["transfer_id"], item["related_transfer_id"]) for item in narrowed["items"]] == [(6, 3)]
    # The grouped view places the same transfers.
    grouped = await _events("files.example/3", view="grouped")
    assert sorted(item["transfer_id"] for item in grouped["items"]) == [3, 6]
    # Only the safe representation: no credential, token or raw restricted link.
    for secret in ("SECRETTOKEN123", "token=", SECRET_URL):
        assert (await _events(secret))["items"] == [], secret
    assert sorted({item["transfer_id"] for item in (await _events("host.example/file"))["items"]}) == [9]


async def _presented(transfer_id):
    rows = {item["id"]: item for item in (await _downloads(None, limit=100))["items"]}
    return rows[transfer_id]["presentation_status"]


@pytest.mark.asyncio
async def test_downloads_matches_the_effective_status_each_row_shows(search_db):
    # D03: the status words the row shows (``status.<state>``, else the
    # owner's label), as a literal case-folded substring, before the page.
    assert await _presented(3) == "failed"
    assert await _download_ids("Failed") == [3]
    assert await _download_ids("fail") == [3]
    assert await _download_ids("Done") == [1, 4]
    assert await _download_ids("Downloading") == [2]
    first = await _downloads("Queued", limit=2, offset=0, order="newest")
    assert first["total"] == 6 and [item["id"] for item in first["items"]] == [580, 11]
    # The list's own status filter still restricts it; hidden rows stay hidden.
    assert await _download_ids("Failed", status="queued") == []
    assert await _download_ids("Deleted") == [] and await _download_ids("Consolidated") == []
    # Ordinary field matches are unchanged beside it.
    assert await _download_ids("quota") == [3]


@pytest.mark.asyncio
async def test_a_raw_error_shown_as_waiting_for_retry_is_not_a_failed_status_match(search_db):
    # Transfer 3's raw lifecycle stays "error", but its file now waits out a
    # retry backoff: the row shows Waiting for retry, so that is its status.
    conn = sqlite3.connect(database.DB_PATH)
    try:
        artifact = conn.execute("SELECT id FROM download_files WHERE torrent_id=3").fetchone()[0]
        conn.execute("INSERT INTO artifact_recovery_state(artifact_id,transfer_id,quiescence_reason) VALUES(?,?,?)",
                     (artifact, 3, "retry_backoff"))
        conn.commit()
    finally:
        conn.close()
    assert await _presented(3) == "waiting_for_retry"
    assert await _download_ids("Failed") == []
    assert await _download_ids("Waiting for retry") == [3]
    assert await _download_ids("retry") == [3]
    assert await _download_ids("quota exceeded") == [3]       # its other fields still match


def _seed_presentation_facts():
    """Every fact the presentation owner classifies from, on fixture rows:
    a pause intent (7), an input challenge (8), a current root resource
    still preparing (10), a pending source failure with a scheduled retry
    (11), and an artifact waiting out a retry backoff (3)."""
    conn = sqlite3.connect(database.DB_PATH)
    try:
        conn.execute("INSERT INTO transfer_pause_intents(torrent_id, paused) VALUES(7, 1)")
        conn.execute("INSERT INTO transfer_input_challenges(transfer_id,challenge_id,generation,reason,origin,"
                     "integration_id,operation_id,methods,created_at,updated_at) "
                     "VALUES(8,'challenge-8',1,'auth_required','provider','general_http','op-8','[]',0,0)")
        conn.execute("UPDATE transfer_requests SET resource=? WHERE id='req-10'", (json.dumps({"id": "res-10"}),))
        conn.execute("INSERT INTO provider_resources(id,transfer_id,provider_id,payload,state,resource_key) "
                     "VALUES('binding-10',10,'general_http','{}','preparing','res-10')")
        conn.execute("UPDATE transfer_requests SET state='pending', error=?, retry_at=? WHERE id='req-11'",
                     (json.dumps({"category": "provider_unavailable"}), 4102444800))
        artifact = conn.execute("SELECT id FROM download_files WHERE torrent_id=3").fetchone()[0]
        conn.execute("INSERT INTO artifact_recovery_state(artifact_id,transfer_id,quiescence_reason) VALUES(?,?,?)",
                     (artifact, 3, "retry_backoff"))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_the_narrow_status_projection_classifies_every_row_exactly_as_the_list_does(search_db):
    # B02: a search by status reads only the facts the presentation owner
    # classifies from (``effective_status_facts``), from the same definition
    # as the list row; the owner then decides exactly as it does for the row.
    from api.operational_downloads import _row_presentation
    from transfers.downloads_read_model import downloads_page, effective_status_facts

    _seed_presentation_facts()
    ids = sorted(TRANSFERS)
    narrow = {row["id"]: row for row in await effective_status_facts(ids)}
    full = {row["id"]: dict(row) for row in (await downloads_page(
        _APP.repository, status=None, plan=None, limit=len(ids), offset=0, order=None,
        disabled_provider_ids=frozenset(), routes_judged=False, ids=ids))["rows"]}
    assert sorted(narrow) == sorted(full) == ids
    for tid in ids:
        assert _row_presentation(narrow[tid], frozenset()) == _row_presentation(full[tid], frozenset()), tid
    states = {tid: _row_presentation(narrow[tid], frozenset())["presentation_status"] for tid in ids}
    assert {states[3], states[7], states[8], states[10]} >= {"waiting_for_retry", "paused"}
    assert len({states[3], states[7], states[8], states[10], states[11], states[1]}) >= 5
    # Narrow: no queue ranking, naming, route, candidate or list enrichment.
    assert set(narrow[3]) == {"id", "status", "_current_root_resource_state", "_artifact_presentation_facts",
                              "_input_challenge", "_paused_intent", "_presentation_failure"}
    assert await effective_status_facts([]) == [] and await effective_status_facts([999999]) == []


@pytest.mark.asyncio
async def test_status_search_composes_with_text_filters_and_pages_over_every_classified_row(search_db):
    _seed_presentation_facts()
    assert await _presented(7) == "paused"
    assert await _download_ids("Paused") == [7]
    assert await _download_ids("Waiting for retry") == [3]
    assert await _download_ids("Paused", status="queued") == [7]
    assert await _download_ids("Paused", status="completed") == []
    first = await _downloads("Queued", limit=1, offset=0, order="newest")
    rest = await _downloads("Queued", limit=25, offset=1, order="newest")
    assert first["total"] == rest["total"] == 1 + len(rest["items"])
    assert 7 not in {item["id"] for item in first["items"] + rest["items"]}


@pytest.mark.asyncio
async def test_status_words_are_the_readers_language(search_db, monkeypatch):
    from services import account_appearance

    monkeypatch.setattr(account_appearance, "default_locale", lambda settings=None: {"locale": "de"})
    # The row shows "Fehlgeschlagen" in German: that is what matches, and the
    # English word it does not show no longer does. Words only, never state.
    assert await _download_ids("Fehlgeschlagen") == [3]
    assert await _download_ids("Failed") == []
    assert await _download_ids("quota") == [3]


@pytest.mark.asyncio
async def test_activity_shows_the_safe_link_beneath_a_changed_name_only_where_it_is_that_link(search_db):
    # E07: a media link's events read "watch" until its title is known; the
    # first event recording the new name carries its one submitted link.
    await _add_transfer(30, "downloading", ["https://media.example/v/clip-30"], name="watch")
    await _add_transfer(31, "downloading", ["https://media.example/v/a", "https://media.example/v/b"], name="watch")
    await _add_transfer(32, "downloading", ["https://user:pw@media.example/v/c?sig=SIG32"], name="watch")
    async with database.get_db() as db:
        for tid in (30, 31, 32):
            for message, name in (("Route started", "watch"), ("Route resolved", "watch"),
                                  ("Download started", f"Real Title {tid}"), ("Progress", f"Real Title {tid}")):
                await event_journal.record(db, JournalEvent("transfer", "transfer.synthetic", "info", message,
                                                            "transfer", subject_id=tid, transfer_id=tid,
                                                            subject_name=name))
        await db.commit()
    for tid, expected in ((30, "https://media.example/v/clip-30"), (31, None),
                          (32, "https://media.example/v/c?…")):
        events = (await _events(f"#{tid}"))["items"]
        shown = {item["message"]: item["original_resource"] for item in events}
        # Only the event whose recorded name changed; a group's says none.
        assert shown == {"Route started": None, "Route resolved": None, "Download started": expected,
                         "Progress": None}, tid


@pytest.mark.asyncio
async def test_a_resolved_name_is_one_renamed_event_carrying_its_link_and_nothing_else_renames(search_db):
    # T-3 (operator, 2026-12-12): the provider's authoritative name, once it
    # changes what the lists show, is its own Activity event ("Transfer
    # renamed"), recorded with the name it became and the one link beneath it.
    from transfers.repository import TransferRepository

    repository = TransferRepository()
    await _add_transfer(40, "downloading", ["https://media.example/v/clip-40"], name="watch")
    await _add_transfer(41, "downloading", ["https://media.example/v/a", "https://media.example/v/b"], name="watch")
    await _add_transfer(42, "downloading", ["https://media.example/v/clip-42"], name="watch",
                        filenames=("clip-42.mkv",))
    async with database.get_db() as db:
        for tid in (40, 41, 42):
            await event_journal.record(db, JournalEvent("transfer", "transfer.synthetic", "info", "Route started",
                                                        "transfer", subject_id=tid, transfer_id=tid))
        await db.commit()
    for tid in (40, 41, 42):
        await repository.rename(tid, f"Real Title {tid}")
        await repository.rename(tid, f"Real Title {tid}")       # every later observation: no second event
    for tid, expected in ((40, "https://media.example/v/clip-40"), (41, None)):
        events = (await _events(f"#{tid}"))["items"]
        renamed = [item for item in events if item["message"] == "Transfer renamed"]
        assert len(renamed) == 1, tid
        assert renamed[0]["name"] == f"Real Title {tid}" and renamed[0]["original_resource"] == expected
    # Its file already names it in the lists: the stored name changes, what is shown does not, no event.
    assert not [item for item in (await _events("#42"))["items"] if item["message"] == "Transfer renamed"]
    payload = json.dumps(await _events("#32"))
    assert "SIG32" not in payload and "pw@" not in payload
    # The fixture's events never changed a name: none says a link.
    assert all(item["original_resource"] is None for item in (await _events("#3"))["items"])


@pytest.mark.asyncio
async def test_a_converging_duplicate_submission_never_changes_the_attributed_link(search_db):
    # B04 lineage: a transfer's roots are written once, at the admission that
    # creates it; a later submission converging on it adds a demand only, so
    # the link its events attribute is the first submission's for every event.
    from transfers.downloads_read_model import single_root_original_resources
    from transfers.models import TransferRequest
    from transfers.repository import TransferRepository

    repository = TransferRepository()
    first, created = await repository.admit(
        (TransferRequest("https", "https://media.example/v/first", "watch", fingerprint="fp-b04"),), name="watch")
    again, recreated = await repository.admit(
        (TransferRequest("https", "https://mirror.example/v/other", "watch", fingerprint="fp-b04"),), name="watch")
    assert created is True and recreated is False and again.id == first.id
    async with database.get_db() as db:
        assert await single_root_original_resources(db, {first.id}) == {first.id: "https://media.example/v/first"}
        rows = await db.fetchall("SELECT payload FROM transfer_requests WHERE transfer_id=?", (first.id,))
    assert len(rows) == 1 and "mirror.example" not in rows[0]["payload"]


@pytest.mark.asyncio
async def test_the_database_reset_clears_the_journal_with_the_links_so_a_reused_id_inherits_no_provenance(search_db):
    # B04 lineage: the reset reuses transfer ids, and clears every journal row
    # in the same transaction, so no earlier event is ever read beneath a
    # later transfer's link.
    from services.db_maintenance import wipe_database

    await _add_transfer(30, "downloading", ["https://media.example/v/before"], name="watch")
    async with database.get_db() as db:
        for name in ("watch", "Real Title"):
            await event_journal.record(db, JournalEvent("transfer", "transfer.synthetic", "info", "Named",
                                                        "transfer", subject_id=30, transfer_id=30, subject_name=name))
        await db.commit()
    assert [item["original_resource"] for item in (await _events("#30"))["items"]] == \
        ["https://media.example/v/before", None]
    from db import resource_search
    await resource_search.catch_up()
    assert "https://media.example/v/before" in await _indexed_urls()
    await wipe_database(verified_quiesced=True)
    async with database.get_db() as db:
        # The reset records its own occurrence afterwards; none of the old ones survives.
        assert (await db.fetchone("SELECT COUNT(*) AS n FROM event_journal WHERE transfer_id IS NOT NULL "
                                  "OR related_transfer_id IS NOT NULL"))["n"] == 0
        assert (await db.fetchone("SELECT COUNT(*) AS n FROM transfer_requests"))["n"] == 0
    assert await _indexed_urls() == []
    await _add_transfer(30, "downloading", ["https://media.example/v/after"], name="Real Title")
    assert (await _events("#30"))["items"] == []


async def _indexed_urls():
    from db import resource_search
    conn = sqlite3.connect(database.DB_PATH)
    try:
        return sorted(row[0] for row in conn.execute(f"SELECT url FROM {resource_search.FTS_TABLE}"))
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_the_original_resource_index_holds_only_safe_root_addresses_and_answers_completely(search_db):
    # B01: the derived index holds each ROOT request's canonical safe
    # address, folded; members, magnets and every raw component stay out.
    from db import resource_search
    from transfers.downloads_read_model import original_resource_matches

    before = await original_resource_matches("files.example/1")      # the unindexed tail, read directly
    assert await resource_search.catch_up() > 0
    urls = await _indexed_urls()
    assert "https://host.example/file.bin?…" in urls
    assert not [url for url in urls if "secrettoken" in url or "sig=" in url or url.endswith("/x")]
    assert "https://files.example/1" not in urls                     # transfer 1 is a magnet request
    assert await original_resource_matches("files.example/1") == before == [10, 11]
    # Added after the watermark: found before the next catch-up, then indexed.
    await _add_transfer(40, "queued", ["https://later.example/v/new?sig=LATER40"])
    assert await original_resource_matches("later.example/v/new") == [40]
    await resource_search.catch_up()
    assert "https://later.example/v/new?…" in await _indexed_urls()
    assert await original_resource_matches("later.example/v/new") == [40]
    for hidden in ("LATER40", "sig=", SECRET_URL, "SECRETTOKEN123"):
        assert await original_resource_matches(hidden) == []
    assert await resource_search.verify_index() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer, transfer_id", [("activity", 42), ("downloads", 43)])
async def test_a_catch_up_committing_between_the_indexed_matches_and_the_unindexed_tail_omits_nothing(
        search_db, monkeypatch, consumer, transfer_id):
    # B01: the real catch-up owner commits, on its own connection, after the
    # reader has read the indexed matches and before it reads the unindexed
    # tail -- moving the matching request from the tail into the index. One
    # read boundary over the contract, the matches, the watermark and the tail
    # still finds it, for both search consumers (the Activity search's reader
    # and the Downloads list route, both through the one shared reader).
    from db import resource_search
    from transfers.downloads_read_model import original_resource_matches

    while await resource_search.catch_up():          # everything so far indexed
        pass
    await _add_transfer(transfer_id, "queued", [f"https://race.example/{consumer}/file.bin"])
    real_tail, moved = resource_search.unindexed_roots, []

    async def tail_after_a_concurrent_catch_up(db):
        if not moved:
            moved.append(await resource_search.catch_up())
        return await real_tail(db)

    monkeypatch.setattr(resource_search, "unindexed_roots", tail_after_a_concurrent_catch_up)
    if consumer == "activity":
        found = await original_resource_matches(f"race.example/{consumer}")
    else:
        found = await _download_ids(f"race.example/{consumer}")
    assert moved and moved[0] > 0                         # the interleaving really happened
    assert f"https://race.example/{consumer}/file.bin" in await _indexed_urls()
    assert found == [transfer_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["activity", "downloads"])
async def test_an_index_that_fails_a_read_answers_from_every_root_and_resets_outside_the_read(
        search_db, monkeypatch, consumer):
    # B01 fallback: an index read fault inside the read boundary answers from
    # the full read, completely; the Activity search drops the index for a
    # rebuild only once no read transaction is held, and the Downloads search
    # leaves the rebuild to the scheduler's integrity check.
    from db import resource_search
    from transfers.downloads_read_model import original_resource_matches

    search = (lambda text: original_resource_matches(text)) if consumer == "activity" else _download_ids
    await resource_search.catch_up()
    expected = await search("files.example/1")
    assert expected
    held, resets, real_reset = [], [], resource_search.reset_index

    async def failing_read(db, _needle):
        held.append(db)
        raise sqlite3.DatabaseError("synthetic index fault")

    async def reset(db=None):
        try:
            open_read = held[-1].in_transaction
        except (ValueError, AttributeError):          # its connection is already closed
            open_read = False
        resets.append((db, open_read))
        await real_reset(db)

    monkeypatch.setattr(resource_search, "indexed_matches", failing_read)
    monkeypatch.setattr(resource_search, "reset_index", reset)
    assert await search("files.example/1") == expected
    assert held
    if consumer == "activity":
        assert resets == [(None, False)]                  # its own connection, no read held
        conn = sqlite3.connect(database.DB_PATH)
        try:
            assert conn.execute(f"SELECT indexed_through FROM {resource_search.INDEX_TABLE}").fetchone() == (0,)
        finally:
            conn.close()
    else:
        assert resets == []                               # the scheduler's integrity check rebuilds


@pytest.mark.asyncio
async def test_a_changed_sanitizer_contract_rebuilds_the_index_without_any_schema_change(search_db):
    from db import resource_search
    from transfers.downloads_read_model import original_resource_matches

    await resource_search.catch_up()
    conn = sqlite3.connect(database.DB_PATH)
    try:
        schema = conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
        conn.execute(f"UPDATE {resource_search.INDEX_TABLE} SET contract=contract-1")
        conn.execute(f"INSERT INTO {resource_search.FTS_TABLE}(rowid,url,transfer_id) VALUES(99999,'stale.example/x',1)")
        conn.commit()
    finally:
        conn.close()
    # Stale rows are never answered from ...
    assert await original_resource_matches("stale.example") == []
    # ... and the next catch-up rebuilds under the running contract.
    await resource_search.catch_up()
    assert "stale.example/x" not in await _indexed_urls()
    assert await original_resource_matches("host.example/file") == [9]
    conn = sqlite3.connect(database.DB_PATH)
    try:
        assert conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall() == schema
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_a_declared_video_id_is_found_by_every_search_and_no_redacted_component_is(search_db):
    # B03: Details, Downloads search, Activity search and event provenance
    # read the one canonical safe representation, now with the video id.
    from db import resource_search

    await _add_transfer(41, "queued", ["https://www.youtube.com/watch?v=Fixture_0-a&t=77&si=TRACK41"], name="watch")
    async with database.get_db() as db:
        for name in ("watch", "Fixture Title"):
            await event_journal.record(db, JournalEvent("transfer", "transfer.synthetic", "info", "Named",
                                                        "transfer", subject_id=41, transfer_id=41, subject_name=name))
        await db.commit()
    for indexed in (False, True):
        if indexed:
            await resource_search.catch_up()
        assert await _download_ids("Fixture_0-a") == [41]
        assert await _event_transfer_ids("Fixture_0-a") == [41]
        for hidden in ("TRACK41", "t=77", "si="):
            assert await _download_ids(hidden) == [] and await _event_transfer_ids(hidden) == []
    shown = [item["original_resource"] for item in (await _events("#41"))["items"]]
    assert shown == ["https://www.youtube.com/watch?v=Fixture_0-a&…", None]


@pytest.mark.asyncio
async def test_downloads_visibility_rules_hold_under_search(search_db):
    assert await _download_ids("Ubuntu deleted") == []
    assert await _download_ids("#5") == []
    assert await _download_ids("#6") == []
    assert await _download_ids("#6", status="consolidated") == [6]


@pytest.mark.asyncio
async def test_downloads_filters_before_paginating_with_an_exact_total(search_db):
    first = await _downloads("hash", limit=2, offset=0, order="newest")
    second = await _downloads("hash", limit=2, offset=2, order="newest")
    # Visible transfers whose displayed hash contains "hash": 2,3,4,7,8,9,10,11,580.
    assert first["total"] == second["total"] == 9
    # Newest first, equal timestamps broken by the higher id.
    assert [item["id"] for item in first["items"]] == [580, 11]
    assert [item["id"] for item in second["items"]] == [10, 9]
    assert first["search"] == {"query": "hash", "mode": "text", "transfer_id": None, "status": "complete",
                               "pending": 0, "finality": "exact", "notice": None}


@pytest.mark.asyncio
async def test_unsearched_lists_report_no_search(search_db):
    assert (await _downloads(None))["search"]["mode"] == "none"
    assert (await _events(None))["search"]["mode"] == "none"


# ── invalid input is the same on both lists ────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["ab", "#abc", "#0", "x" * 201, "#" + "9" * 19])
async def test_invalid_query_is_the_same_400_on_both_lists(search_db, query):
    details = []
    for call in (_downloads, _events):
        with pytest.raises(HTTPException) as caught:
            await call(query)
        assert caught.value.status_code == 400
        details.append(caught.value.detail)
    assert details[0] == details[1] and details[0]["code"] == "invalid_query"


# ── Activity Log history ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_history_of_a_removed_transfer_stays_searchable_by_id(search_db):
    events = (await _events("#5"))["items"]
    assert [event["transfer_id"] for event in events] == [5]
    assert events[0]["transfer_available"] is False


@pytest.mark.asyncio
async def test_related_transfer_id_finds_the_consolidation_event(search_db):
    related = [event for event in (await _events("#3"))["items"] if event["transfer_id"] == 6]
    assert related and related[0]["related_transfer_id"] == 3


@pytest.mark.asyncio
async def test_hash_id_is_not_also_searched_as_text(search_db):
    async with database.get_db() as db:
        await event_journal.record(db, JournalEvent("transfer", "transfer.synthetic", "info",
                                                    "mentions #580 in text", "synthetic", subject_id=1))
        await db.commit()
    while await event_journal.catch_up():
        pass
    assert await _event_transfer_ids("#580") == [580]


@pytest.mark.asyncio
async def test_activity_reports_index_lag_as_incomplete_with_unproven_finality(search_db):
    async with database.get_db() as db:
        for index in range(event_journal.INDEX_BATCH + 5):
            await event_journal.record(db, JournalEvent("transfer", "transfer.synthetic", "info",
                                                        f"Lagging needle {index}", "synthetic", subject_id=index))
        await db.commit()
    meta = (await _events("needle"))["search"]
    assert meta["status"] == "index_incomplete" and meta["finality"] == "unproven" and meta["pending"] > 0
    while await event_journal.catch_up():
        pass
    meta = (await _events("needle"))["search"]
    assert meta["status"] == "complete" and meta["finality"] == "bounded" and meta["pending"] == 0
