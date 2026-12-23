"""Qualification-only request timing (core.request_timing, 1.0.18 FH-4).

A small app arranged like ``main.py`` -- the inner layer registered first, an
admission middleware, the outer layer registered last -- shows that a slow
request is written with its time split where it was spent, that a request is
named by its route's template and nothing it carried, that a late event-loop
wake-up is written, and that both kinds of line stop at their count. The
checks on ``main.py`` and the Browser Runtime workflow show that it is wired
only behind the switch, and only the qualification containers set it.
"""
import ast
import asyncio
import logging
import time
from pathlib import Path

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse, StreamingResponse

from core import request_timing

ROOT = Path(__file__).resolve().parents[2]
SECRET = "s3cr3t-token-value"


@pytest.fixture
def timing(monkeypatch, caplog):
    monkeypatch.setattr(request_timing, "_SLOW_REQUEST_MS", 150.0)
    monkeypatch.setattr(request_timing, "_LOOP_LATE_MS", 150.0)
    monkeypatch.setattr(request_timing, "_requests", request_timing._Budget("slow request"))
    monkeypatch.setattr(request_timing, "_loop", request_timing._Budget("event loop"))
    monkeypatch.setattr(request_timing, "_in_flight", 0)
    monkeypatch.setattr(request_timing, "_sampler", None)
    caplog.set_level(logging.WARNING, logger="downloadpulse.qualification")
    yield caplog
    sampler = request_timing._sampler
    if sampler is not None:
        sampler.cancel()


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(request_timing.InnerTiming)

    @app.middleware("http")
    async def admission(request, call_next):
        if request.url.path == "/api/denied":
            return JSONResponse({"detail": "no"}, status_code=401)
        if request.url.path.startswith("/api/slow-admission"):
            await asyncio.sleep(0.3)
        return await call_next(request)

    app.add_middleware(request_timing.OuterTiming)

    # As in main.py: the API routers are included under the "/api" prefix (FastAPI
    # keeps them nested, so a route's own path is relative), and an auth router
    # without one, whose relative path is the same.
    api = APIRouter()

    @api.get("/items/{item_id}")
    async def item(item_id: str, delay: float = 0.0):
        await asyncio.sleep(delay)
        return {"id": item_id}

    auth = APIRouter()

    @auth.get("/items/{item_id}")
    async def auth_item(item_id: str, delay: float = 0.0):
        await asyncio.sleep(delay)
        return {"id": item_id}


    @app.get("/api/slow-admission")
    async def slow_admission():
        return {}

    @api.get("/stream")
    async def stream(life: float = 0.4, setup: float = 0.0, fail: int = 0):
        # A live-update stream like /api/events/stream: slow (or quick) to establish,
        # then open for ``life`` seconds, or raising after its first event.
        await asyncio.sleep(setup)

        async def events():
            yield "event: hello\ndata: {}\n\n"
            if fail:
                raise RuntimeError(f"stream broke {SECRET}")
            await asyncio.sleep(life)
            yield "event: bye\ndata: {}\n\n"

        return StreamingResponse(events(), media_type="text/event-stream; charset=utf-8")

    app.include_router(api, prefix="/api")
    app.include_router(auth)

    @app.get("/api/block")
    async def block():
        time.sleep(0.5)  # holds the event loop on purpose
        return {}

    return app


def _lines(caplog, kind):
    return [r.getMessage() for r in caplog.records if kind in r.getMessage()]


def _field(line, name):
    return line.split(f" {name}=", 1)[1].split(" ", 1)[0]


@pytest.mark.asyncio
async def test_slow_execution_is_named_by_route_template_and_split_by_phase(timing):
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get(f"/api/items/{SECRET}", params={"delay": 0.3, "token": SECRET},
                                 headers={"Authorization": f"Bearer {SECRET}"})).status_code == 200
        assert (await client.get("/api/items/quick")).status_code == 200  # under the threshold: no line
    lines = _lines(timing, "slow request")
    assert len(lines) == 1
    line = lines[0]
    assert "GET /api/items/{item_id} status=200" in line
    assert SECRET not in line and "token" not in line and "Bearer" not in line
    assert float(_field(line, "execution_ms")) >= 250
    assert float(_field(line, "admission_ms")) < 100
    assert _field(line, "completed") == "True"


@pytest.mark.asyncio
async def test_an_included_routers_prefix_is_part_of_the_name(timing, monkeypatch):
    monkeypatch.setattr(request_timing, "_SLOW_REQUEST_MS", 0.0)
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get(f"/api/items/{SECRET}")).status_code == 200
        assert (await client.get(f"/items/{SECRET}")).status_code == 200
    prefixed, bare = _lines(timing, "slow request")
    assert "GET /api/items/{item_id} status=200" in prefixed
    assert "GET /items/{item_id} status=200" in bare
    assert SECRET not in prefixed + bare


@pytest.mark.asyncio
async def test_slow_admission_is_attributed_to_admission(timing):
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/slow-admission")).status_code == 200
    (line,) = _lines(timing, "slow request")
    assert "GET /api/slow-admission status=200" in line
    assert float(_field(line, "admission_ms")) >= 250
    assert float(_field(line, "execution_ms")) < 100


@pytest.mark.asyncio
async def test_request_refused_before_the_inner_layer_has_no_admission_or_execution(timing, monkeypatch):
    monkeypatch.setattr(request_timing, "_SLOW_REQUEST_MS", 0.0)
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/denied", params={"key": SECRET})).status_code == 401
        assert (await client.get(f"/api/nothing/{SECRET}")).status_code == 404
    denied, unmatched = _lines(timing, "slow request")
    assert "GET /api/<unmatched> status=401" in denied
    assert _field(denied, "admission_ms") == "-" and _field(denied, "execution_ms") == "-"
    assert "GET /api/<unmatched> status=404" in unmatched
    assert SECRET not in denied + unmatched


@pytest.mark.asyncio
async def test_a_streams_lifetime_is_not_latency_but_a_delayed_request_beside_it_still_is(timing):
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async def delayed():
            await asyncio.sleep(0.05)  # the stream is established first
            return await client.get("/api/items/slow", params={"delay": 0.3})

        stream, slow = await asyncio.gather(client.get("/api/stream", params={"life": 0.6}), delayed())
        assert stream.status_code == 200 and "event: bye" in stream.text and slow.status_code == 200
    assert request_timing._in_flight == 0
    (line,) = _lines(timing, "qualification timing: slow")  # only the genuinely delayed request
    assert "slow request GET /api/items/{item_id} status=200" in line
    assert float(_field(line, "execution_ms")) >= 250
    # The open stream does not count as in flight once established.
    assert _field(line, "in_flight_at_arrival") == "0"
    assert not _lines(timing, "/api/stream")


@pytest.mark.asyncio
async def test_a_slow_stream_establishment_and_an_abnormal_stream_end_are_written(timing):
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/stream", params={"setup": 0.3, "life": 0.0})).status_code == 200
        with pytest.raises(RuntimeError):
            await client.get("/api/stream", params={"fail": 1})
    assert request_timing._in_flight == 0
    (established,) = _lines(timing, "slow stream establishment")
    assert "GET /api/stream status=200" in established
    assert float(_field(established, "establish_ms")) >= 250
    assert float(_field(established, "execution_ms")) >= 250 and float(_field(established, "admission_ms")) < 100
    (broken,) = _lines(timing, "stream ended abnormally")
    assert "GET /api/stream status=200" in broken and _field(broken, "error") == "RuntimeError"
    assert SECRET not in established + broken
    assert not _lines(timing, "slow request")


@pytest.mark.asyncio
async def test_in_flight_counts_concurrent_requests_and_returns_to_zero(timing, monkeypatch):
    monkeypatch.setattr(request_timing, "_SLOW_REQUEST_MS", 0.0)
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async def later():
            await asyncio.sleep(0.05)
            return await client.get("/api/items/second")

        await asyncio.gather(client.get("/api/items/first", params={"delay": 0.2}), later())
    assert request_timing._in_flight == 0
    # The second arrived while the first was still running.
    second = next(line for line in _lines(timing, "slow request GET") if float(_field(line, "total_ms")) < 150)
    assert _field(second, "in_flight_at_arrival") == "1"


@pytest.mark.asyncio
async def test_event_loop_delay_is_written(timing):
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.get("/api/items/warm")  # starts the sampler on this loop
        await asyncio.sleep(0.15)  # lets it arm its first wake-up
        await client.get("/api/block")
        await asyncio.sleep(0.15)
    # A starved runner may add its own delays: a late wake-up, a slow first request. Both are true lines.
    loop_lines = _lines(timing, "event loop woke")
    assert loop_lines, timing.text
    assert max(float(line.split("woke ", 1)[1].split(" ms", 1)[0]) for line in loop_lines) >= 300
    (blocked,) = [line for line in _lines(timing, "slow request") if "GET /api/block " in line]
    assert "status=200" in blocked


@pytest.mark.asyncio
async def test_lines_stop_at_their_count_and_say_so_once(timing, monkeypatch):
    monkeypatch.setattr(request_timing, "_SLOW_REQUEST_MS", 0.0)
    monkeypatch.setattr(request_timing, "_MAX_LINES", 2)
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for n in range(5):
            await client.get(f"/api/items/{n}")
    assert len(_lines(timing, "slow request GET")) == 2
    assert len(_lines(timing, "slow request lines stop here")) == 1


def test_switch_is_exactly_one(monkeypatch):
    for value, expected in (("1", True), (" 1 ", True), ("", False), ("0", False), ("true", False)):
        monkeypatch.setenv(request_timing.ENV, value)
        assert request_timing.enabled() is expected
    monkeypatch.delenv(request_timing.ENV)
    assert request_timing.enabled() is False


def test_main_installs_both_layers_only_behind_the_switch_innermost_and_outermost():
    source = (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    registrations = []  # (line, what)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_middleware":
            registrations.append((node.lineno, ast.unparse(node.args[0])))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and ast.unparse(dec.func) == "app.middleware":
                    registrations.append((node.lineno, node.name))
    registrations.sort()
    assert registrations[0][1] == "request_timing.InnerTiming"
    assert registrations[-1][1] == "request_timing.OuterTiming"
    guarded = [
        ast.unparse(call.args[0])
        for node in ast.walk(tree) if isinstance(node, ast.If) and ast.unparse(node.test) == "_QUALIFICATION_TIMING"
        for call in ast.walk(node) if isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "add_middleware"
    ]
    assert sorted(guarded) == ["request_timing.InnerTiming", "request_timing.OuterTiming"]
    assert "_QUALIFICATION_TIMING = request_timing.enabled()" in source


def test_only_the_browser_runtime_containers_set_the_switch():
    holders = sorted(
        str(path.relative_to(ROOT))
        for pattern in ("*.yml", "*.yaml", "Dockerfile", "*.sh", "docker-compose.yml")
        for path in ROOT.rglob(pattern)
        if ".git" not in path.parts and "node_modules" not in path.parts
        and request_timing.ENV in path.read_text(encoding="utf-8", errors="ignore")
    )
    assert holders == [".github/workflows/browser-runtime.yml"]
    workflow = (ROOT / ".github" / "workflows" / "browser-runtime.yml").read_text(encoding="utf-8")
    # The candidate pair start_runtime starts (open + password-auth, also the
    # classifier's fresh pairs) carries it; the contract and Usenet containers do not.
    pair = [line for line in workflow.splitlines()
            if "docker run -d" in line and ('"$open_name"' in line or '"$auth_name"' in line)]
    assert len(pair) == 2 and all(f"-e {request_timing.ENV}=1" in line for line in pair)
