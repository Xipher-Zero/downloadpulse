"""WS3 UX-01: a media download's provisional title, projected, never stored.

While a transfer has no artifact filename and its stored name is still
exactly the placeholder its link was given at submission
(``direct_link_filename``), and an integration names the link's site
(``IntegrationPresentation.pending_site``: Media Downloads, from the explicit
yt-dlp extractor that recognizes it), the title is "<site> Download (Name
Pending)" ("Media Download (Name Pending)" for a recognized site with no
curated name). The stored name, filenames and identity never change; a real
name -- a resolved file or a renamed root -- wins; the journal keeps the
name the transfer has. Both projections (the Downloads list and the
repository's records the browser extension reads) agree.
"""
from __future__ import annotations

import pytest

import api.operational_downloads as downloads
import db.database as database
from test_v113_downloads_queue_priority import queue_lab
from transfers.display_name import pending_name, transfer_display_name
from transfers.models import TransferRequest
from transfers.presentation_repository import transfer_display_name_records
from transfers.requests import direct_link_filename

pytestmark = pytest.mark.asyncio

SITES = {
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ": "YouTube",
    "https://youtu.be/dQw4w9WgXcQ": "YouTube",
    "https://vimeo.com/76979871": "Vimeo",
    "https://www.twitch.tv/videos/123456": "Twitch",
    "https://www.dailymotion.com/video/x7tgad0": "Dailymotion",
    "https://x.com/someone/status/123": "X (Twitter)",
    "https://www.tiktok.com/@someone/video/123": "TikTok",
    "https://www.instagram.com/reel/Cabc/": "Instagram",
    "https://www.reddit.com/r/a/comments/abc/x/": "Reddit",
    "https://soundcloud.com/a/b": "SoundCloud",
    "https://www.bilibili.com/video/BV1xx411c7mD": "Bilibili",
}
WATCH = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _title(url, name=None, files=()):
    return transfer_display_name(list(files), root_name=direct_link_filename(url) if name is None else name,
                                 root_source=url)


async def test_each_curated_site_and_the_generic_fallback():
    for url, site in SITES.items():
        assert _title(url) == (f"{site} Download (Name Pending)", {"form": "pending", "site": site}), url
        assert _title(url).pending == {"site": site}
    # Recognized by an explicit extractor, on no curated site: the generic title.
    generic = _title("https://www.ted.com/talks/some_talk")
    assert generic == ("Media Download (Name Pending)", {"form": "pending", "site": None})
    assert generic.pending == {"site": None} and pending_name("", "Media Download") == generic


async def test_a_real_name_always_wins_and_other_links_are_untouched():
    # A resolved file names it; a provider-renamed root (a playlist's title) names it.
    assert _title(WATCH, files=["Never Gonna Give You Up [dQw4w9WgXcQ].webm"]).text.startswith("Never Gonna")
    assert _title(WATCH, name="A Playlist Title") == ("A Playlist Title", None)
    assert _title(WATCH, name="A Playlist Title").pending is None
    # Not media: an ordinary file link, a link no extractor claims, non-HTTP sources.
    assert _title("https://example.com/files/file.zip") == ("file.zip", None)
    assert _title("https://example.com/watch") == ("watch", None)
    assert transfer_display_name([], root_name="watch", root_source="magnet:?xt=urn:btih:" + "a" * 40) == (
        "watch", None)
    assert transfer_display_name([], root_name="watch") == ("watch", None)


async def _list_row(core, transfer_id):
    page = await downloads.list_operational_torrents(status=None, search=None, limit=0, offset=0, order="queue",
                                                     application=core.application)
    return next(item for item in page["items"] if item["id"] == transfer_id)


async def test_both_projections_agree_never_store_it_and_the_journal_keeps_the_real_name(tmp_path, monkeypatch):
    core = await queue_lab(tmp_path, monkeypatch)
    transfer = await core.engine.submit((TransferRequest("https", WATCH, name="watch"),), name="watch",
                                        deduplicate=False)
    # First publication, before any resolution: the title is pending.
    pending = ("YouTube Download (Name Pending)", {"form": "pending", "site": "YouTube"})
    row = await _list_row(core, transfer.id)
    assert (row["display_name"], row["display_name_parts"]) == pending
    # No provider here claims the link: resolving it definitively stops without
    # a title (its root request failed, no retry pending), so the title says
    # the name is unavailable (C04) -- from that durable fact, not any words.
    for _ in range(3):
        await core.engine.tick()
    async with database.get_db() as db:
        root = await db.fetchone("SELECT state, retry_at FROM transfer_requests WHERE transfer_id=? AND parent_id IS NULL",
                                 (transfer.id,))
    assert (root["state"], int(root["retry_at"] or 0)) == ("failed", 0)
    expected = ("YouTube Download (Name Unavailable)", {"form": "unavailable", "site": "YouTube"})
    row = await _list_row(core, transfer.id)
    assert (row["display_name"], row["display_name_parts"]) == expected
    assert tuple((await core.repository.display_name_records((transfer.id,)))[transfer.id]) == expected
    # A genuine Retry restarts reading the title: pending again in both projections.
    await core.repository.retry_requests(transfer.id, reset_budget=True)
    row = await _list_row(core, transfer.id)
    assert (row["display_name"], row["display_name_parts"]) == pending
    assert tuple((await core.repository.display_name_records((transfer.id,)))[transfer.id]) == pending
    for _ in range(3):
        await core.engine.tick()
    async with database.get_db() as db:
        stored = await db.fetchone("SELECT name FROM torrents WHERE id=?", (transfer.id,))
        named = await db.fetchall("SELECT DISTINCT subject_name FROM event_journal WHERE transfer_id=?",
                                  (transfer.id,))
        journal_view = await transfer_display_name_records(db, (transfer.id,), provisional=False)
    assert stored["name"] == "watch"                                   # never persisted
    assert {item["subject_name"] for item in named} == {"watch"}       # the name it has
    assert tuple(journal_view[transfer.id]) == ("watch", None)

    # The provider names it (the one root rename): the title wins everywhere, for good.
    await core.repository.rename(transfer.id, "The Real Title")
    row = await _list_row(core, transfer.id)
    assert (row["display_name"], row["display_name_parts"]) == ("The Real Title", None)
    assert (await core.repository.display_names((transfer.id,)))[transfer.id] == "The Real Title"


async def test_the_extension_job_view_says_the_site_beside_the_english_name():
    """``name`` stays the English title older extensions show; ``name_pending``
    is added only while the title is provisional (a settled job whose title
    never was keeps its stored projection unchanged)."""
    import json
    from types import SimpleNamespace
    from external.service import BROWSER, ExternalClients

    async def view(record):
        async def demand(_):
            return {"transfer_id": 7, "withdrawn_at": 1.0, "withdrawn_by": "external:browser"}

        async def records(_ids):
            return {7: record}

        async def transfer_row(_):
            return {"status": "queued"}

        service = SimpleNamespace(repository=SimpleNamespace(demand=demand, display_name_records=records),
                                  _transfer_row=transfer_row)
        projection = (await ExternalClients._plan(service, {"kind": BROWSER, "demand_id": "d"})).projection

        async def none(*_args):
            return None
        job = {"kind": BROWSER, "id": "j", "revision": 1, "change_seq": 1, "created_at": None, "accepted_at": None,
               "updated_at": None, "display_name": "", "client_reference": None, "source_summary": "{}",
               "projection": json.dumps(projection)}
        async def nothing(*_args):
            return None, None
        return projection, await ExternalClients._view(SimpleNamespace(_acquisition=nothing, _latest_control=none), job)

    projection, shown = await view(pending_name("YouTube", "Media Download"))
    assert (shown["name"], shown["name_pending"]) == ("YouTube Download (Name Pending)", {"site": "YouTube"})
    projection, shown = await view(pending_name(None, "Media Download"))
    assert shown["name_pending"] == {"site": None}
    assert shown["name_unavailable"] is None
    # Resolution definitively stopped (1.0.15): ``name_unavailable`` in its
    # place, ``name`` the English an older extension shows.
    from transfers.display_name import unavailable_name
    projection, shown = await view(unavailable_name("YouTube", "Media Download"))
    assert (shown["name"], shown["name_pending"], shown["name_unavailable"]) == (
        "YouTube Download (Name Unavailable)", None, {"site": "YouTube"})
    projection, shown = await view(transfer_display_name(["The Real Title.webm"]))
    assert "name_pending" not in projection and "name_unavailable" not in projection
    assert (shown["name"], shown["name_pending"], shown["name_unavailable"]) == ("The Real Title.webm", None, None)


async def test_replacement_test_the_pending_wording_is_the_declaring_integrations(monkeypatch):
    # R1-D1 (1.0.12 audit), Rule P4: core composes the provisional title; the
    # words in it come from the integration that declares the site. Replace
    # Media Downloads with another declarer and core's output follows it, with
    # nothing in core naming either.
    from types import SimpleNamespace

    import integrations.catalog as catalog
    from integrations.definition import IntegrationPresentation

    def archive_site(address):
        return ("Example Archive" if "named" in address else "") if "archive.example" in address else None

    other = SimpleNamespace(name="Archive Fetches", presentation=IntegrationPresentation(
        transfer_label="Archive Fetch", pending_site=archive_site))
    unlabelled = SimpleNamespace(name="Vault Fetches", presentation=IntegrationPresentation(
        pending_site=lambda address: "" if "vault.example" in address else None))
    monkeypatch.setattr(catalog, "definitions", (other, unlabelled))

    assert _title("https://archive.example/item/1") == (
        "Archive Fetch (Name Pending)", {"form": "pending", "site": None})
    assert _title("https://archive.example/named/2") == (
        "Example Archive Download (Name Pending)", {"form": "pending", "site": "Example Archive"})
    assert _title("https://vault.example/x") == ("Vault Fetches (Name Pending)", {"form": "pending", "site": None})
    # Media Downloads gone: its links get no provisional title from core.
    assert _title(WATCH) == (direct_link_filename(WATCH), None)

    import inspect
    import transfers.display_name as display_name
    code = inspect.getsource(display_name.pending_name) + inspect.getsource(display_name._declared_pending_site)
    code = "\n".join(line for line in code.splitlines() if not line.strip().startswith(('"', "'", "#"))
                     and '"""' not in line)
    assert "Media" not in code


# ── C03/C04 (1.0.15): one title for one link or a group, pending or definitively unavailable ──

def _roots(*rows):
    """Root request rows as the projections read them: ``(ordinal, id,
    payload, alternative_group, state)``, from ``(url, state[, group])``."""
    from transfers import codec
    return [(index, f"r{index}", codec.dump(TransferRequest("https", row[0], name=direct_link_filename(row[0]))),
             row[2] if len(row) > 2 else None, row[1]) for index, row in enumerate(rows)]


def _grouped(rows, status="queued", name=None):
    from transfers.presentation_repository import submitted_roots
    from transfers.requests import direct_link_collection_name

    submitted = submitted_roots(rows, status)
    root_name = direct_link_collection_name([], list(submitted.members)) if name is None else name
    return transfer_display_name([], root_name=root_name, root_source=submitted)


YT = [f"https://www.youtube.com/watch?v=vid{index}" for index in range(5)]


async def test_a_group_of_unresolved_links_has_the_provisional_title_never_its_placeholder():
    rows = _roots(*((url, "pending") for url in YT))
    title = _grouped(rows)
    # The admission placeholder ("watch + 4 more") is never the title, and a
    # provisional title has no "+ N more": the link count says how many.
    assert tuple(title) == ("YouTube Download (Name Pending)", {"form": "pending", "site": "YouTube"})
    assert "watch" not in title.text and "more" not in title.text
    # Members in submission order whatever order the rows are read in.
    assert tuple(_grouped(list(reversed(rows)))) == tuple(title)
    # Links on different sites name no one site: the integration's own label.
    mixed = _roots((YT[0], "pending"), ("https://vimeo.com/76979871", "pending"))
    assert tuple(_grouped(mixed)) == ("Media Download (Name Pending)", {"form": "pending", "site": None})
    # A row of alternates is one member, said by its first link.
    alternates = _roots((YT[0], "pending", 1), ("https://vimeo.com/76979871", "pending", 1))
    assert tuple(_grouped(alternates)) == ("YouTube Download (Name Pending)", {"form": "pending", "site": "YouTube"})
    # A name anyone gave it (a resolved collection title, an operator's) wins,
    # even one that reads like a placeholder of other links.
    assert _grouped(rows, name="My Playlist").text == "My Playlist"
    assert _grouped(rows, name="watch + 3 more").text == "watch + 3 more"


@pytest.mark.parametrize("states, status, form", [
    (("pending",), "queued", "pending"),                     # not resolved yet
    (("resolving",), "processing", "pending"),
    (("waiting",), "processing", "pending"),                 # an autonomous wait: still outstanding
    (("failed",), "failed", "unavailable"),                  # definitively stopped
    (("failed", "skipped"), "failed", "unavailable"),
    (("failed", "pending"), "processing", "pending"),         # one member still resolving
    (("skipped",), "failed", "pending"),                     # nothing failed: not a resolution failure
    (("pending",), "cancelled", "unavailable"),              # cancelled: nothing will read it
])
async def test_pending_or_unavailable_follows_the_durable_resolution_facts(states, status, form):
    rows = _roots(*((YT[index], state) for index, state in enumerate(states)))
    title = _grouped(rows, status)
    assert title.parts == {"form": form, "site": "YouTube"}
    assert (title.pending, title.unavailable) == (({"site": "YouTube"}, None) if form == "pending"
                                                  else (None, {"site": "YouTube"}))
    assert "—" not in title.text


async def test_a_real_name_is_kept_when_acquisition_later_fails():
    from transfers.presentation_repository import submitted_roots

    stopped = submitted_roots(_roots((WATCH, "failed")), "failed")
    # A file read for it, or a title the provider gave its root: never provisional again.
    assert transfer_display_name(["The Real Title.webm"], root_name="watch", root_source=stopped).text == \
        "The Real Title.webm"
    assert transfer_display_name([], root_name="The Real Title", root_source=stopped).text == "The Real Title"
    # A link no integration names a site for keeps its ordinary fallback.
    plain = submitted_roots(_roots(("https://files.example/archive.zip", "failed")), "failed")
    assert transfer_display_name([], root_name="archive.zip", root_source=plain) == ("archive.zip", None)


async def test_a_submitted_group_is_pending_from_its_admission_answer_in_every_projection(tmp_path, monkeypatch):
    # C03 first publication: Quick Add's five YouTube links are ONE transfer
    # admitted as "watch + 4 more"; its admission answer, the Downloads list,
    # the repository's records (Details, the extension's job) and the stored
    # name each say what they say from the first read.
    core = await queue_lab(tmp_path, monkeypatch)
    answer = await core.application.submit_links(list(YT))
    transfer_id = int(answer["id"])
    pending = ("YouTube Download (Name Pending)", {"form": "pending", "site": "YouTube"})
    assert (answer["display_name"], answer["display_name_parts"]) == pending
    row = await _list_row(core, transfer_id)
    assert (row["display_name"], row["display_name_parts"]) == pending
    assert tuple((await core.repository.display_name_records((transfer_id,)))[transfer_id]) == pending
    async with database.get_db() as db:
        stored = await db.fetchone("SELECT name FROM torrents WHERE id=?", (transfer_id,))
    assert stored["name"] == "watch + 4 more"                         # the placeholder, stored, never shown
