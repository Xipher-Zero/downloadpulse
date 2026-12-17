"""WS-S1: browser pairing, browser tokens and their fence.

Every live proof drives a real backend in its own process over real HTTP,
with real sign-ins (``/login``), real accounts and real tokens -- nothing in
the server is replaced. The fence itself is also proven over the ONE policy
table (``auth.permissions``), as a pure function of a principal.
"""
from __future__ import annotations

import asyncio
import json

from transfers.request_context import MAX_REFERRER
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import aiohttp
import pytest

from auth.accounts import DEFAULT_INTEGRATION_ID
from auth.models import AuthMechanism, Principal
from auth.permissions import ACTIONS, Capability, permits

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
PASSWORD = "Pairing-proof-0"
FIREFOX = "moz-extension://5b1f0c9e-2d55-4d5e-9b51-6a2f1d0c7e11"
CHROMIUM = "chrome-extension://gefngolnibkiicmimloecpgdmmokmgme"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Server:
    """One real backend on a disposable root: password sign-in, server deployment.
    ``configured=False``: a genuinely new installation (no configuration file,
    no database), its initial setup not yet finished."""

    def __init__(self, root: Path, configured: bool = True):
        self.root, self.port = root, _free_port()
        (root / "config").mkdir(parents=True)
        (root / "data").mkdir()
        (root / "downloads").mkdir()
        if configured:
            (root / "config" / "config.json").write_text(json.dumps({
                "download_folder": str(root / "downloads"), "deployment_type": "server",
                "auth_password_enabled": True, "auth_username": "owner", "auth_password": PASSWORD}))
        env = {key: value for key, value in os.environ.items() if key in {"PATH", "HOME", "LANG", "TMPDIR"}}
        env.update(DB_PATH=str(root / "data" / "downloadpulse.db"), CONFIG_PATH=str(root / "config" / "config.json"),
                   STATIC_DIR=str(ROOT / "frontend" / "static"))
        self.process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "main:app", "--app-dir", str(BACKEND), "--host", "127.0.0.1",
             "--port", str(self.port), "--workers", "1", "--no-access-log"],
            cwd=BACKEND, env=env, stdout=subprocess.DEVNULL, stderr=open(root / "server.log", "wb"))
        self.base = f"http://127.0.0.1:{self.port}"

    def wait_ready(self, timeout: float = 90) -> None:
        import urllib.request

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            assert self.process.poll() is None, (self.root / "server.log").read_text(errors="replace")[-3000:]
            try:
                with urllib.request.urlopen(self.base + "/api/health", timeout=2) as reply:
                    if reply.status == 200:
                        return
            except OSError:
                time.sleep(0.25)
        raise AssertionError("backend never became healthy")

    def stop(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(30)
        except subprocess.TimeoutExpired:
            self.process.kill()


class Person:
    """A signed-in browser session: real login form, real cookies, real CSRF token."""

    def __init__(self, server: Server, http: aiohttp.ClientSession, csrf: str):
        self.server, self.http, self.csrf = server, http, csrf

    @classmethod
    async def sign_in(cls, server: Server, username: str, password: str = PASSWORD) -> "Person":
        http = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
        async with http.get(server.base + "/login") as page:
            form = await page.text()
        csrf_form = re.search(r'name="csrf_token" value="([^"]+)"', form).group(1)
        async with http.post(server.base + "/login", allow_redirects=False,
                             data={"username": username, "password": password, "csrf_token": csrf_form, "next": "/"},
                             headers={"Origin": server.base}) as reply:
            assert reply.status in {302, 303}, (reply.status, await reply.text())
        async with http.get(server.base + "/api/auth/session") as reply:
            session = await reply.json()
        return cls(server, http, session["csrf_token"])

    async def call(self, method: str, path: str, *, csrf: bool = True, **kwargs):
        headers = {"Origin": self.server.base, **kwargs.pop("headers", {})}
        if csrf:
            headers["X-CSRF-Token"] = self.csrf
        async with self.http.request(method, self.server.base + path, headers=headers, **kwargs) as reply:
            return reply.status, await reply.json(content_type=None)

    async def close(self) -> None:
        await self.http.close()


async def anonymous(server: Server, method: str, path: str, **kwargs):
    async with aiohttp.ClientSession() as http:
        async with http.request(method, server.base + path, **kwargs) as reply:
            try:
                body = await reply.json(content_type=None)
            except ValueError:
                body = await reply.text()
            return reply.status, body


async def extension(server: Server, method: str, path: str, token: str | None = None, origin: str = FIREFOX,
                    **kwargs):
    headers = {"Origin": origin, **kwargs.pop("headers", {})}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return await anonymous(server, method, path, headers=headers, **kwargs)


async def pair(server: Server, person: Person, label: str = "Laptop-Firefox") -> tuple[str, str]:
    """The whole flow: start, approve as ``person``, collect. Returns (token, token id)."""
    status, started = await extension(server, "POST", "/api/browser/v1/pairings", json={"client_name": "Firefox on Linux"})
    assert status == 200, started
    status, approved = await person.call("POST", f"/api/account/browser-pairings/{started['user_code']}/approve",
                                         json={"label": label})
    assert status == 200, approved
    status, collected = await extension(server, "POST", "/api/browser/v1/pairings/poll",
                                        json={"device_code": started["device_code"]})
    assert status == 200 and collected["status"] == "approved", collected
    return collected["token"], collected["token_id"]


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """One backend for the module, with an Admin (owner), a User and a ReadOnly person."""
    server = Server(tmp_path_factory.mktemp("browser-pairing"))
    try:
        server.wait_ready()

        async def people():
            owner = await Person.sign_in(server, "owner")
            for username, role in (("una", "user"), ("rhea", "readonly")):
                status, body = await owner.call("POST", "/api/accounts", json={
                    "kind": "local", "role": role, "username": username, "password": PASSWORD,
                    "display_name": username.title()})
                assert status == 200, body
            await owner.close()

        asyncio.run(people())
        yield server
    finally:
        server.stop()


# ── the fence, over the one policy table ────────────────────────────────────

@pytest.mark.parametrize("role", ["admin", "user"])
def test_a_browser_token_holds_the_browser_client_and_nothing_else_whatever_its_role(role):
    browser = Principal(authenticated=True, mechanism=AuthMechanism.API_TOKEN, account_id="a", role=role,
                        credential_id="t", client_id="t", credential_kind="browser")
    admitted = {action for action, capability in ACTIONS.items()
                if capability is not Capability.PUBLIC and permits(browser, capability)}
    assert admitted == {action for action, capability in ACTIONS.items() if capability is Capability.BROWSER_CLIENT}
    assert admitted == {"api.browser_routes.browser_session", "api.browser_routes.disconnect_this_browser",
                        "api.browser_routes.show_application",
                        "api.browser_routes.submit_browser_job",
                        "api.browser_routes.list_browser_jobs", "api.browser_routes.get_browser_job",
                        "api.browser_routes.browser_telemetry", "api.browser_routes.browser_links_intent",
                        "api.browser_routes.withdraw_browser_job", "api.browser_routes.request_browser_control",
                        # A playlist's choice of videos, answered as Select entries does (B3-3).
                        "api.browser_routes.get_browser_job_selection",
                        "api.browser_routes.choose_browser_job_selection",
                        "api.browser_routes.get_browser_job_input", "api.browser_routes.answer_browser_job_input",
                        "api.browser_routes.browser_queue_order", "api.browser_routes.rearrange_browser_queue",
                        # Securing this connection in place, and its sealed requests' nonces (AUDIT-1.0.16 AC-01).
                        "api.browser_routes.browser_trust_start", "api.browser_routes.browser_trust_key",
                        "api.browser_routes.browser_trust_confirm", "api.browser_routes.browser_trust_cancel",
                        "api.browser_routes.browser_trust_nonce"}


@pytest.mark.parametrize("role", ["admin", "user", "readonly", "integration"])
def test_no_role_reaches_the_browser_client_api(role):
    principal = Principal(authenticated=True, account_id="a", role=role)
    assert not permits(principal, Capability.BROWSER_CLIENT)
    assert permits(principal, Capability.BROWSERS_OWN) is (role in {"admin", "user"})


# ── live: pairing ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_browser_pairs_on_approval_and_collects_its_token_exactly_once(world):
    owner = await Person.sign_in(world, "owner")
    try:
        status, started = await extension(world, "POST", "/api/browser/v1/pairings",
                                          json={"client_name": "Firefox on Linux"})
        assert status == 200 and started["protocol"] == "downloadpulse.browser/1"
        assert re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{4}", started["user_code"])
        assert started["verification_path"] == f"/?connect-browser={started['user_code']}"
        poll = {"device_code": started["device_code"]}
        assert (await extension(world, "POST", "/api/browser/v1/pairings/poll", json=poll))[1]["status"] == "pending"

        status, shown = await owner.call("GET", f"/api/account/browser-pairings/{started['user_code'].lower()}",
                                         csrf=False)
        assert status == 200 and shown["client_name"] == "Firefox on Linux"
        assert started["device_code"] not in json.dumps(shown)
        status, approved = await owner.call("POST", f"/api/account/browser-pairings/{started['user_code']}/approve",
                                            json={"label": "Laptop-Firefox"})
        assert status == 200 and approved["browser"]["label"] == "Laptop-Firefox" and "token" not in approved

        await asyncio.sleep(2.1)   # the poll interval (RFC 8628 ``interval``)
        status, collected = await extension(world, "POST", "/api/browser/v1/pairings/poll", json=poll)
        assert collected["status"] == "approved" and collected["token"].startswith("dp_")
        # The poll hands over the token and nothing else secret: the identity proof's key is the
        # token's own digest (1.0.8), so nothing more is issued, and an older extension is unchanged.
        assert set(collected) == {"status", "token", "token_id", "label"}
        assert (await extension(world, "POST", "/api/browser/v1/pairings/poll", json=poll))[1] == {"status": "expired"}

        for origin in (FIREFOX, CHROMIUM):
            status, session = await extension(world, "GET", "/api/browser/v1/session", collected["token"], origin)
            # The token's own account's correspondence (AUDIT-1.0.17 R2-1), as this server's
            # account owner holds it in its own (disposable) database.
            with closing(sqlite3.connect(world.root / "data" / "downloadpulse.db")) as conn:
                (correspondence,) = conn.execute(
                    "SELECT a.correspondence FROM accounts a JOIN account_tokens t ON t.account_id=a.id "
                    "WHERE t.id=?", (collected["token_id"],)).fetchone()
            assert len(correspondence) == 22
            assert status == 200 and session == {
                "protocol": "downloadpulse.browser/1", "token": {"id": collected["token_id"], "label": "Laptop-Firefox"},
                "account": {"display_name": "Administrator", "correspondence": correspondence},
                "capabilities": {"sources": ["links", "magnet", "metalink", "nzb", "nzb_link", "torrent"],
                                 "controls": ["pause", "resume"], "withdraw": True, "estimate": True,
                                 "identity": 1, "submission_intent": 1, "telemetry": 1, "input": 1, "queue_order": 1,
                                 "resource_naming": 1, "account_correspondence": 1,
                                 "cookies": {"max_count": 300, "max_bytes": 32768, "sources": ["links"]},
                                 "referrer": {"max_length": MAX_REFERRER, "sources": ["links"]}},
                "appearance": {"mode": "dark", "dark_palette": "downloadpulse-dark", "light_palette": "downloadpulse-light"}}
        # The person's appearance is its owner's answer: a change there is the extension's next read.
        status, changed = await owner.call("PATCH", "/api/account/appearance",
                                           json={"mode": "light", "light_palette": "nord-light"})
        assert status == 200, changed
        _, session = await extension(world, "GET", "/api/browser/v1/session", collected["token"])
        assert session["appearance"] == {"mode": "light", "dark_palette": "downloadpulse-dark", "light_palette": "nord-light"}
        assert (await owner.call("PATCH", "/api/account/appearance", json={"mode": "dark"}))[0] == 200

        status, events = await owner.call("GET", "/api/events?limit=50", csrf=False)
        assert status == 200, events
        text = json.dumps(events)
        assert "administration.browser_connected" in text
        assert collected["token"] not in text and started["device_code"] not in text
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_a_denied_or_unknown_pairing_issues_nothing(world):
    owner = await Person.sign_in(world, "owner")
    try:
        _, started = await extension(world, "POST", "/api/browser/v1/pairings", json={"client_name": "Chrome"})
        assert (await owner.call("POST", f"/api/account/browser-pairings/{started['user_code']}/deny"))[0] == 200
        status, body = await owner.call("POST", f"/api/account/browser-pairings/{started['user_code']}/approve",
                                        json={"label": "late"})
        assert status == 404 and body["code"] == "browser.pairing.not_found"
        poll = {"device_code": started["device_code"]}
        assert (await extension(world, "POST", "/api/browser/v1/pairings/poll", json=poll))[1] == {"status": "denied"}
        assert (await extension(world, "POST", "/api/browser/v1/pairings/poll",
                                json={"device_code": "never-issued"}))[1] == {"status": "expired"}
        status, body = await owner.call("GET", "/api/account/browser-pairings/AAAA-AAAA", csrf=False)
        assert status == 404 and body["code"] == "browser.pairing.not_found"
        status, body = await extension(world, "POST", "/api/browser/v1/pairings", json={"client_name": "  "})
        assert status == 422 and body["code"] == "browser.pairing.name_required"
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_approving_needs_a_person_who_may_connect_and_their_csrf_token(world):
    owner, rhea = await Person.sign_in(world, "owner"), await Person.sign_in(world, "rhea")
    try:
        token, _ = await pair(world, owner)
        _, started = await extension(world, "POST", "/api/browser/v1/pairings", json={"client_name": "Edge"})
        approve = f"/api/account/browser-pairings/{started['user_code']}/approve"
        assert (await owner.call("POST", approve, csrf=False, json={"label": "x"}))[0] == 403    # no CSRF token
        assert (await rhea.call("POST", approve, json={"label": "x"}))[0] == 403                # ReadOnly
        assert (await extension(world, "POST", approve, token, json={"label": "x"}))[0] == 403   # a browser token
        assert (await anonymous(world, "POST", approve, json={"label": "x"}))[0] == 401
        status, integration = await owner.call("POST", f"/api/accounts/{DEFAULT_INTEGRATION_ID}/tokens",
                                               json={"label": "sonarr"})
        assert status == 200
        assert (await anonymous(world, "POST", approve, json={"label": "x"},
                                headers={"Authorization": f"Bearer {integration['token']}"}))[0] == 403
        assert (await owner.call("GET", f"/api/account/browser-pairings/{started['user_code']}", csrf=False))[0] == 200
    finally:
        await owner.close()
        await rhea.close()


# ── live: the browser token's fence ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_browser_token_on_an_admin_account_reaches_nothing_but_the_browser_api(world):
    owner = await Person.sign_in(world, "owner")
    try:
        token, _ = await pair(world, owner, "Admin's browser")
        for method, path in (("GET", "/api/settings"), ("GET", "/api/accounts"), ("GET", "/api/torrents"),
                             ("GET", "/api/auth/session"), ("GET", "/api/stats"), ("GET", "/api/metrics"),
                             ("GET", "/api/account/browsers"), ("GET", "/api/external/v1/capabilities"),
                             ("POST", "/api/torrents/add-magnet"), ("POST", "/api/processing/pause"),
                             ("GET", "/")):
            status, _ = await extension(world, method, path, token, json={} if method == "POST" else None)
            assert status == 403, (method, path, status)
        # The download-client dialects refuse it exactly as an unknown key.
        status, body = await anonymous(world, "GET", f"/api?mode=queue&output=json&apikey={token}")
        assert body in ({"status": False, "error": "API Key Incorrect"}, {"detail": "Not Found"}), body
        # A session, and an Integration token, never reach the browser API.
        assert (await owner.call("GET", "/api/browser/v1/session", csrf=False))[0] == 403
        _, integration = await owner.call("POST", f"/api/accounts/{DEFAULT_INTEGRATION_ID}/tokens",
                                          json={"label": "radarr"})
        assert (await extension(world, "GET", "/api/browser/v1/session", integration["token"]))[0] == 403
        assert (await owner.call("POST", "/api/browser/v1/application/show"))[0] == 403
        # A server has no window to bring forward: the extension is told to open the page.
        assert await extension(world, "POST", "/api/browser/v1/application/show", token) == (200, {"desktop": False})
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_only_an_extension_origin_is_admitted_and_only_under_the_browser_prefix(world):
    owner = await Person.sign_in(world, "owner")
    try:
        status, body = await extension(world, "POST", "/api/browser/v1/pairings", origin="https://evil.example",
                                       json={"client_name": "x"})
        assert status == 403 and "Forbidden" in str(body)
        # An extension origin outside the browser prefix is refused, even with a valid session.
        async with owner.http.post(world.base + "/api/torrents/add-magnet", json={"magnet": "x"},
                                   headers={"Origin": FIREFOX, "X-CSRF-Token": owner.csrf}) as reply:
            assert reply.status == 403 and "Forbidden origin" in await reply.text()
        assert (await extension(world, "POST", "/api/browser/v1/pairings", origin=CHROMIUM,
                                json={"client_name": "Chrome"}))[0] == 200
    finally:
        await owner.close()


# ── live: who manages which browsers ────────────────────────────────────────

@pytest.mark.asyncio
async def test_people_manage_only_their_own_browsers_and_an_admin_may_disconnect_anyones(world):
    owner, una = await Person.sign_in(world, "owner"), await Person.sign_in(world, "una")
    try:
        una_token, una_id = await pair(world, una, "Una's laptop")
        owner_token, owner_id = await pair(world, owner, "Owner's desktop")
        _, mine = await una.call("GET", "/api/account/browsers", csrf=False)
        assert [item["label"] for item in mine["browsers"]] == ["Una's laptop"]
        assert set(mine["browsers"][0]) == {"id", "label", "created_at", "last_seen_at"}
        # Another person's browser, and an Integration token, are simply not found.
        status, body = await una.call("DELETE", f"/api/account/browsers/{owner_id}")
        assert status == 404 and body["code"] == "account.browser_token_not_found"
        _, integration = await owner.call("POST", f"/api/accounts/{DEFAULT_INTEGRATION_ID}/tokens",
                                          json={"label": "lidarr"})
        assert (await owner.call("DELETE", f"/api/account/browsers/{integration['id']}"))[0] == 404
        assert (await extension(world, "GET", "/api/browser/v1/session", owner_token))[0] == 200

        # An Admin sees every connected browser, with its person, in one list; a User does not.
        status, overview = await owner.call("GET", "/api/browser-tokens", csrf=False)
        assert status == 200
        listed = {(item["label"], item["account_name"]) for item in overview["browsers"]}
        assert {("Una's laptop", "Una"), ("Owner's desktop", "Administrator")} <= listed
        assert all(set(item) == {"id", "label", "account_id", "account_name", "created_at", "last_seen_at"}
                   for item in overview["browsers"])
        assert (await una.call("GET", "/api/browser-tokens", csrf=False))[0] == 403
        # An Admin sees Una's browser among her tokens and disconnects it.
        _, accounts_list = await owner.call("GET", "/api/accounts", csrf=False)
        una_account = next(item for item in accounts_list["accounts"] if item.get("username") == "una")
        _, tokens = await owner.call("GET", f"/api/accounts/{una_account['id']}/tokens", csrf=False)
        assert [(item["id"], item["kind"]) for item in tokens["tokens"]] == [(una_id, "browser")]
        assert (await owner.call("DELETE", f"/api/accounts/{una_account['id']}/tokens/{una_id}"))[0] == 200
        assert (await extension(world, "GET", "/api/browser/v1/session", una_token))[0] == 401

        # Una disconnects her next browser herself.
        una_token, una_id = await pair(world, una, "Una's phone")
        assert (await una.call("DELETE", f"/api/account/browsers/{una_id}"))[0] == 200
        assert (await extension(world, "GET", "/api/browser/v1/session", una_token))[0] == 401
        _, events = await owner.call("GET", "/api/events?limit=100", csrf=False)
        text = json.dumps(events)
        assert "disconnected by an Admin" in text and "disconnected by its owner" in text
    finally:
        await owner.close()
        await una.close()


def test_a_browser_disconnects_itself_and_its_token_stops_at_once(tmp_path):
    """The extension's Disconnect: the token revokes itself; another browser's is untouched.
    Its own backend: the module's shared one has spent its per-peer pairing budget."""
    server = Server(tmp_path)
    try:
        server.wait_ready()

        async def scenario():
            owner = await Person.sign_in(server, "owner")
            try:
                mine, mine_id = await pair(server, owner, "Leaving browser")
                other, _ = await pair(server, owner, "Staying browser")
                status, body = await extension(server, "DELETE", "/api/browser/v1/session", mine)
                assert status == 200 and body == {"ok": True}
                assert (await extension(server, "GET", "/api/browser/v1/session", mine))[0] == 401
                assert (await extension(server, "GET", "/api/browser/v1/session", other))[0] == 200
                _, events = await owner.call("GET", "/api/events?limit=50", csrf=False)
                assert any(item["type"] == "administration.browser_disconnected" and mine_id in (item["detail"] or "")
                           and "by its owner" in item["message"] for item in events["items"])
                # A session never reaches it.
                assert (await owner.call("DELETE", "/api/browser/v1/session"))[0] == 403
            finally:
                await owner.close()

        asyncio.run(scenario())
    finally:
        server.stop()


def test_a_person_moved_to_readonly_stops_every_browser_of_theirs_at_once(tmp_path):
    """Its own backend: the module's shared one has spent its per-peer pairing budget."""
    server = Server(tmp_path)
    try:
        server.wait_ready()

        async def demote():
            owner = await Person.sign_in(server, "owner")
            try:
                status, created = await owner.call("POST", "/api/accounts", json={
                    "kind": "local", "role": "user", "username": "vera", "password": PASSWORD,
                    "display_name": "Vera"})
                assert status == 200, created
                vera = await Person.sign_in(server, "vera")
                token, _ = await pair(server, vera, "Vera's browser")
                await vera.close()
                assert (await extension(server, "GET", "/api/browser/v1/session", token))[0] == 200
                _, listed = await owner.call("GET", "/api/accounts", csrf=False)
                vera_id = next(item["id"] for item in listed["accounts"] if item.get("username") == "vera")
                status, body = await owner.call("PATCH", f"/api/accounts/{vera_id}", json={"role": "readonly"})
                assert status == 200, body
                assert (await extension(server, "GET", "/api/browser/v1/session", token))[0] == 401
                # Disabling a person revokes their browsers (re-enabling restores sign-in, never a browser).
                status, created = await owner.call("POST", "/api/accounts", json={
                    "kind": "local", "role": "user", "username": "dora", "password": PASSWORD, "display_name": "Dora"})
                assert status == 200, created
                dora = await Person.sign_in(server, "dora")
                dora_token, dora_id = await pair(server, dora, "Dora's browser")
                await dora.close()
                _, listed = await owner.call("GET", "/api/accounts", csrf=False)
                dora_account = next(item["id"] for item in listed["accounts"] if item.get("username") == "dora")
                status, body = await owner.call("PATCH", f"/api/accounts/{dora_account}", json={"enabled": False})
                assert status == 200, body
                _, overview = await owner.call("GET", "/api/browser-tokens", csrf=False)
                assert dora_id not in {item["id"] for item in overview["browsers"]}
                assert (await owner.call("PATCH", f"/api/accounts/{dora_account}", json={"enabled": True}))[0] == 200
                assert (await extension(server, "GET", "/api/browser/v1/session", dora_token))[0] == 401
            finally:
                await owner.close()

        asyncio.run(demote())
    finally:
        server.stop()


def _expected_proof(token: str, nonce: str, origin: str) -> str:
    """The extension's own computation (src/shared/identity.ts), written out independently."""
    import hashlib
    import hmac

    key = hashlib.sha256(token.encode()).digest()
    return hmac.new(key, f"downloadpulse.browser/identity/1\n{nonce}\n{origin}".encode(), hashlib.sha256).hexdigest()


def test_the_server_proves_it_issued_a_browser_token_without_the_token_being_sent(tmp_path):
    """1.0.8 (WS-A4, EXT-2): ``POST /api/browser/v1/identity`` answers, with no credential, a
    proof only the server that issued the token can compute -- bound to the browser's nonce and
    to the address the browser knows. Unknown and Integration tokens get none; a revoked one
    still does (the extension then hears the token's own refusal); a page cannot ask. Answers are
    rate-limited per known token, refusals per peer: a flood of refusals never costs a browser its proof. Its own backend: the module's shared one spends its pairing budget."""
    server = Server(tmp_path)
    try:
        server.wait_ready()

        async def scenario():
            owner = await Person.sign_in(server, "owner")
            try:
                token, token_id = await pair(server, owner, "Proving browser")
                origin = "http://127.0.0.1:8095"
                nonce = "n0nce-AAAAAAAAAAAAAAAAAAAA"
                ask = {"token_id": token_id, "nonce": nonce, "origin": origin}
                status, body = await extension(server, "POST", "/api/browser/v1/identity", json=ask)
                assert status == 200, body
                assert body == {"protocol": "downloadpulse.browser/1", "identity": 1,
                                "proof": _expected_proof(token, nonce, origin)}
                # Bound to the nonce and to the address: another of either is another proof.
                other_nonce = (await extension(server, "POST", "/api/browser/v1/identity",
                                               json={**ask, "nonce": "B" * 22}))[1]["proof"]
                assert other_nonce == _expected_proof(token, "B" * 22, origin) != body["proof"]
                elsewhere = (await extension(server, "POST", "/api/browser/v1/identity",
                                             json={**ask, "origin": "https://dp.example.com"}))[1]["proof"]
                assert elsewhere == _expected_proof(token, nonce, "https://dp.example.com") != body["proof"]
                # Neither the token nor its verifier is in the answer, and none was asked for.
                assert token not in json.dumps(body)
                # Malformed: a short nonce, a line break smuggled in, an address with a path.
                for bad in ({**ask, "nonce": "short"}, {**ask, "nonce": nonce + "\nx"},
                            {**ask, "origin": origin + "/x"}, {**ask, "origin": "javascript:alert(1)"}):
                    status, refused = await extension(server, "POST", "/api/browser/v1/identity", json=bad)
                    assert status == 422 and refused["code"] == "browser.identity.invalid", (bad, refused)
                # No such browser token; an Integration token's ID is not a browser's.
                status, refused = await extension(server, "POST", "/api/browser/v1/identity",
                                                  json={**ask, "token_id": "00000000-0000-4000-8000-000000000000"})
                assert status == 404 and refused["code"] == "browser.identity.unknown"
                _, integration = await owner.call("POST", f"/api/accounts/{DEFAULT_INTEGRATION_ID}/tokens",
                                                  json={"label": "readarr"})
                status, refused = await extension(server, "POST", "/api/browser/v1/identity",
                                                  json={**ask, "token_id": integration["id"]})
                assert status == 404 and refused["code"] == "browser.identity.unknown"
                # A web page cannot ask (extension origins only, as for every browser route).
                status, _ = await extension(server, "POST", "/api/browser/v1/identity", json=ask,
                                            origin="https://evil.example")
                assert status == 403
                # Revoked: still proven, so the extension sends the token and hears it refused.
                assert (await extension(server, "DELETE", "/api/browser/v1/session", token))[0] == 200
                status, body = await extension(server, "POST", "/api/browser/v1/identity", json=ask)
                assert status == 200 and body["proof"] == _expected_proof(token, nonce, origin)
                status, body = await extension(server, "GET", "/api/browser/v1/session", token)
                assert status == 401 and body["code"] == "auth.unauthorized"
                # Rate limits. One peer (a reverse proxy, the desktop's Local Port: everyone behind it)
                # floods with unknown token IDs and malformed input: past 60 it is refused, and a
                # known browser token behind the same peer still gets its proof.
                other, other_id = await pair(server, owner, "Second browser")
                async with aiohttp.ClientSession() as http:
                    async def one(payload):
                        async with http.post(server.base + "/api/browser/v1/identity", json=payload,
                                             headers={"Origin": FIREFOX}) as reply:
                            return reply.status, (await reply.json(content_type=None))
                    unknown = {**ask, "token_id": "00000000-0000-4000-8000-000000000001"}
                    flood = [await one(unknown) for _ in range(40)] + [await one({**ask, "nonce": "x"}) for _ in range(40)]
                    assert {status for status, _ in flood} == {404, 422, 429}
                    assert flood[-1] == (429, flood[-1][1]) and flood[-1][1]["code"] == "browser.identity.rate_limited"
                    assert (await one(unknown))[0] == 429 and (await one({**ask, "nonce": "x"}))[0] == 429
                    status, body = await one({**ask, "token_id": other_id})
                    assert status == 200 and body["proof"] == _expected_proof(other, nonce, origin)
                    # A known token's own budget: 600 answers per 10 minutes, for that token alone.
                    answers = [await one(ask) for _ in range(600)]
                    limited = [body for status, body in answers if status == 429]
                    assert limited and all(body["code"] == "browser.identity.rate_limited" for body in limited)
                    assert {status for status, _ in answers} == {200, 429}
                    status, body = await one({**ask, "token_id": other_id})
                    assert status == 200 and body["proof"] == _expected_proof(other, nonce, origin)
            finally:
                await owner.close()

        asyncio.run(scenario())
    finally:
        server.stop()


def test_starting_pairings_is_rate_limited_per_peer(tmp_path):
    server = Server(tmp_path)
    try:
        server.wait_ready()

        async def flood():
            answers = [(await extension(server, "POST", "/api/browser/v1/pairings",
                                        json={"client_name": f"browser {n}"}))[0] for n in range(11)]
            return answers

        answers = asyncio.run(flood())
        assert answers[:10] == [200] * 10 and answers[10] == 429
    finally:
        server.stop()


def test_a_browser_cannot_start_pairing_until_initial_setup_is_finished(tmp_path):
    """A new installation refuses to start a pairing -- 409, its own code, not
    a 401-405 the extension reads as a server too old to pair -- and allocates
    nothing; once setup is finished the same browser pairs."""
    server = Server(tmp_path, configured=False)
    try:
        server.wait_ready()

        async def scenario():
            status, body = await extension(server, "POST", "/api/browser/v1/pairings",
                                           json={"client_name": "Firefox on Linux"})
            assert status == 409, body
            assert body["code"] == "browser.pairing.setup_incomplete"
            assert body["detail"] == "Finish setting up DownloadPulse first, then connect again."
            assert "device_code" not in body and "user_code" not in body
            # Finish the new Server installation's setup as its named Administrator.
            http = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
            try:
                origin = {"Origin": server.base}
                async with http.put(server.base + "/api/setup/initial/phase", json={"phase": "administrator"},
                                    headers=origin) as reply:
                    assert reply.status == 200, await reply.text()
                async with http.post(server.base + "/api/setup/initial/administrator",
                                     json={"username": "owner", "password": PASSWORD}, headers=origin) as reply:
                    assert reply.status == 200, await reply.text()
                async with http.get(server.base + "/api/auth/session") as reply:
                    csrf = (await reply.json())["csrf_token"]
                async with http.post(server.base + "/api/setup/initial/finish",
                                     headers={**origin, "X-CSRF-Token": csrf}) as reply:
                    assert reply.status == 200, await reply.text()
                    assert (await reply.json())["complete"] is True
            finally:
                await http.close()
            owner = await Person.sign_in(server, "owner")
            try:
                token, _ = await pair(server, owner, "After setup")
                assert (await extension(server, "GET", "/api/browser/v1/session", token))[0] == 200
            finally:
                await owner.close()

        asyncio.run(scenario())
    finally:
        server.stop()
