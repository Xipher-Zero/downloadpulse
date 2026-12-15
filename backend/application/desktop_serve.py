"""The desktop backend's server: uvicorn on the window's listening socket, which
the supervisor bound and keeps (AUDIT-1.0.16 AC-01 P2, F-2).

The supervisor binds the window's loopback port itself, before the backend
starts, and holds its own copy of that listening socket until the run ends.
The backend inherits it (``DOWNLOADPULSE_DESKTOP_SOCKET``: a descriptor on
POSIX, the socket handle on Windows) and serves it. So from the first moment
the window could load anything to the run's end, no other program can bind
that port: not before the backend starts, not while it starts, not if it ends
-- a window whose backend is gone waits on a socket nobody answers, never on
another listener.

Run by path (``supervisor.backend_argv``), never as ``-m``: the interpreter is
isolated (``-I``), so this puts the backend's own directory first on the path,
as uvicorn's ``--app-dir`` did.
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
from pathlib import Path

ENVIRONMENT = "DOWNLOADPULSE_DESKTOP_SOCKET"


def inherited_socket() -> socket.socket:
    """The listening socket the supervisor bound, taken from the environment
    (and the variable removed, so no later child is told of it)."""
    value = os.environ.pop(ENVIRONMENT, "")
    if not value.isdigit():
        raise SystemExit("the desktop backend needs the window's listening socket")
    sock = socket.socket(fileno=int(value))
    if sock.family != socket.AF_INET or sock.type != socket.SOCK_STREAM:
        raise SystemExit("the desktop backend's inherited socket is not a TCP listener")
    sock.set_inheritable(False)
    return sock


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="desktop_serve")
    parser.add_argument("--timeout-graceful-shutdown", type=int, required=True)
    parser.add_argument("--no-proxy-headers", action="store_true", required=True)
    parser.add_argument("--no-access-log", action="store_true")
    args = parser.parse_args(argv)
    backend = Path(__file__).resolve().parent.parent
    # The script's own directory is never a module root: only the backend's is.
    sys.path[:] = [str(backend)] + [entry for entry in sys.path[1:] if entry != str(backend)]
    import uvicorn

    sock = inherited_socket()
    host, port = sock.getsockname()[:2]
    config = uvicorn.Config("main:app", host=host, port=port, workers=1, proxy_headers=False,
                            access_log=not args.no_access_log,
                            timeout_graceful_shutdown=args.timeout_graceful_shutdown)
    try:
        uvicorn.Server(config).run(sockets=[sock])
    except KeyboardInterrupt:
        # uvicorn re-raises the signal that ended it once its shutdown has run;
        # as ``uvicorn.run`` does, that is a clean end, not a failure.
        pass


if __name__ == "__main__":
    main()
