"""Canonical HTTP route ownership contract (ARCH-001).

GET /api/torrents and GET /api/events are each declared by exactly one owner:
``api.operational_downloads``. ``api.routes`` no longer declares superseded
variants, and ``main`` performs no startup-time surgery on a router's ``.routes``
list to make ownership come out right. These tests fail closed if either the
legacy declaration or the route-list mutation is reintroduced, and they cover
the externally visible behavior of both collections.
"""
from transfers import downloads_read_model
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.routing import APIRoute

import api.operational_downloads as downloads
import api.routes as legacy_routes
import main as backend_main


# Relative path (as declared on the owning APIRouter) -> the sole endpoint that
# may serve it. operational_downloads is included with prefix="/api".
_CANONICAL_COLLECTIONS = {
    "/torrents": downloads.list_operational_torrents,
    "/events": downloads.list_activity_events,
}

# Same (method, path) registered by two handlers on purpose: the pending-aware
# OIDC callback is tried before the session-issuing one. Ordered registration,
# not route-list surgery, and explicitly out of scope for ARCH-001.
_KNOWN_DUAL_REGISTRATIONS = {("GET", "/auth/oidc/callback")}


def _all_api_routes():
    """Every APIRoute the assembled app serves.

    FastAPI 0.141 keeps an included router as a nested ``_IncludedRouter`` whose
    ``original_router.routes`` hold the real ``APIRoute`` objects (paths relative
    to the ``include_router`` prefix), rather than flattening them onto
    ``app.router.routes``.
    """
    routes = []
    for entry in backend_main.app.routes:
        if isinstance(entry, APIRoute):
            routes.append(entry)
        original = getattr(entry, "original_router", None)
        if original is not None:
            routes.extend(r for r in original.routes if isinstance(r, APIRoute))
    return routes


def _served_api_routes():
    """(served path, APIRoute) for every APIRoute: an included router's route
    is served beneath its ``include_router`` prefix (``/settings`` of the
    generic router is ``/api/settings``), an application route at its own path."""
    served = []
    for entry in backend_main.app.routes:
        if isinstance(entry, APIRoute):
            served.append((entry.path, entry))
        original = getattr(entry, "original_router", None)
        if original is not None:
            prefix = entry.include_context.prefix
            served.extend((prefix + r.path, r) for r in original.routes if isinstance(r, APIRoute))
    return served


def test_no_unexpected_duplicate_handler_for_any_method_and_path():
    seen: dict[tuple[str, str], list[str]] = {}
    for path, route in _served_api_routes():
        for method in route.methods or ():
            if method in {"HEAD", "OPTIONS"}:
                continue
            seen.setdefault((method, path), []).append(
                f"{route.endpoint.__module__}.{route.endpoint.__qualname__}"
            )

    duplicates = {
        key: names
        for key, names in seen.items()
        if len(names) > 1 and key not in _KNOWN_DUAL_REGISTRATIONS
    }
    assert duplicates == {}, f"multiple handlers registered for {duplicates}"


def test_operational_downloads_is_sole_owner_of_migrated_collections():
    for path, expected_endpoint in _CANONICAL_COLLECTIONS.items():
        matches = [
            route
            for route in _all_api_routes()
            if route.path == path and "GET" in (route.methods or set())
        ]
        assert len(matches) == 1, f"{path} should have exactly one GET handler"
        assert matches[0].endpoint is expected_endpoint


def test_legacy_router_no_longer_declares_migrated_collections():
    offending = [
        route
        for route in legacy_routes.router.routes
        if getattr(route, "path", None) in {"/torrents", "/events"}
        and "GET" in (getattr(route, "methods", set()) or set())
    ]
    assert offending == []

    owned = [
        route
        for route in downloads.router.routes
        if getattr(route, "path", None) in {"/torrents", "/events"}
        and "GET" in (getattr(route, "methods", set()) or set())
    ]
    assert sorted(r.path for r in owned) == ["/events", "/torrents"]


def test_shell_page_addresses_have_one_owner_and_shadow_nothing():
    """Each interface page's address (``main.SHELL_SURFACE_PATHS``) is served
    by ``main.application_shell`` alone, as exact paths: no path parameter or
    catch-all, nothing under ``/api`` or ``/auth``, and the static mount stays
    the last route."""
    served = _served_api_routes()
    shell = [(path, route) for path, route in served if route.endpoint is backend_main.application_shell]
    assert sorted(path for path, _route in shell) == sorted(backend_main.SHELL_SURFACE_PATHS)
    for path, route in shell:
        assert route.methods == {"GET", "HEAD"} and "{" not in path
        assert not path.startswith(("/api", "/auth", "/login")) and not route.include_in_schema
    surfaces = set(backend_main.SHELL_SURFACE_PATHS)
    others = [path for path, route in served
              if path in surfaces and route.endpoint is not backend_main.application_shell]
    assert others == []
    assert backend_main.app.routes[-1].name == "static"


def test_main_does_not_mutate_router_route_lists_at_startup():
    main_source = Path(backend_main.__file__).read_text(encoding="utf-8")
    assert "router.routes[:]" not in main_source
    downloads_source = Path(downloads.__file__).read_text(encoding="utf-8")
    assert "routes[:]" not in downloads_source
    assert "legacy_router" not in downloads_source


def test_openapi_exposes_one_operation_per_migrated_collection_path():
    paths = backend_main.app.openapi()["paths"]

    assert set(paths["/api/torrents"]) == {"get"}
    assert paths["/api/torrents"]["get"]["operationId"].startswith(
        "list_operational_torrents"
    )

    assert set(paths["/api/events"]) == {"get"}
    assert paths["/api/events"]["get"]["operationId"].startswith("list_activity_events")


# ── Behavioral: GET /api/torrents collection listing ──────────────────────────


class _FakeDb:
    def __init__(self, rows):
        self.rows = list(rows)
        self.calls = []

    async def fetchall(self, query, params=()):
        self.calls.append(("fetchall", query, list(params)))
        return list(self.rows)

    async def fetchone(self, query, params=()):
        self.calls.append(("fetchone", query, list(params)))
        return {"cnt": len(self.rows)}

    async def create_function(self, name, arity, function):
        self.calls.append(("create_function", name, arity))

    async def execute(self, query, params=()):
        self.calls.append(("execute", query, list(params)))


@asynccontextmanager
async def _fake_db(db):
    yield db


def _torrent_row(transfer_id):
    return {
        "id": transfer_id,
        "hash": f"hash-{transfer_id}",
        "name": f"Transfer {transfer_id}",
        "status": "completed",
        "size_bytes": 1024,
        "progress": 100.0,
        "source": "https://example.invalid/file",
        "label": "",
        "error_message": None,
        "extraction_status": "not_required",
        "extraction_error": None,
        "created_at": "2026-09-08T12:00:00Z",
        "updated_at": "2026-09-08T12:00:00Z",
        "completed_at": "2026-09-08T12:00:00Z",
        "source_failure_count": 0,
        "current_provider_id": "alldebrid",
        "delivering_provider_id": "alldebrid",
        "provider_provenance_status": "recorded",
    }


async def _list_torrents(monkeypatch, linked=(), **kwargs):
    db = _FakeDb([_torrent_row(1)])
    monkeypatch.setattr(downloads, "get_db", lambda: _fake_db(db))
    monkeypatch.setattr(downloads_read_model, "get_db", lambda: _fake_db(db))   # the page is read in core
    # The original-resource matches are the index owner's (proven on a real
    # database in test_unified_search_contract); here, only how they enter.
    async def resource_matches(_db, needle):
        db.calls.append(("resource_matches", needle, []))
        return set(linked)
    monkeypatch.setattr(downloads_read_model, "_resource_matches_on", resource_matches)
    application = SimpleNamespace(repository=object(), definitions=[])
    result = await downloads.list_operational_torrents(application=application, **kwargs)
    return db, result


@pytest.mark.asyncio
async def test_torrents_default_view_excludes_deleted_and_consolidated(monkeypatch):
    db, _ = await _list_torrents(monkeypatch, status=None, search=None, limit=0, offset=0)
    projection_sql = db.calls[0][1]
    assert "t.status NOT IN ('deleted', 'consolidated')" in projection_sql


@pytest.mark.asyncio
async def test_torrents_explicit_status_filters_by_parameter(monkeypatch):
    db, _ = await _list_torrents(
        monkeypatch, status="downloading", search=None, limit=0, offset=0
    )
    projection_sql, params = db.calls[0][1], db.calls[0][2]
    assert "t.status = ?" in projection_sql
    assert "downloading" in params
    assert "NOT IN ('deleted', 'consolidated')" not in projection_sql


@pytest.mark.asyncio
async def test_torrents_search_is_one_parameterized_plan_predicate(monkeypatch):
    db, _ = await _list_torrents(
        monkeypatch, status=None, search="Ex%_ample 580", limit=0, offset=0
    )
    # The root requests' complete safe original resources are answered by
    # the index owner, once, with the folded text (1.0.15 B01) -- never
    # decoded per row -- and the other fields by the match function.
    assert db.calls[0] == ("resource_matches", "ex%_ample 580", [])
    assert db.calls[1] == ("create_function", downloads_read_model._DOWNLOADS_MATCH, 9)
    assert "json_group_array(r.payload)" not in downloads_read_model._DOWNLOADS_MATCH_SQL
    evaluate_sql, evaluate_params = next((sql, values) for kind, sql, values in db.calls[1:]
                                         if kind == "execute" and sql.startswith("INSERT"))
    # The text is a bound, folded parameter -- never SQL text, never a LIKE pattern.
    assert "Ex%_ample" not in evaluate_sql and " LIKE ?" not in evaluate_sql
    assert downloads_read_model._DOWNLOADS_MATCH in evaluate_sql and evaluate_params[-1] == "ex%_ample 580"
    # Evaluated once; the page and its total both read that one result.
    reads = [sql for kind, sql, _values in db.calls if kind in ("fetchall", "fetchone")]
    assert len(reads) == 2 and all(f"temp.{downloads_read_model._DOWNLOADS_HITS}" in sql for sql in reads)
    assert not any(downloads_read_model._DOWNLOADS_MATCH in sql for sql in reads)
    # Matching links join as one bound id set beside the match function.
    db, _ = await _list_torrents(monkeypatch, linked={7, 3}, status=None, search="files.example", limit=0, offset=0)
    evaluate_sql, evaluate_params = next((sql, values) for kind, sql, values in db.calls
                                         if kind == "execute" and sql.startswith("INSERT"))
    assert "t.id IN (SELECT value FROM json_each(?))" in evaluate_sql and "[3, 7]" in evaluate_params
    assert "files.example" not in evaluate_sql and evaluate_params[-1] == "files.example"


@pytest.mark.asyncio
async def test_torrents_limit_and_offset_only_applied_when_limit_positive(monkeypatch):
    db, _ = await _list_torrents(monkeypatch, status=None, search=None, limit=0, offset=0)
    assert "LIMIT ? OFFSET ?" not in db.calls[0][1]

    db, _ = await _list_torrents(
        monkeypatch, status=None, search=None, limit=250, offset=25
    )
    assert "LIMIT ? OFFSET ?" in db.calls[0][1]
    assert db.calls[0][2][-2:] == [250, 25]
