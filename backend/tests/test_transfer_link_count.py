"""The link count before a transfer's name (Tyler second pass, D04): how many
independent links the ONE transfer includes, from the core's durable request
and manifest facts -- never a file count, never an alternate source counted
twice. ``link_count`` on each Downloads / Download Activity row:

* each root request (``parent_id`` NULL) is one link;
* roots sharing an ``alternative_group`` are one link (alternate sources of
  the same thing);
* a collection whose manifest the provider declared of independent members
  (a media playlist) counts the members the operator selected; until a
  selection exists it is still the one link submitted;
* a single-root multi-file source (torrent, Metalink, NZB) is one link: its
  files are files, not links. The UI shows the count only from 2.

Real SQLite through the real ``list_operational_torrents`` (no mocked
connection), as test_dashboard_recent_activity_priority.py does.
"""
from __future__ import annotations

import sqlite3

import pytest

from test_dashboard_recent_activity_priority import _application, _seed, activity_db  # noqa: F401
import api.operational_downloads as downloads


def _roots(conn, transfer_id, groups):
    """One root request per entry of ``groups`` (its alternative_group or None)."""
    for ordinal, group in enumerate(groups):
        conn.execute(
            "INSERT INTO transfer_requests(id,transfer_id,parent_id,ordinal,payload,alternative_group) "
            "VALUES(?,?,NULL,?,?,?)",
            (f"r{transfer_id}-{ordinal}", transfer_id, ordinal, "{}", group),
        )


def _manifest(conn, transfer_id, request_id, *, independent, entries, selected=None):
    resource = f"res-{request_id}"
    conn.execute(
        "INSERT INTO provider_resources(id,transfer_id,provider_id,payload,state) VALUES(?,?,?,?,?)",
        (resource, transfer_id, "fixture", "{}", "ready"),
    )
    manifest = f"man-{request_id}"
    conn.execute(
        "INSERT INTO transfer_file_manifests(id,transfer_id,request_id,provider_resource_id,provider_id,"
        "manifest_digest,observed_at,independent_members) VALUES(?,?,?,?,?,?,?,?)",
        (manifest, transfer_id, request_id, resource, "fixture", f"digest-{request_id}", 1.0, int(independent)),
    )
    for ordinal in range(entries):
        conn.execute(
            "INSERT INTO transfer_file_manifest_entries(manifest_id,entry_id,ordinal,name,relative_path,expected_bytes) "
            "VALUES(?,?,?,?,?,?)",
            (manifest, f"e{ordinal}", ordinal, f"member-{ordinal}", f"member-{ordinal}", 1000 + ordinal),
        )
    if selected is not None:
        conn.execute(
            "INSERT INTO transfer_file_selection_intents(request_id,transfer_id,created_at,updated_at) VALUES(?,?,?,?)",
            (request_id, transfer_id, 1.0, 1.0),
        )
        for ordinal in range(selected):
            conn.execute(
                "INSERT INTO transfer_file_selection_intent_entries(request_id,relative_path,expected_bytes) VALUES(?,?,?)",
                (request_id, f"member-{ordinal}", 1000 + ordinal),
            )


@pytest.mark.asyncio
async def test_link_count_counts_independent_links_never_files_or_alternates(activity_db):
    _seed(activity_db, [(tid, "pending", f"2026-01-0{tid}T00:00:00") for tid in range(1, 8)])
    conn = sqlite3.connect(activity_db)
    try:
        _roots(conn, 1, [None] * 5)                       # five submitted links
        _roots(conn, 2, [7, 7, 7, 8, 8])                  # two links, each with alternate sources
        _roots(conn, 3, [None])                           # a playlist, 20 of its 24 members chosen
        _manifest(conn, 3, "r3-0", independent=True, entries=24, selected=20)
        _roots(conn, 4, [None])                           # a playlist with no selection yet
        _manifest(conn, 4, "r4-0", independent=True, entries=24)
        _roots(conn, 5, [None])                           # a torrent / Metalink / NZB of many files
        _manifest(conn, 5, "r5-0", independent=False, entries=12, selected=12)
        _roots(conn, 6, [None])                           # one link and the requests it expanded to
        for ordinal in range(3):
            conn.execute(
                "INSERT INTO transfer_requests(id,transfer_id,parent_id,ordinal,payload) VALUES(?,?,?,?,?)",
                (f"r6-child-{ordinal}", 6, "r6-0", ordinal, "{}"),
            )
        conn.commit()                                     # transfer 7: no request recorded yet
    finally:
        conn.close()

    page = await downloads.list_operational_torrents(
        status=None, search=None, limit=20, offset=0, order=None, application=_application(),
    )
    counts = {item["id"]: item["link_count"] for item in page["items"]}
    assert counts == {1: 5, 2: 2, 3: 20, 4: 1, 5: 1, 6: 1, 7: 0}
