"""Qualification-only request timing (1.0.18 FH-4).

Off unless the process starts with ``DOWNLOADPULSE_QUALIFICATION_TIMING=1``,
which only the Browser Runtime qualification containers set; an installation
never does, and then nothing here is installed (``main.py`` asks
``enabled()`` once, at import).

What it records, so a slow request in a qualification run can be attributed
afterwards from the container log (Browser Runtime 50149545022: ~7 s on
several requests at once, with nothing in the log to say where the time went;
ledger family br-1018-ar-catalog-timeout-under-server-stall):

* per request, three phases on one monotonic clock --
  ``admission``: from the outermost middleware to the innermost one (the
  authentication boundary, mutation admission and the rest of the stack);
  ``execution``: from there to the response's first message (routing and the
  handler); ``response``: from that to the last body message -- plus how many
  requests were in flight when it arrived. Only a request whose total reaches
  the threshold is written.
* a live-update stream (a response that starts as ``text/event-stream``) is
  open for as long as its page is: its lifetime is not latency. It is written
  only when establishing it (admission and execution, up to its response
  start) reaches the threshold -- at that moment, with the same phases -- or
  when it ends abnormally (the application raised; a cancellation or a client
  that went away is its normal end). Once established it no longer counts as
  in flight.
* the event loop's scheduling delay: a sampler asks to wake every
  ``_LOOP_SAMPLE_SECONDS`` and writes each wake-up that came at least
  ``_LOOP_LATE_MS`` late.

What it never records: a query string, a header, a cookie, a body, a client
address. A request is named by its method and its route's template
(``/api/accounts/{account_id}/tokens/{token_id}``); a path no route claims is
written as it is only outside ``/api/`` (the interface's own files) and as
``/api/<unmatched>`` inside it. Both kinds of line stop at a fixed count per
process, saying so once.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import time
from dataclasses import dataclass, field

from core.logging_utils import sanitize_log_value

ENV = "DOWNLOADPULSE_QUALIFICATION_TIMING"
_SLOW_REQUEST_MS = 1000.0
_LOOP_SAMPLE_SECONDS = 0.1
_LOOP_LATE_MS = 250.0
_MAX_LINES = 500
_MAX_NAME = 160

logger = logging.getLogger("downloadpulse.qualification")


def enabled() -> bool:
    return os.environ.get(ENV, "").strip() == "1"


@dataclass
class _Record:
    arrived: float
    in_flight: int
    admitted: float | None = None
    started: float | None = None
    route: str | None = None
    status: int | None = None
    stream: bool = False
    done: dict = field(default_factory=dict)


_current: contextvars.ContextVar[_Record | None] = contextvars.ContextVar("dp_qualification_request", default=None)


class _Budget:
    """A per-process line count for one kind of line."""

    def __init__(self, kind: str):
        self.kind, self.written = kind, 0

    def allow(self) -> bool:
        if self.written < _MAX_LINES:
            self.written += 1
            return True
        if self.written == _MAX_LINES:
            self.written += 1
            logger.warning("qualification timing: %s lines stop here (%d written)", self.kind, _MAX_LINES)
        return False


_requests = _Budget("slow request")
_loop = _Budget("event loop")
_in_flight = 0
_sampler: asyncio.Task | None = None


def _template(scope) -> str | None:
    """The matched route's full template. FastAPI keeps an included router
    nested, so the route's own ``path`` is relative to its ``prefix``
    (``/settings`` for ``/api/settings``); the full one is the effective route
    context's ``path_format``. A route matched directly on the app has it on
    the route itself."""
    context = (scope.get("fastapi") or {}).get("effective_route_context") if isinstance(scope.get("fastapi"), dict) else None
    for holder in (context, scope.get("route")):
        for attribute in ("path_format", "path"):
            value = getattr(holder, attribute, None)
            if isinstance(value, str) and value:
                return value
    return None


def _name(scope, route: str | None) -> str:
    if route:
        name = route
    else:
        path = str(scope.get("path") or "")
        name = "/api/<unmatched>" if path == "/api" or path.startswith("/api/") else path
    return sanitize_log_value(name)[:_MAX_NAME]


_STREAM_TYPE = b"text/event-stream"


def _is_stream(message) -> bool:
    for key, value in message.get("headers") or ():
        if bytes(key).lower() == b"content-type":
            return bytes(value).split(b";", 1)[0].strip().lower() == _STREAM_TYPE
    return False


def _ms(start: float | None, end: float | None) -> str:
    return "-" if start is None or end is None else f"{(end - start) * 1000:.1f}"


async def _sample_loop() -> None:
    loop = asyncio.get_running_loop()
    while True:
        expected = loop.time() + _LOOP_SAMPLE_SECONDS
        await asyncio.sleep(_LOOP_SAMPLE_SECONDS)
        late = (loop.time() - expected) * 1000
        if late >= _LOOP_LATE_MS and _loop.allow():
            logger.warning("qualification timing: event loop woke %.1f ms late (in flight %d)", late, _in_flight)


class OuterTiming:
    """The outermost layer: arrival, response start and end, and the line."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global _in_flight, _sampler
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        loop = asyncio.get_running_loop()
        if _sampler is None or _sampler.done() or _sampler.get_loop() is not loop:
            _sampler = loop.create_task(_sample_loop(), name="dp-qualification-loop-sampler")
        record = _Record(arrived=time.monotonic(), in_flight=_in_flight)
        token = _current.set(record)
        _in_flight += 1
        ended: list[float] = []

        method = sanitize_log_value(str(scope.get("method") or ""))[:16]

        async def timed_send(message):
            global _in_flight
            if message["type"] == "http.response.start":
                record.started = record.started or time.monotonic()
                record.status = message.get("status")
                if _is_stream(message):
                    # Established: from here the stream's lifetime is its page's, not latency.
                    record.stream = True
                    _in_flight -= 1
                    established = (record.started - record.arrived) * 1000
                    if established >= _SLOW_REQUEST_MS and _requests.allow():
                        logger.warning(
                            "qualification timing: slow stream establishment %s %s status=%s establish_ms=%.1f "
                            "admission_ms=%s execution_ms=%s in_flight_at_arrival=%d",
                            method, _name(scope, record.route), record.status, established,
                            _ms(record.arrived, record.admitted), _ms(record.admitted, record.started),
                            record.in_flight)
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                ended.append(time.monotonic())
            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        except Exception as exc:
            if record.stream and _requests.allow():
                logger.warning(
                    "qualification timing: stream ended abnormally %s %s status=%s lifetime_ms=%.1f error=%s",
                    method, _name(scope, record.route), record.status,
                    (time.monotonic() - record.arrived) * 1000, sanitize_log_value(type(exc).__name__)[:80])
            raise
        finally:
            if not record.stream:
                _in_flight -= 1
            _current.reset(token)
            end = ended[0] if ended else time.monotonic()
            total = (end - record.arrived) * 1000
            if not record.stream and total >= _SLOW_REQUEST_MS and _requests.allow():
                logger.warning(
                    "qualification timing: slow request %s %s status=%s total_ms=%.1f admission_ms=%s "
                    "execution_ms=%s response_ms=%s in_flight_at_arrival=%d completed=%s",
                    method, _name(scope, record.route),
                    record.status if record.status is not None else "-", total,
                    _ms(record.arrived, record.admitted), _ms(record.admitted, record.started),
                    _ms(record.started, end if ended else None), record.in_flight, bool(ended))


class InnerTiming:
    """The innermost layer: the request has passed every middleware; the
    route's template is read when its response starts (routing has run)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        record = _current.get() if scope["type"] == "http" else None
        if record is None:
            return await self.app(scope, receive, send)
        record.admitted = time.monotonic()

        async def routed_send(message):
            if message["type"] == "http.response.start" and record.route is None:
                record.route = _template(scope)
                record.started = time.monotonic()
            await send(message)

        await self.app(scope, receive, routed_send)
