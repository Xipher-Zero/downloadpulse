"""Browser pairing: how a browser extension obtains its own browser token.

A device-authorization flow (after RFC 8628), held in this process's memory
only (a restart cancels a pending pairing; the extension simply connects
again):

1. The extension starts a pairing (no credential) and receives a secret
   ``device_code`` and a short ``user_code``.
2. It opens ``/?connect-browser=<user_code>``. A signed-in person who may
   connect browsers (``auth.accounts.BROWSER_ROLES``) sees the requesting
   client's name and when it asked, and approves or denies.
3. Approval issues the browser token for THAT person's account at once
   (``auth.accounts.issue_browser_token``); the extension, polling with its
   device code, receives the raw token exactly once.

The user code only identifies a pairing to the approving person; the token
goes only to the holder of the 256-bit device code. Device codes are kept as
SHA-256 keys, never in raw form. Nothing here is persisted or logged.

**Secure pairing** (AUDIT-1.0.16 AC-01, design S; the desktop application on
this computer): the extension's start carries a Matrix ``m.sas.v1`` start
(``auth.browser_trust``). DownloadPulse commits to its key, the two exchange
keys, the person compares the same numbers in the extension and in
DownloadPulse's own window and approves THERE (never in a browser tab), each
side proves the shared secret, and only then is the token issued -- with its
trust key, on the same row -- and released to the extension encrypted under
that exchange. An existing connection is secured the same way, in place
(``start_upgrade``): one exchange, no new token, its name and work kept.
An extension that cannot pair securely still pairs as before, and its
approval too is the window's (the window shows its code).
"""
from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from auth import browser_trust as trust

# How long a pairing waits for approval, and then for its token to be collected.
PAIRING_SECONDS = 600
# The fewest seconds between two polls of one pairing (RFC 8628 ``interval``).
POLL_INTERVAL_SECONDS = 2
# Pending pairings, installation-wide. Starting is rate-limited per peer
# (``api.browser_routes``); this cap bounds memory whatever the sources.
MAX_PENDING = 64
CLIENT_NAME_MAX = 64
# No 0/O, 1/I/L, 2/Z, 5/S, 8/B: a code read aloud or retyped stays unambiguous.
_USER_ALPHABET = "ACDEFGHJKMNPQRTUVWXY34679"
_USER_CODE_LENGTH = 8


class PairingRefused(Exception):
    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


@dataclass
class Pairing:
    device_key: str = field(repr=False)
    user_code: str
    client_name: str
    requester: str
    created: float
    expires: float
    created_at: str
    status: str = "pending"            # pending | approved | denied
    token: str | None = field(default=None, repr=False)   # the raw token, between approval and collection
    token_id: str | None = None
    token_label: str | None = None
    account_id: str | None = None
    last_poll: float = field(default=-1e9)
    # The window's handle on it: what the desktop window lists, approves and denies by.
    ref: str = field(default_factory=trust.identifier)
    exchange: "Exchange | None" = field(default=None, repr=False)       # a secure pairing's, or an upgrade's, key verification


@dataclass
class Exchange:
    """One Matrix ``m.sas.v1`` verification, DownloadPulse the accept sender."""
    kind: str                         # "pairing" (a new connection) | "upgrade" (an existing one, in place)
    content: dict                     # the extension's start content, as the commitment covers it
    origin: str                       # the address the extension knows this server by (Local Port)
    private: object = field(repr=False)    # this side's ephemeral X25519 key
    accept_key: str
    accept_device: str
    commitment: str
    agreement: "trust.Agreement | None" = field(default=None, repr=False)
    sas: tuple[int, int, int] | None = None
    extension_mac: dict | None = None   # the extension's verified key MAC
    failed: bool = False
    result: dict | None = field(default=None, repr=False)          # the completed exchange's answer, kept for a lost response

    @property
    def transaction(self) -> str:
        return str(self.content["transaction_id"])


def _device_key(device_code: str) -> str:
    return hashlib.sha256(str(device_code or "").encode("utf-8", errors="surrogatepass")).hexdigest()


def normalized_user_code(value: str) -> str:
    """``abcd-efgh``, ``ABCDEFGH`` and ``ABCD EFGH`` all name ``ABCD-EFGH``."""
    raw = "".join(ch for ch in str(value or "").upper() if ch.isalnum())
    return f"{raw[:4]}-{raw[4:]}" if len(raw) == _USER_CODE_LENGTH else ""


class PairingStore:
    """The one owner of pending pairings. Every method runs under one lock."""

    def __init__(self):
        self._by_device: dict[str, Pairing] = {}
        self._by_user: dict[str, str] = {}
        self._lock = asyncio.Lock()

    def _expire(self, now: float, revoke: list[tuple[str, str, bool]]) -> None:
        for key, pairing in list(self._by_device.items()):
            if pairing.expires <= now:
                if pairing.exchange is not None and pairing.exchange.kind == "upgrade":
                    pass                          # an existing connection: nothing was issued
                elif pairing.status == "approved" and pairing.token_id and pairing.account_id:
                    # Approved but never collected: the token must not outlive it. A secure
                    # pairing's answer may have been received and lost on the way back
                    # (its confirm is repeatable until now): revoked only if never used.
                    revoke.append((pairing.account_id, pairing.token_id, pairing.exchange is not None))
                self._drop(key)

    def _drop(self, key: str) -> None:
        pairing = self._by_device.pop(key, None)
        if pairing is not None:
            self._by_user.pop(pairing.user_code, None)

    async def _revoke(self, revoke: list[tuple[str, str, bool]]) -> None:
        from auth.accounts import TOKEN_KIND_BROWSER, revoke_token

        for account_id, token_id, only_unused in revoke:
            if only_unused and await _used(token_id):
                continue
            await revoke_token(account_id, token_id, kind=TOKEN_KIND_BROWSER, actor_id=account_id)

    async def start(self, client_name: str, requester: str, *, enroll: dict | None = None,
                    origin: str = "") -> tuple[Pairing, str]:
        """A new pairing; with ``enroll`` (a checked start content,
        ``trust.start_content``) a secure one, whose approval is the window's."""
        name = " ".join(str(client_name or "").split())[:CLIENT_NAME_MAX]
        if not name:
            raise PairingRefused("A browser pairing needs the browser's name.", code="browser.pairing.name_required")
        revoke: list[tuple[str, str, bool]] = []
        async with self._lock:
            now = time.monotonic()
            self._expire(now, revoke)
            if len(self._by_device) >= MAX_PENDING:
                result = None
            else:
                device_code = secrets.token_urlsafe(32)
                while True:
                    raw = "".join(secrets.choice(_USER_ALPHABET) for _ in range(_USER_CODE_LENGTH))
                    user_code = f"{raw[:4]}-{raw[4:]}"
                    if user_code not in self._by_user:
                        break
                pairing = Pairing(
                    device_key=_device_key(device_code), user_code=user_code, client_name=name,
                    requester=str(requester or "")[:64], created=now, expires=now + PAIRING_SECONDS,
                    created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    exchange=_exchange("pairing", enroll, origin) if enroll is not None else None)
                self._by_device[pairing.device_key] = pairing
                self._by_user[user_code] = pairing.device_key
                result = (pairing, device_code)
        await self._revoke(revoke)
        if result is None:
            raise PairingRefused("Too many browsers are waiting to be connected; try again shortly.",
                code="browser.pairing.busy")
        return result

    async def pending(self, user_code: str) -> Pairing:
        """The pending pairing a person is about to approve or deny."""
        revoke: list[tuple[str, str, bool]] = []
        async with self._lock:
            self._expire(time.monotonic(), revoke)
            key = self._by_user.get(normalized_user_code(user_code))
            pairing = self._by_device.get(key) if key else None
            found = pairing if pairing is not None and pairing.status == "pending" \
                and pairing.exchange is None else None
        await self._revoke(revoke)
        if found is None:
            raise PairingRefused("This connection request has expired or was already answered.",
                code="browser.pairing.not_found")
        return found

    async def approve(self, user_code: str, account_id: str, label: str) -> Pairing:
        """Issue the browser token for ``account_id`` -- the approving person's
        own account, never another -- and hold it for the poller. The token is
        created inside the lock, so a pairing is approved at most once."""
        from auth.accounts import issue_browser_token

        revoke: list[tuple[str, str, bool]] = []
        async with self._lock:
            self._expire(time.monotonic(), revoke)
            key = self._by_user.get(normalized_user_code(user_code))
            pairing = self._by_device.get(key) if key else None
            if pairing is None or pairing.status != "pending" or pairing.exchange is not None:
                pairing = None
            else:
                record, raw = await issue_browser_token(account_id, label or pairing.client_name,
                                                        requester=pairing.requester)
                pairing.status, pairing.token, pairing.token_id = "approved", raw, record["id"]
                pairing.token_label, pairing.account_id = record["label"], str(account_id)
        await self._revoke(revoke)
        if pairing is None:
            raise PairingRefused("This connection request has expired or was already answered.",
                code="browser.pairing.not_found")
        return pairing

    async def deny(self, user_code: str) -> None:
        async with self._lock:
            key = self._by_user.get(normalized_user_code(user_code))
            pairing = self._by_device.get(key) if key else None
            if pairing is None or pairing.status != "pending" or pairing.exchange is not None:
                raise PairingRefused("This connection request has expired or was already answered.",
                code="browser.pairing.not_found")
            pairing.status = "denied"

    async def poll(self, device_code: str) -> dict:
        """What the extension holding ``device_code`` may know: still pending,
        too fast, denied, or approved -- with the raw token, once. A code that
        never existed and one that expired answer alike."""
        revoke: list[tuple[str, str, bool]] = []
        async with self._lock:
            now = time.monotonic()
            self._expire(now, revoke)
            key = _device_key(device_code)
            pairing = self._by_device.get(key) if str(device_code or "") else None
            if pairing is None or pairing.exchange is not None:
                # A secure pairing is answered only by its confirm (``confirm``): never here,
                # and never with a token in the clear.
                answer = {"status": "expired"}
            elif now - pairing.last_poll < POLL_INTERVAL_SECONDS:
                pairing.last_poll = now
                answer = {"status": "slow_down", "interval": POLL_INTERVAL_SECONDS}
            else:
                pairing.last_poll = now
                if pairing.status == "pending":
                    answer = {"status": "pending", "interval": POLL_INTERVAL_SECONDS}
                elif pairing.status == "denied":
                    self._drop(key)
                    answer = {"status": "denied"}
                else:
                    answer = {"status": "approved", "token": pairing.token,
                              "token_id": pairing.token_id, "label": pairing.token_label}
                    self._drop(key)
        await self._revoke(revoke)
        return answer

    # ── secure pairing and the in-place upgrade (``auth.browser_trust``) ────────

    def _secure(self, device_code: str, now: float) -> tuple[str, Pairing] | tuple[None, None]:
        key = _device_key(device_code)
        pairing = self._by_device.get(key) if str(device_code or "") else None
        if pairing is None or pairing.exchange is None or pairing.exchange.kind != "pairing":
            return None, None
        return key, pairing

    async def exchange_keys(self, device_code: str | None, extension_key: object, *,
                            token_id: str | None = None) -> tuple[Pairing, str]:
        """The extension's key, after DownloadPulse's commitment: the shared
        secret and the numbers to compare. Once per exchange; a second key, or
        an invalid one, ends it. Returns DownloadPulse's key."""
        revoke: list[tuple[str, str, bool]] = []
        async with self._lock:
            now = time.monotonic()
            self._expire(now, revoke)
            key, pairing = (self._secure(device_code or "", now) if token_id is None
                            else self._upgrade(token_id))
            if pairing is None or pairing.status != "pending":
                pairing = None
            else:
                exchange = pairing.exchange
                if exchange.agreement is not None or exchange.failed:
                    exchange.failed, pairing = True, None
                else:
                    try:
                        exchange.agreement = trust.agree(
                            exchange.private, exchange.accept_key, extension_key, start=False,
                            own_device=exchange.accept_device, peer_device=str(exchange.content["from_device"]),
                            transaction=exchange.transaction)
                        exchange.sas = trust.sas_numbers(exchange.agreement)
                    except trust.TrustRefused:
                        exchange.failed, pairing = True, None
        await self._revoke(revoke)
        if pairing is None:
            raise PairingRefused("This connection request has expired or was already answered.",
                                 code="browser.pairing.not_found")
        return pairing, pairing.exchange.accept_key

    async def confirm(self, device_code: str | None, mac: object, *, token_id: str | None = None) -> dict:
        """The extension's MAC, sent once its person said the numbers match:
        ``pending`` until the window's approval, then the completed answer --
        DownloadPulse's own MAC and, for a new connection, its token encrypted
        to this exchange. Repeatable with the same MAC until the exchange
        expires (a lost answer is asked again). A wrong MAC ends the exchange."""
        revoke: list[tuple[str, str, bool]] = []
        async with self._lock:
            now = time.monotonic()
            self._expire(now, revoke)
            key, pairing = (self._secure(device_code or "", now) if token_id is None
                            else self._upgrade(token_id))
            answer: dict
            if pairing is None:
                answer = {"status": "expired"}
            elif pairing.exchange.failed or pairing.exchange.agreement is None:
                pairing.exchange.failed = True
                answer = {"status": "failed"}
            elif pairing.status == "denied":
                self._drop(key)
                answer = {"status": "denied"}
            else:
                exchange = pairing.exchange
                if exchange.extension_mac is None:
                    if trust.verify_key_macs(exchange.agreement, mac, start=True):
                        exchange.extension_mac = dict(mac)
                    else:
                        exchange.failed = True
                elif mac != exchange.extension_mac:
                    exchange.failed = True
                if exchange.failed:
                    answer = {"status": "failed"}
                elif now - pairing.last_poll < POLL_INTERVAL_SECONDS and exchange.result is None:
                    pairing.last_poll = now
                    answer = {"status": "slow_down", "interval": POLL_INTERVAL_SECONDS}
                else:
                    pairing.last_poll = now
                    if pairing.status == "approved" and exchange.result is None:
                        exchange.result = await _complete(pairing)
                    answer = (dict(exchange.result) if exchange.result is not None
                              else {"status": "pending", "interval": POLL_INTERVAL_SECONDS})
                    if answer.get("status") == "failed":
                        exchange.failed = True
        await self._revoke(revoke)
        return answer

    async def cancel(self, device_code: str | None, *, token_id: str | None = None) -> None:
        """The extension's Cancel: the exchange ends; the window's prompt goes with it."""
        async with self._lock:
            key, pairing = (self._secure(device_code or "", time.monotonic()) if token_id is None
                            else self._upgrade(token_id))
            if pairing is not None and pairing.exchange.result is None:
                self._drop(key)

    def _upgrade(self, token_id: str) -> tuple[str, Pairing] | tuple[None, None]:
        key = "upgrade:" + str(token_id)
        pairing = self._by_device.get(key)
        return (key, pairing) if pairing is not None else (None, None)

    async def start_upgrade(self, token_id: str, account_id: str, label: str, enroll: dict, origin: str,
                            requester: str) -> Pairing:
        """Secure an existing connection in place. One at a time per connection:
        a new start supersedes the one before (its window prompt goes with it)."""
        revoke: list[tuple[str, str, bool]] = []
        async with self._lock:
            now = time.monotonic()
            self._expire(now, revoke)
            key = "upgrade:" + str(token_id)
            self._drop(key)
            pairing = Pairing(
                device_key=key, user_code="", client_name=str(label)[:CLIENT_NAME_MAX],
                requester=str(requester or "")[:64], created=now, expires=now + PAIRING_SECONDS,
                created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                token_id=str(token_id), token_label=str(label), account_id=str(account_id),
                exchange=_exchange("upgrade", enroll, origin))
            self._by_device[key] = pairing
        await self._revoke(revoke)
        return pairing

    # ── the desktop window: the one place a pairing on this computer is approved ──

    async def window_pending(self) -> list[dict]:
        """What the window asks its person about, oldest first: a secure
        pairing or upgrade once its numbers exist, or an older extension's
        pairing with its code. Never a device code, key or token."""
        revoke: list[tuple[str, str, bool]] = []
        async with self._lock:
            self._expire(time.monotonic(), revoke)
            listed = []
            for pairing in sorted(self._by_device.values(), key=lambda item: item.created):
                if pairing.status != "pending":
                    continue
                exchange = pairing.exchange
                if exchange is None:
                    listed.append({"ref": pairing.ref, "kind": "legacy", "client_name": pairing.client_name,
                                   "code": pairing.user_code, "requested_at": pairing.created_at})
                elif exchange.sas is not None and not exchange.failed:
                    listed.append({"ref": pairing.ref, "kind": exchange.kind, "client_name": pairing.client_name,
                                   "numbers": list(exchange.sas), "requested_at": pairing.created_at})
        await self._revoke(revoke)
        return listed

    async def window_answer(self, ref: str, approve: bool, account_id: str, label: str) -> Pairing:
        """The window's Approve or Deny. A secure exchange is approved only
        once its numbers exist; it completes when the extension's MAC is in
        (``confirm``). An older extension's pairing is approved as before."""
        from auth.accounts import issue_browser_token

        revoke: list[tuple[str, str, bool]] = []
        async with self._lock:
            self._expire(time.monotonic(), revoke)
            pairing = next((item for item in self._by_device.values() if item.ref == ref), None)
            if pairing is None or pairing.status != "pending" or (
                    pairing.exchange is not None and (pairing.exchange.sas is None or pairing.exchange.failed)):
                pairing = None
            elif not approve:
                pairing.status = "denied"
            elif pairing.exchange is None:
                record, raw = await issue_browser_token(account_id, label or pairing.client_name,
                                                        requester=pairing.requester)
                pairing.status, pairing.token, pairing.token_id = "approved", raw, record["id"]
                pairing.token_label, pairing.account_id = record["label"], str(account_id)
            else:
                pairing.status = "approved"
                if pairing.exchange.kind == "pairing":
                    pairing.account_id = str(account_id)
                    pairing.token_label = " ".join(str(label or pairing.client_name).split())[:128] \
                        or pairing.client_name
        await self._revoke(revoke)
        if pairing is None:
            raise PairingRefused("This connection request has expired or was already answered.",
                                 code="browser.pairing.not_found")
        return pairing


def _exchange(kind: str, enroll: dict, origin: str) -> Exchange:
    private, accept_key = trust.new_key_pair()
    return Exchange(kind=kind, content=enroll, origin=origin, private=private, accept_key=accept_key,
                    accept_device=trust.identifier(), commitment=trust.commitment(accept_key, enroll))


async def _complete(pairing: Pairing) -> dict:
    """The verified, approved exchange made durable in one write: a new
    connection's token with its trust, or an existing one's trust replaced at
    a new epoch. Its answer: DownloadPulse's key MAC, what was established
    (under the completion MAC) and, for a new connection, the token sealed to
    this exchange."""
    from auth.accounts import AccountRefused, issue_browser_token, secure_browser

    exchange = pairing.exchange
    agreement = exchange.agreement
    root, epoch = trust.trust_root(agreement), trust.new_epoch()
    answer = {"status": "approved", "mac": trust.key_macs(agreement, start=False), "epoch": epoch}
    if exchange.kind == "pairing":
        try:
            record, raw = await issue_browser_token(pairing.account_id, pairing.token_label,
                                                    requester=pairing.requester, trust=(epoch, trust.b64(root)))
        except AccountRefused:
            return {"status": "failed"}
        pairing.token_id, pairing.token_label = record["id"], record["label"]
        answer.update(token_id=record["id"], label=record["label"],
                      token=trust.release_token(root, exchange.transaction, exchange.origin, record["id"], epoch, raw))
    else:
        try:
            label = await secure_browser(pairing.account_id, pairing.token_id, epoch, trust.b64(root))
        except AccountRefused:
            label = None
        if label is None:
            return {"status": "failed"}
        trust.nonces.forget(pairing.token_id)
        answer.update(token_id=pairing.token_id, label=label)
    answer["complete"] = trust.completion_mac(root, exchange.transaction, exchange.origin, answer["token_id"], epoch,
                                              answer["label"], exchange.kind)
    return answer


async def _used(token_id: str) -> bool:
    from db.database import get_db

    async with get_db() as db:
        row = await db.fetchone("SELECT last_seen_at FROM account_tokens WHERE id=?", (str(token_id),))
    return row is not None and bool(row["last_seen_at"])


pairing_store = PairingStore()
