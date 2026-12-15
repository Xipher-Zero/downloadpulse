"""The desktop application's external address: Local Port.

The installed desktop application's window talks to its backend on a private
loopback port the supervisor chooses at each launch: the one it had last time
while that is still free, so the window's address and its browser cache stay
the same, else a free one (``desktop/supervisor.py`` ``window_port``). External clients -- the download-client dialects, the
native external API, a browser extension -- need an address that stays put:
this listener, on ``127.0.0.1`` at the installation's Local Port
(``AppSettings.desktop_local_port``, 8095 unless changed).

It is a byte-for-byte relay to the backend's own internal port, so every
request it carries meets exactly the same application: the same middleware,
Host guard, body limits, authentication and streaming. It is not a second
HTTP server (``uvicorn.Server.serve`` would take over the process's signal
handlers), and it listens on loopback only.

A change of Local Port applies at once (``move``): the new port is bound
first, and only once it listens is the port saved and the old one closed, so
a port that is taken changes nothing. Connections already open on the old
port finish on their own. Port taken at launch: the application runs
regardless, and the listener stays down -- the supervisor tells the person
(``state()['listening']`` is false) -- until a save binds one.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
import subprocess
import sys
from contextlib import suppress

logger = logging.getLogger("downloadpulse.desktop_listener")

HOST = "127.0.0.1"
LOWEST, HIGHEST = 1024, 65535
CHUNK = 64 * 1024
# How long a closed relay connection's address still reads as Local Port's.
# The server starts no further pipelined request on a connection once it is
# closing (uvicorn ``on_response_complete``), and it sees this relay's close in
# moments; until then the address must not read as the window's. Meanwhile the
# closing side's TIME_WAIT keeps it from being another connection's.
RELAYED_AFTER_CLOSE_SECONDS = 60.0
INTERNAL_PORT_ENV = "DOWNLOADPULSE_DESKTOP_PORT"


class PortInUse(OSError):
    """The port could not be bound: another program holds it."""


class PortInvalid(ValueError):
    """Not a port a Local Port may be (a whole number 1024-65535)."""


def valid_port(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not LOWEST <= value <= HIGHEST:
        raise PortInvalid(value)
    return value


def bind(port: int) -> socket.socket:
    """A listening loopback socket on ``port``, or ``PortInUse``. On Windows
    exclusively (``SO_EXCLUSIVEADDRUSE``: nothing may share it); elsewhere with
    ``SO_REUSEADDR``, which lets a port this application just released be
    taken again at once but never one another program is listening on."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOST, port))
        sock.listen(128)
        sock.setblocking(False)
    except OSError as exc:
        sock.close()
        raise PortInUse(str(exc)) from None
    return sock


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(CHUNK):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        with suppress(OSError, RuntimeError):
            if writer.can_write_eof():
                writer.write_eof()


class LocalListener:
    """The one Local Port listener of this backend process."""

    def __init__(self) -> None:
        self._server: asyncio.base_events.Server | None = None
        self._port: int | None = None             # the port listened on, while listening
        self._target: int | None = None           # the backend's own internal port
        self._lock = asyncio.Lock()
        self._connections: set[asyncio.StreamWriter] = set()
        # The local address of each connection this relay opened to the
        # backend -- the client address the backend sees for every request it
        # carries (``relays``) -- counted, as one address may be reused.
        self._relayed: dict[tuple[str, int], int] = {}
        self._forgetting: set[asyncio.TimerHandle] = set()   # each pending ``_forget``, until it runs or ``stop``

    def state(self, configured: int) -> dict:
        """``port``: the configured Local Port; ``listening``: whether this
        process listens on it now."""
        return {"port": configured, "listening": self._server is not None and self._port == configured}

    def listening_port(self) -> int | None:
        """The port Local Port listens on now, or ``None`` while it is down."""
        return self._port if self._server is not None else None

    def relays(self, client) -> bool:
        """Whether ``client`` -- the address a request reached the backend
        from -- is one of this relay's own connections to it: the request came
        through Local Port. The kernel chose that address when the relay
        connected; nothing a client sends can name it."""
        return client is not None and (str(client[0]), int(client[1])) in self._relayed

    def _forget(self, relayed: tuple[str, int], handle: list) -> None:
        self._forgetting.discard(handle[0])
        if self._relayed.get(relayed, 0) > 1:
            self._relayed[relayed] -= 1
        else:
            self._relayed.pop(relayed, None)

    async def _relay(self, client_reader, client_writer) -> None:
        self._connections.add(client_writer)
        backend_writer = relayed = None
        try:
            backend_reader, backend_writer = await asyncio.open_connection(HOST, self._target)
            self._connections.add(backend_writer)
            # Recorded before a byte is relayed, so no request it carries is
            # ever seen without it.
            relayed = tuple(backend_writer.get_extra_info("sockname")[:2])
            self._relayed[relayed] = self._relayed.get(relayed, 0) + 1
            await asyncio.gather(_pipe(client_reader, backend_writer), _pipe(backend_reader, client_writer))
        except (ConnectionError, OSError):
            pass
        finally:
            for writer in (client_writer, backend_writer):
                if writer is not None:
                    self._connections.discard(writer)
                    with suppress(OSError, RuntimeError):
                        writer.close()
            if relayed is not None:
                # The backend may still be serving a request this connection
                # carried (a client that pipelined one, then went): the address
                # stays relayed until the connection is closed and a while
                # after (``RELAYED_AFTER_CLOSE_SECONDS``), never forgotten first.
                with suppress(OSError, RuntimeError, ConnectionError):
                    await backend_writer.wait_closed()
                handle: list = []
                handle.append(asyncio.get_running_loop().call_later(
                    RELAYED_AFTER_CLOSE_SECONDS, self._forget, relayed, handle))
                self._forgetting.add(handle[0])

    async def _serve(self, sock: socket.socket) -> asyncio.base_events.Server:
        return await asyncio.start_server(self._relay, sock=sock)

    async def start(self, port: int, target: int) -> bool:
        """Listen at launch; a taken port leaves the listener down (and says
        so in the log), never the application."""
        async with self._lock:
            self._target = target
            try:
                sock = bind(port)
            except PortInUse as exc:
                logger.warning("Local Port %s is in use (%s): external clients cannot reach DownloadPulse "
                               "until it is free or changed", port, exc)
                return False
            self._server, self._port = await self._serve(sock), port
            logger.info("external clients reach DownloadPulse at http://%s:%s", HOST, port)
            return True

    async def move(self, port: int, persist) -> None:
        """Listen on ``port`` instead: bind it, start serving it, ``persist()``
        it (the saved setting), then close the old one. ``PortInUse`` or a
        failed ``persist`` leaves the old port listening and nothing saved.
        The current port again re-binds it only if it is down (a port freed
        since launch)."""
        async with self._lock:
            if self._server is not None and port == self._port:
                await persist()
                return
            sock = bind(port)
            server = await self._serve(sock)
            try:
                await persist()
            except BaseException:
                server.close()
                raise
            old, self._server, self._port = self._server, server, port
            if old is not None:
                old.close()                  # stops accepting; open connections finish on their own
            logger.info("external clients now reach DownloadPulse at http://%s:%s", HOST, port)

    async def stop(self) -> None:
        async with self._lock:
            server, self._server, self._port = self._server, None, None
            for pending in self._forgetting:
                pending.cancel()
            self._forgetting.clear()
            self._relayed.clear()            # no address it carried reads as relayed once it has stopped
            if server is None:
                return
            server.close()
            for writer in list(self._connections):
                with suppress(OSError, RuntimeError):
                    writer.close()
            with suppress(Exception):
                await asyncio.wait_for(server.wait_closed(), 5)


listener = LocalListener()


def configured_port() -> int:
    """The installation's Local Port (``AppSettings.desktop_local_port``); the
    default when the saved value is not a port a Local Port may be."""
    from core.config import AppSettings, get_settings
    try:
        return valid_port(get_settings().desktop_local_port)
    except PortInvalid:
        return AppSettings.model_fields["desktop_local_port"].default


def internal_port() -> int | None:
    """The backend's own port, as its supervisor started it."""
    try:
        return valid_port(int(os.environ.get(INTERNAL_PORT_ENV, "")))
    except (ValueError, PortInvalid):
        return None


def window_request(request) -> bool:
    """Whether a request came to the window's own address -- the private port
    the supervisor loads the window from (``http://127.0.0.1:<port>/``) -- and
    not through Local Port. Decided by the connection it arrived on, never by
    anything its client sent (a ``Host`` header is the client's to write):
    ``request.client`` is the request's peer address (ASGI ``scope["client"]``,
    which the supervisor's uvicorn never rewrites from a forwarding header:
    ``--no-proxy-headers``), and a request Local Port carried arrives from one
    of the relay's own connections (``LocalListener.relays``). The window
    sends no forwarding header, so a request carrying one (``X-Forwarded-For``,
    ``Forwarded``) is never the window's. (A browser pointed at the private
    port by hand would come to it directly too. The port is no secret -- it is
    remembered between launches and on the backend's command line -- and the
    guard never relied on it: it is the connection the request arrived on,
    direct and not through Local Port's relay, from this machine's loopback.)"""
    client = request.client
    return (internal_port() is not None and client is not None and not listener.relays(client)
            and "x-forwarded-for" not in request.headers and "forwarded" not in request.headers)


def _proc_net_address(text: str) -> tuple[str, int]:
    """A ``/proc/net/tcp`` or ``tcp6`` address: ``0100007F:1F90`` (IPv4) or
    ``0000000000000000FFFF00000100007F:1F90`` (IPv4-mapped IPv6), each 32-bit
    word little-endian, as ("127.0.0.1", 8080); any other IPv6 address as its
    compressed text."""
    address, port = text.split(":")
    raw = bytes.fromhex(address)
    words = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))
    if len(words) == 16 and words[:12] == b"\x00" * 10 + b"\xff\xff":
        words = words[12:]
    host = socket.inet_ntoa(words) if len(words) == 4 else socket.inet_ntop(socket.AF_INET6, words)
    return host, int(port, 16)


_ESTABLISHED = "01"


def peer_owner_uid(client: tuple[str, int], server: tuple[str, int],
                   tables: tuple[str, ...] = ("/proc/net/tcp", "/proc/net/tcp6")) -> int | None:
    """Linux: the account that owns the CLIENT's end of a loopback connection to
    this process, as the kernel records it: the one ESTABLISHED socket whose
    local address is the request's client and whose remote address is this
    server (this process's own accepted socket is the reverse row, and is never
    matched). None -- refused by the caller -- unless exactly one such row is
    found in the IPv4 and IPv6 tables together."""
    found: list[int] = []
    for table in tables:
        try:
            with open(table, encoding="ascii") as rows:
                next(rows, None)
                for row in rows:
                    fields = row.split()
                    if len(fields) < 8 or fields[3] != _ESTABLISHED:
                        continue
                    try:
                        local, remote = _proc_net_address(fields[1]), _proc_net_address(fields[2])
                    except (ValueError, OSError):
                        continue
                    if local == (client[0], int(client[1])) and remote == (server[0], int(server[1])):
                        found.append(int(fields[7]))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return None
    return found[0] if len(found) == 1 else None


_LSOF = "/usr/sbin/lsof"


def darwin_peer_is_own_account(client: tuple[str, int], server: tuple[str, int], run=subprocess.run) -> bool:
    """macOS: whether a process of this account holds the CLIENT's end of a
    loopback IPv4 connection to this server. macOS shows every account's
    command lines to every other (``/bin/ps`` is setuid root), so the shell's
    window ticket is readable there as on Linux (release proof S1-M,
    2026-12-15). ``lsof`` is not setuid: run as this account it can inspect
    only this account's processes, and ``-u`` keeps it to them besides. The
    client end must be listed exactly as ``client->server`` (this process's
    own accepted socket is the reverse, and is never matched). Anything else --
    no such socket, another account's, lsof missing, failing or slow -- is
    False, refused by the caller. Asked only for the holder of the outstanding
    window ticket, off the event loop (``api.routes`` desktop_window_session)."""
    try:
        host, port = str(ipaddress.IPv4Address(client[0])), int(client[1])
        want = f"n{host}:{port}->{ipaddress.IPv4Address(server[0])}:{int(server[1])}"
        listed = run([_LSOF, "-a", "-u", str(os.getuid()), "-n", "-P", f"-iTCP@{host}:{port}",
                      "-sTCP:ESTABLISHED", "-F", "pn"], capture_output=True, text=True, timeout=5,
                     check=False, stdin=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"})
    except (ValueError, OSError, subprocess.SubprocessError):
        return False
    return listed.returncode == 0 and want in listed.stdout.splitlines()


def window_session_headers(request) -> bool:
    """``window_session_request`` without the peer's account: the cheap checks,
    made before the ticket is looked at."""
    port = internal_port()
    if port is None or not window_request(request):
        return False
    own = f"127.0.0.1:{port}"
    if request.headers.get("host") != own:
        return False
    origin = request.headers.get("origin")
    if origin is not None and origin != f"http://{own}":
        return False
    return request.headers.get("sec-fetch-site") in (None, "same-origin")


def window_session_request(request) -> bool:
    """The admission a window-session redemption needs beyond the ticket
    (AUDIT-1.0.16 AC-01 P2, review S6): a direct request to the window's own
    address (``window_request``) naming exactly that address as its Host, no
    other Origin than it, no cross-site fetch, and on Linux and macOS
    from this account's own process (``window_peer_is_own_account``). A page the person
    has open elsewhere -- one rebinding a name to 127.0.0.1 -- names another
    Host or Origin, and is refused before any ticket is looked at. The route
    checks the headers, then that the ticket is outstanding, and only then the
    peer, in a thread (macOS runs lsof)."""
    return window_session_headers(request) and window_peer_is_own_account(request)


def window_peer_is_own_account(request) -> bool:
    """Whether the request's connection comes from a process of the account
    this backend runs as (AUDIT-1.0.16 AC-01 P2). Linux and macOS: required --
    another account can read the shell's command line there, ticket included --
    through the kernel's socket table (Linux) or this account's own view of its
    processes' sockets (macOS, ``darwin_peer_is_own_account``). Windows: the
    premise that another non-admin account cannot read the shell's command
    line (shown 2026-12-15; the rest of release proof S1-W is separate); True
    there."""
    if sys.platform == "win32":
        return True
    client, server = request.client, request.scope.get("server")
    if client is None or not server:
        return False
    if sys.platform == "darwin":
        return darwin_peer_is_own_account((client[0], client[1]), (server[0], server[1]))
    return peer_owner_uid((client[0], client[1]), (server[0], server[1])) == os.getuid()


def _guarded() -> bool:
    """Whether this backend is the desktop application's, behind its Local Port:
    a desktop installation its supervisor started on an internal port."""
    from core.config import desktop_installation
    return desktop_installation() and internal_port() is not None


def browser_request(request) -> bool:
    """Whether a request may reach the browser protocol (``/api/browser/v1/``,
    1.0.9, AUDIT-1.0.9 R1-1). On the desktop application only through Local
    Port: the extension reaches this computer's DownloadPulse there, and
    nowhere else. Another program listening at an address the extension
    knows -- Local Port taken before the application started, a port given up
    by a change, ``[::1]`` -- could otherwise pass what it was sent to the
    internal port and read it on the way. Decided by the connection the
    request arrived on (``LocalListener.relays``), never by anything its client
    sent. A server installation has no Local Port: every request may."""
    return not _guarded() or listener.relays(request.client)


def local_port_origin(origin: str) -> bool:
    """Whether ``origin`` -- the address an extension knows this server by --
    names Local Port as it listens now: plain HTTP, a loopback host, that port
    (1.0.9, AUDIT-1.0.9 R1-1). The identity proof is answered only for it, so a
    program relaying from an address Local Port no longer holds (a port given
    up by a change) is never vouched for. A server installation: any origin."""
    if not _guarded():
        return True
    from urllib.parse import urlsplit
    port = listener.listening_port()
    try:
        parts = urlsplit(origin)
        return (port is not None and parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost")
                and parts.port == port and parts.path in ("", "/") and not parts.query and not parts.fragment)
    except ValueError:
        return False
