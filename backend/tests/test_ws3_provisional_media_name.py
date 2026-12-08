"""WS3 UX-01: a media download's provisional title, projected, never stored.

While a transfer has no artifact filename and its stored name is still
exactly the placeholder its link was given at submission
(``direct_link_filename``), and an integration names the link's site
(``IntegrationPresentation.pending_site``: Media Downloads, from the explicit
yt-dlp extractor that recognizes it), the title is "<site> Download — Name
Pending" ("Media Download — Name Pending" for a recognized site with no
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
        assert _title(url) == (f"{site} Download — Name Pending", {"form": "pending", "site": site}), url
        assert _title(url).pending == {"site": site}
    # Recognized by an explicit extractor, on no curated site: the generic title.
    generic = _title("https://www.ted.com/talks/some_talk")
    assert generic == ("Media Download — Name Pending", {"form": "pending", "site": None})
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
    # No provider here claims the link: resolution fails without a title (a
    # failed or retried media read keeps the provisional title the same way).
    transfer = await core.engine.submit((TransferRequest("https", WATCH, name="watch"),), name="watch",
                                        deduplicate=False)
    for _ in range(3):
        await core.engine.tick()
    expected = ("YouTube Download — Name Pending", {"form": "pending", "site": "YouTube"})
    row = await _list_row(core, transfer.id)
    assert (row["display_name"], row["display_name_parts"]) == expected
    assert tuple((await core.repository.display_name_records((transfer.id,)))[transfer.id]) == expected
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
    assert (shown["name"], shown["name_pending"]) == ("YouTube Download — Name Pending", {"site": "YouTube"})
    projection, shown = await view(pending_name(None, "Media Download"))
    assert shown["name_pending"] == {"site": None}
    projection, shown = await view(transfer_display_name(["The Real Title.webm"]))
    assert "name_pending" not in projection and (shown["name"], shown["name_pending"]) == ("The Real Title.webm", None)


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
        "Archive Fetch — Name Pending", {"form": "pending", "site": None})
    assert _title("https://archive.example/named/2") == (
        "Example Archive Download — Name Pending", {"form": "pending", "site": "Example Archive"})
    assert _title("https://vault.example/x") == ("Vault Fetches — Name Pending", {"form": "pending", "site": None})
    # Media Downloads gone: its links get no provisional title from core.
    assert _title(WATCH) == (direct_link_filename(WATCH), None)

    import inspect
    import transfers.display_name as display_name
    code = inspect.getsource(display_name.pending_name) + inspect.getsource(display_name._declared_pending_site)
    code = "\n".join(line for line in code.splitlines() if not line.strip().startswith(('"', "'", "#"))
                     and '"""' not in line)
    assert "Media" not in code
