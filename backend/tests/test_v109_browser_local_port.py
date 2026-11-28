"""1.0.9 (AUDIT-1.0.9 R1-1): on the desktop application, the browser protocol
(``/api/browser/v1/``) is reached only through Local Port, and the identity
proof is answered only for the address Local Port listens on now.

Another program at an address the extension knows -- Local Port taken before
the application started, a port given up by a change, ``[::1]`` where the
application doesn't listen -- could otherwise pass what the extension sends
on to the backend's internal port, pass the identity proof with it, and read
the browser token, the person's sign-ins and every address sent on the way.

A real desktop backend, started as the supervisor starts it (its internal port
given as DOWNLOADPULSE_DESKTOP_PORT, Local Port in its settings), over real
sockets: nothing patched.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.ports import free_port
from test_browser_pairing import Person, _expected_proof, extension, pair
from test_v114_desktop_control import PASSWORD, Backend


@pytest.mark.asyncio
async def test_the_desktop_answers_the_browser_protocol_only_through_local_port(tmp_path):
    local_port = free_port()
    backend = Backend(tmp_path, config_extra={"desktop_local_port": local_port})
    backend.env = {**backend.env, "DOWNLOADPULSE_DESKTOP_PORT": str(backend.port)}
    await backend.start()
    try:
        assert await backend.ready()
        window = SimpleNamespace(base=f"http://127.0.0.1:{backend.port}")      # the internal port
        local = SimpleNamespace(base=f"http://127.0.0.1:{local_port}")         # Local Port
        owner = await Person.sign_in(window, "owner", PASSWORD)
        try:
            # Paired through Local Port, as the extension does: every step answers there.
            token, token_id = await pair(local, owner, "Brave on Linux")
            origin = f"http://127.0.0.1:{local_port}"
            ask = {"token_id": token_id, "nonce": "n0nce-AAAAAAAAAAAAAAAAAAAA", "origin": origin}
            status, body = await extension(local, "POST", "/api/browser/v1/identity", json=ask)
            assert status == 200 and body["proof"] == _expected_proof(token, ask["nonce"], origin), body
            # By its other loopback name, on the same port: the same address.
            status, _ = await extension(local, "POST", "/api/browser/v1/identity",
                                        json={**ask, "origin": f"http://localhost:{local_port}"})
            assert status == 200
            assert (await extension(local, "GET", "/api/browser/v1/session", token))[0] == 200

            # Reached at the internal port -- what a program relaying from an address Local Port
            # doesn't hold would reach -- the browser protocol isn't there at all, token or not.
            for method, path, kwargs in (
                    ("POST", "/api/browser/v1/identity", {"json": ask}),
                    ("POST", "/api/browser/v1/pairings", {"json": {"client_name": "Relay"}}),
                    ("POST", "/api/browser/v1/pairings/poll", {"json": {"device_code": "x" * 40}}),
                    ("GET", "/api/browser/v1/session", {"token": token}),
                    ("GET", "/api/browser/v1/jobs", {"token": token})):
                status, refused = await extension(window, method, path, **kwargs)
                assert status == 404 and refused == {"detail": "Not Found"}, (path, status, refused)

            # Through Local Port, an identity proof for any address but Local Port's own, now, is refused
            # as for an unknown token: a port given up by a change, another host, HTTPS, a path.
            for elsewhere in (f"http://127.0.0.1:{free_port()}", f"https://127.0.0.1:{local_port}",
                              "http://192.168.1.20:8095", f"http://[::1]:{local_port}", "https://dp.example.com"):
                status, refused = await extension(local, "POST", "/api/browser/v1/identity",
                                                  json={**ask, "origin": elsewhere})
                assert status in {404, 422} and "proof" not in refused, (elsewhere, status, refused)
            # The person's own pages are untouched: the window still reads its connected browsers.
            status, browsers = await owner.call("GET", "/api/account/browsers")
            assert status == 200 and [item["id"] for item in browsers["browsers"]] == [token_id], browsers
        finally:
            await owner.close()
    finally:
        await backend.stop()
