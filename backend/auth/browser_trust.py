"""Browser trust: the secured connection between DownloadPulse on this computer
and a browser extension (AUDIT-1.0.16 AC-01, design S).

A browser token proves only that its holder may use the browser API. Over the
desktop application's Local Port it travels as plain HTTP on loopback, where
another program -- one holding the port, or relaying it -- can read it. So the
extension and DownloadPulse also agree a TRUST KEY that never travels:

* **Enrollment** is Matrix ``m.sas.v1`` key verification (spec v1.19) with
  decimal short authentication strings: the extension starts (Matrix's
  *start* sender), DownloadPulse commits to its ephemeral X25519 key before it
  sees the extension's, both derive the shared secret, and the person compares
  the same three four-digit numbers in the extension and in DownloadPulse's own
  window. Each side then proves the shared secret with a MAC over its own key,
  and the trust key is derived from the secret and the whole transcript. Every
  departure from Matrix is a named domain-separation prefix or an addition
  stated beside it below (GATE2-DESIGN.md §18.5).
* **Sealing**: every request that may carry a person's sign-in or a page's
  cookies (a job submission, an answer to a sign-in question) travels as one
  AES-256-GCM envelope under a fresh per-message key, bound to the operation,
  route, connection, trust epoch and a single-use nonce DownloadPulse issued.
* **Authenticated answers**: what DownloadPulse says about those operations
  (the question asked, the verdict, the receipt) carries a MAC under the trust
  key, bound to the extension's own fresh request nonce.

Only primitives the platform already ships: X25519, HKDF-SHA-256, HMAC-SHA-256
and AES-256-GCM (``cryptography``; WebCrypto in the extension). Nothing here
is persisted except the trust key -- WRAPPED -- and its epoch on the browser
token's own row (``auth.accounts``), and the one wrapping key (below); nothing
here is logged.

**The wrapping key** (AUDIT-1.0.16 AC-01 B2, operator option A): a trust key is
stored only encrypted (AES-256-GCM) under a 32-byte key held in its own private
file beside the database (``browser-trust.key``, owner-only), bound to its
token and epoch. No backup holds that file -- this version's, or an older
version's after a rollback (those copy the database, ``config.json`` and the
avatar, by name; GATE2-DESIGN.md §18.11) -- so no backup discloses a trust key.
A trust key that cannot be unwrapped (the file missing, corrupt, loosened or
another installation's) is UNAVAILABLE: its connection stays secured and is
refused everything sensitive until its person secures it again
(``TrustUnavailable``), never treated as an unsecured one.
"""
from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

TRUST_VERSION = 1
METHOD = "m.sas.v1"
KEY_AGREEMENT = "curve25519-hkdf-sha256"
HASH = "sha256"
MAC_METHOD = "hkdf-hmac-sha256.v2"
SAS_METHOD = "decimal"
# Matrix user IDs, fixed: the extension (start sender) and DownloadPulse (accept sender).
START_USER = "browser"
ACCEPT_USER = "downloadpulse"
# Every identifier the MAC info concatenates without a separator is exactly 22
# URL-safe characters (128 bits), so no two concatenations coincide (CVE-2022-39250).
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{22}")
_KEY = re.compile(r"[A-Za-z0-9+/]{43}")       # 32 bytes, unpadded base64
_MAC = _KEY                                    # HMAC-SHA-256, unpadded base64
SAS_PREFIX = "DOWNLOADPULSE_BROWSER_SAS|"
MAC_PREFIX = "DOWNLOADPULSE_BROWSER_MAC"
ROOT_PREFIX = "DOWNLOADPULSE_BROWSER_TRUST_ROOT|"
SUBKEY_PREFIX = "DOWNLOADPULSE_BROWSER/1|"
# Sealed operations and authenticated answer types.
SEALED_OPS = frozenset({"jobs.submit", "jobs.input", "links.intent"})
ANSWER_TYPES = frozenset({"input-challenge", "input-verdict", "jobs.submit-receipt", "links.intent-answer"})
NONCE_SECONDS = 120
NONCES_PER_TOKEN = 32


class TrustRefused(Exception):
    """One refusal for every malformed, unauthenticated or stale envelope: what
    failed is never said, so a forger learns nothing from the answer."""

    def __init__(self, message: str = "This request could not be verified.", code: str = "browser.trust.refused"):
        super().__init__(message)
        self.code = code


class TrustUnavailable(Exception):
    """A secured connection whose trust key cannot be recovered here (B2): its
    wrapping key missing, corrupt, inaccessible or not the one it was wrapped
    under, or the key itself absent (a restored backup holds none). Never an
    unsecured connection: everything sensitive is refused until it is secured
    again."""


class TrustBusy(Exception):
    """The wrapping key could not be read just now (a transient I/O failure:
    too many open files, an interrupted or failed read). Neither a usable key
    nor a lost one: the request is refused as "try again shortly", and never
    answered as a connection whose trust is lost (G9 corrective review F-3)."""


# Errors that say nothing about the key file itself, only about this moment.
_TRANSIENT = frozenset({errno.EMFILE, errno.ENFILE, errno.EINTR, errno.EAGAIN, errno.ENOMEM, errno.EBUSY, errno.EIO})


def _failure(exc: OSError) -> Exception:
    # Windows reports a sharing violation (another process holding the file open) as
    # EACCES with winerror 32/33: a moment's state, not the file's (corrective review NC-2).
    transient = exc.errno in _TRANSIENT or getattr(exc, "winerror", None) in (32, 33)
    return TrustBusy() if transient else TrustUnavailable()


# ── encodings ────────────────────────────────────────────────────────────────

def b64(data: bytes) -> str:
    """Unpadded standard base64 (Matrix's encoding)."""
    return base64.b64encode(data).decode("ascii").rstrip("=")


def unb64(text: object, length: int | None = None) -> bytes:
    if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9+/]*", text) or len(text) % 4 == 1:
        raise TrustRefused()
    data = base64.b64decode(text + "=" * (-len(text) % 4))
    if length is not None and len(data) != length:
        raise TrustRefused()
    return data


def canon(*items: str | bytes) -> bytes:
    """Unambiguous framing: each item as its 4-byte big-endian length and its bytes."""
    out = bytearray()
    for item in items:
        raw = item.encode("utf-8") if isinstance(item, str) else bytes(item)
        out += struct.pack(">I", len(raw)) + raw
    return bytes(out)


def canonical_json(value) -> str:
    """Matrix canonical JSON for the ASCII-only start content."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def hkdf(ikm: bytes, info: str, length: int = 32, salt: bytes | None = None) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info.encode("utf-8")).derive(ikm)


def _hmac(key: bytes, message: bytes) -> bytes:
    return hmac.new(key, message, hashlib.sha256).digest()


def identifier() -> str:
    return secrets.token_urlsafe(16)          # 22 characters


# ── enrollment: Matrix m.sas.v1 (DownloadPulse is the accept sender) ─────────

def start_content(body: object) -> dict:
    """The extension's start content, exactly as the commitment covers it. Only
    the one method set DownloadPulse speaks is accepted."""
    if not isinstance(body, dict) or set(body) != {"v", "method", "key_agreement_protocols", "hashes",
                                                   "message_authentication_codes", "short_authentication_string",
                                                   "transaction_id", "from_device"}:
        raise TrustRefused("This browser's secure connection request is not supported.",
                           code="browser.trust.unsupported")
    if (body["v"] != TRUST_VERSION or body["method"] != METHOD
            or KEY_AGREEMENT not in _strings(body["key_agreement_protocols"])
            or HASH not in _strings(body["hashes"])
            or MAC_METHOD not in _strings(body["message_authentication_codes"])
            or SAS_METHOD not in _strings(body["short_authentication_string"])
            or not isinstance(body["transaction_id"], str) or not IDENTIFIER.fullmatch(body["transaction_id"])
            or not isinstance(body["from_device"], str) or not IDENTIFIER.fullmatch(body["from_device"])):
        raise TrustRefused("This browser's secure connection request is not supported.",
                           code="browser.trust.unsupported")
    return dict(body)


def _strings(value) -> list[str]:
    if not isinstance(value, list) or len(value) > 8 or not all(isinstance(item, str) and len(item) <= 64
                                                                for item in value):
        raise TrustRefused("This browser's secure connection request is not supported.",
                           code="browser.trust.unsupported")
    return value


def commitment(accept_key_b64: str, content: dict) -> str:
    """Matrix: unpadded_b64(SHA-256(accept sender's public key || canonical_json(start content)))."""
    return b64(hashlib.sha256((accept_key_b64 + canonical_json(content)).encode("utf-8")).digest())


@dataclass
class Agreement:
    """One side's view of a completed key agreement."""
    secret: bytes                 # the X25519 shared secret
    start_device: str
    start_key: str
    accept_device: str
    accept_key: str
    transaction: str


def agree(private: X25519PrivateKey, own_key: str, peer_key_b64: object, *, start: bool,
          own_device: str, peer_device: str, transaction: str) -> Agreement:
    """X25519 with the peer's key; an all-zero shared secret (a low-order peer
    key, RFC 7748 §6.1) is refused, as is any key that is not 32 bytes."""
    peer = unb64(peer_key_b64, 32)
    try:
        secret = private.exchange(X25519PublicKey.from_public_bytes(peer))
    except ValueError:
        raise TrustRefused() from None
    if not any(secret):
        raise TrustRefused()
    peer_b64 = b64(peer)
    if start:
        return Agreement(secret, own_device, own_key, peer_device, peer_b64, transaction)
    return Agreement(secret, peer_device, peer_b64, own_device, own_key, transaction)


def sas_numbers(agreement: Agreement) -> tuple[int, int, int]:
    """Matrix decimal SAS: HKDF over the shared secret (no salt) with the SAS
    info -- here under DownloadPulse's own prefix -- then three 13-bit numbers + 1000."""
    a = agreement
    info = "|".join((SAS_PREFIX.rstrip("|"), START_USER, a.start_device, a.start_key,
                     ACCEPT_USER, a.accept_device, a.accept_key, a.transaction))
    b = hkdf(a.secret, info, 6)
    return (((b[0] << 5) | (b[1] >> 3)) + 1000,
            (((b[1] & 0x7) << 10) | (b[2] << 2) | (b[3] >> 6)) + 1000,
            (((b[3] & 0x3F) << 7) | (b[4] >> 1)) + 1000)


def _mac(agreement: Agreement, owner_user: str, owner_device: str, other_user: str, other_device: str,
         key_id: str, message: str) -> str:
    info = MAC_PREFIX + owner_user + owner_device + other_user + other_device + agreement.transaction + key_id
    return b64(_hmac(hkdf(agreement.secret, info, 32), message.encode("utf-8")))


def key_macs(agreement: Agreement, *, start: bool) -> dict:
    """The MAC one side sends: over its own ephemeral key (key ID
    ``x25519:<own device>``) and over the list of key IDs (``KEY_IDS``)."""
    a = agreement
    if start:
        owner = (START_USER, a.start_device, ACCEPT_USER, a.accept_device)
        own_key = a.start_key
    else:
        owner = (ACCEPT_USER, a.accept_device, START_USER, a.start_device)
        own_key = a.accept_key
    key_id = "x25519:" + owner[1]
    return {"mac": {key_id: _mac(a, *owner, key_id, own_key)}, "keys": _mac(a, *owner, "KEY_IDS", key_id)}


def verify_key_macs(agreement: Agreement, received: object, *, start: bool) -> bool:
    """Whether ``received`` is exactly the MAC the ``start`` (or accept) side must send."""
    if not isinstance(received, dict) or set(received) != {"mac", "keys"} or not isinstance(received["mac"], dict):
        return False
    expected = key_macs(agreement, start=start)
    if set(received["mac"]) != set(expected["mac"]):
        return False
    # Each MAC's shape first (ASCII base64 of 32 bytes): compare_digest raises on non-ASCII
    # text, which must end the exchange as a wrong MAC does, never as an error (G9-R F7).
    return all(isinstance(received["mac"][k], str) and _MAC.fullmatch(received["mac"][k])
               and hmac.compare_digest(received["mac"][k], v) for k, v in expected["mac"].items()) \
        and isinstance(received["keys"], str) and bool(_MAC.fullmatch(received["keys"])) \
        and hmac.compare_digest(received["keys"], expected["keys"])


def trust_root(agreement: Agreement) -> bytes:
    """DownloadPulse addition: the connection's trust key, from the shared secret
    and the whole transcript (both devices, both keys, the transaction)."""
    a = agreement
    return hkdf(a.secret, ROOT_PREFIX + "|".join((a.start_device, a.start_key, a.accept_device, a.accept_key,
                                                  a.transaction)), 32)


def subkey(root: bytes, purpose: str) -> bytes:
    return hkdf(root, SUBKEY_PREFIX + purpose, 32)


def release_token(root: bytes, transaction: str, origin: str, token_id: str, epoch: str, raw: str) -> dict:
    """The new connection's browser token, encrypted to the extension that took
    part in the verified exchange (one use of a one-use key)."""
    iv = secrets.token_bytes(12)
    aad = canon("dp-token-release-1", transaction, origin, token_id, epoch)
    sealed = AESGCM(subkey(root, "token-release|" + transaction)).encrypt(iv, raw.encode("utf-8"), aad)
    return {"iv": b64(iv), "ct": b64(sealed)}


def completion_mac(root: bytes, transaction: str, origin: str, token_id: str, epoch: str, label: str,
                   kind: str) -> str:
    """DownloadPulse's statement of what the enrollment established."""
    return b64(_hmac(subkey(root, "enroll-complete|" + transaction),
                     canon("dp-enroll-complete-1", transaction, origin, token_id, epoch, label, kind)))


# ── the enrolled connection ──────────────────────────────────────────────────

def identity_proof(root: bytes, origin: str, token_id: str, epoch: str, nonce: str) -> str:
    """Identity proof v2: only the holder of this connection's trust key can answer."""
    return b64(_hmac(subkey(root, "identity"), canon("dp-identity-2", origin, token_id, epoch, nonce)))


def answer_mac(root: bytes, kind: str, origin: str, token_id: str, epoch: str, request_nonce: str,
               method_path: str, payload: str) -> str:
    """The MAC on one of DownloadPulse's answers to an enrolled extension."""
    return b64(_hmac(subkey(root, "d2e"),
                     canon("dp-d2e-1", kind, origin, token_id, epoch, request_nonce, method_path, payload)))


def seal_aad(op: str, origin: str, token_id: str, epoch: str, nonce: str, method_path: str, resource: str) -> bytes:
    return canon("dp-seal-1", op, origin, token_id, epoch, nonce, method_path, resource)


def seal(root: bytes, plaintext: bytes, aad: bytes) -> dict:
    """The extension's sealing (here for vectors and tests): a per-message key
    from a fresh 16-byte salt, a fresh 96-bit IV."""
    salt, iv = secrets.token_bytes(16), secrets.token_bytes(12)
    key = hkdf(root, SUBKEY_PREFIX + "seal", 32, salt=salt)
    return {"salt": b64(salt), "iv": b64(iv), "ct": b64(AESGCM(key).encrypt(iv, plaintext, aad))}


def open_sealed(root: bytes, envelope: object, aad: bytes) -> bytes:
    if not isinstance(envelope, dict):
        raise TrustRefused()
    salt, iv, ct = unb64(envelope.get("salt"), 16), unb64(envelope.get("iv"), 12), unb64(envelope.get("ct"))
    if len(ct) < 16:
        raise TrustRefused()
    try:
        return AESGCM(hkdf(root, SUBKEY_PREFIX + "seal", 32, salt=salt)).decrypt(iv, ct, aad)
    except Exception:  # noqa: BLE001 -- InvalidTag and every malformed input alike
        raise TrustRefused() from None


# ── single-use nonces for sealed requests (P3: in memory, so a restart refuses all) ──

class NonceStore:
    def __init__(self, clock=time.monotonic):
        self._issued: dict[str, tuple[str, str, float]] = {}
        self.clock = clock

    def _purge(self, now: float) -> None:
        for nonce, (_t, _e, expires) in tuple(self._issued.items()):
            if expires <= now:
                del self._issued[nonce]

    def issue(self, token_id: str, epoch: str) -> str:
        now = self.clock()
        self._purge(now)
        # Oldest first: the dict keeps issue order (equal expiry times never reorder it).
        mine = [nonce for nonce, (t, _e, _x) in self._issued.items() if t == token_id]
        for nonce in mine[:max(0, len(mine) - NONCES_PER_TOKEN + 1)]:
            del self._issued[nonce]
        nonce = identifier()
        self._issued[nonce] = (token_id, epoch, now + NONCE_SECONDS)
        return nonce

    def consume(self, nonce: object, token_id: str, epoch: str) -> bool:
        """Pop ``nonce`` if this connection and epoch were issued it and it is
        still fresh. Popped whatever the outcome, so it is never tried twice."""
        if not isinstance(nonce, str):
            return False
        entry = self._issued.pop(nonce, None)
        return (entry is not None and entry[0] == token_id and entry[1] == epoch
                and entry[2] > self.clock())

    def forget(self, token_id: str) -> None:
        for nonce, (t, _e, _x) in tuple(self._issued.items()):
            if t == token_id:
                del self._issued[nonce]


nonces = NonceStore()


def new_epoch() -> str:
    return identifier()


def new_key_pair() -> tuple[X25519PrivateKey, str]:
    private = X25519PrivateKey.generate()
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    return private, b64(private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))


# ── the wrapping key (B2): trust keys at rest ────────────────────────────────

WRAP_FILE = "browser-trust.key"
_WRAP_MAGIC = b"DPTWK1\n"
_WRAP_PREFIX = "w1."
_O_BINARY = getattr(os, "O_BINARY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def wrapping_key_path() -> Path:
    """Beside the live database, in the data root: never the Backup Folder, and
    never a name any backup copies (``services.backup``: the database,
    ``config.json``, ``avatar.*``)."""
    from db import database
    return Path(database.DB_PATH).parent / WRAP_FILE


_FILE_SHARE_READ, _FILE_SHARE_WRITE = 0x1, 0x2      # Win32 constants (_winapi does not export them)


def _windows_open_error(path: Path) -> int:
    """Why Windows refused to open ``path``, as a Windows error code. os.open
    goes through the C runtime, which keeps only errno: a sharing violation
    (another program holding the file open, such as a scanner) and a denial
    both arrive as EACCES with no winerror (S1-W, 1.0.16 qualification). The
    same open through CreateFileW names it: 32/33 a moment's state, 5 the
    file's. Opened now after all: the refusal was momentary (32)."""
    import _winapi
    try:
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ,
                                    _FILE_SHARE_READ | _FILE_SHARE_WRITE, 0,
                                    _winapi.OPEN_EXISTING, 0, 0)
    except OSError as exc:
        return getattr(exc, "winerror", None) or 0
    _winapi.CloseHandle(handle)
    return 32


def _open_key(path: Path) -> int:
    try:
        return os.open(str(path), os.O_RDONLY | _O_BINARY | _O_NOFOLLOW)
    except PermissionError as exc:
        if os.name != "nt" or getattr(exc, "winerror", None) is not None:
            raise
        exc.winerror = _windows_open_error(path) or None
        raise


def _read_key(fd: int) -> bytes:
    """The read, on a handle already open for reading. On Windows another
    program's byte-range lock (LockFileEx, as backup and scanning tools take)
    refuses it, and the C runtime again keeps only EACCES: on this handle that
    can only be ERROR_LOCK_VIOLATION (33), a moment's state (S1-W, 1.0.16)."""
    try:
        return os.read(fd, len(_WRAP_MAGIC) + 33)
    except PermissionError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) is None:
            exc.winerror = 33
        raise


def _read_wrapping_key(path: Path) -> bytes:
    """The key, or FileNotFoundError, or TrustUnavailable for anything else: a
    link, another owner, access beyond the owner (POSIX), or not exactly the
    magic and 32 bytes."""
    fd = _open_key(path)
    try:
        info = os.fstat(fd)
        if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise TrustUnavailable()
        data = _read_key(fd)
    finally:
        os.close(fd)
    if len(data) != len(_WRAP_MAGIC) + 32 or not data.startswith(_WRAP_MAGIC):
        raise TrustUnavailable()
    return data[len(_WRAP_MAGIC):]


def wrapping_key(*, create: bool) -> bytes:
    """This installation's wrapping key. ``create``: made on first need (the
    first secured connection), exclusively and atomically -- written whole to
    a private scratch file, then linked to its name, which never replaces one
    already there: two enrollments at once agree on whichever came first. A
    file that exists but cannot be read is never replaced: TrustUnavailable
    (TrustBusy for a transient failure, which says nothing about the file)."""
    path = wrapping_key_path()
    try:
        key = _read_wrapping_key(path)
        _discard_stale_scratch(path)
        return key
    except FileNotFoundError:
        if not create:
            raise TrustUnavailable() from None
    except OSError as exc:
        raise _failure(exc) from None
    scratch = path.with_name(f".{WRAP_FILE}.{uuid.uuid4().hex}")
    try:
        fd = os.open(str(scratch), os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY | _O_NOFOLLOW, 0o600)
        try:
            os.write(fd, _WRAP_MAGIC + secrets.token_bytes(32))
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(str(scratch), str(path))
        except FileExistsError:
            pass                                  # another enrollment's key came first: that one
        if os.name == "posix":
            directory = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except OSError as exc:
        raise _failure(exc) from None
    finally:
        try:
            scratch.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        key = _read_wrapping_key(path)
    except OSError as exc:
        raise _failure(exc) from None
    _discard_stale_scratch(path, always=True)
    return key


_swept: set[str] = set()


def _discard_stale_scratch(path: Path, *, always: bool = False) -> None:
    """A scratch copy a crash (or a Windows sharing violation) left between
    the link and its unlink would be a second copy of the key: removed once
    it is a minute old, so no creation still under way loses its own (G9
    corrective review F-2, NC-1). Swept after every creation and once per
    process on the first read of an existing key, so one per-request glob
    is never paid."""
    if not always and str(path) in _swept:
        return
    _swept.add(str(path))
    now = time.time()
    for stale in path.parent.glob(f".{WRAP_FILE}.*"):
        try:
            if now - stale.lstat().st_mtime > 60:
                stale.unlink()
        except OSError:
            pass


def _wrap_aad(token_id: str, epoch: str) -> bytes:
    return canon("dp-trust-wrap-1", token_id, epoch)


def wrap_trust(token_id: str, epoch: str, root: bytes) -> str:
    """``root`` as stored: encrypted under the wrapping key, bound to its
    connection and epoch (``w1.<iv>.<ciphertext>``)."""
    iv = secrets.token_bytes(12)
    sealed = AESGCM(wrapping_key(create=True)).encrypt(iv, bytes(root), _wrap_aad(str(token_id), str(epoch)))
    return f"{_WRAP_PREFIX}{b64(iv)}.{b64(sealed)}"


def unwrap_trust(token_id: str, epoch: str, stored: object) -> bytes:
    """The trust key ``stored`` holds for this connection at this epoch, or
    TrustUnavailable: nothing stored, not wrapped, wrapped under another key,
    for another connection or epoch, or no readable wrapping key."""
    if not isinstance(stored, str) or not stored.startswith(_WRAP_PREFIX):
        raise TrustUnavailable()
    parts = stored[len(_WRAP_PREFIX):].split(".")
    if len(parts) != 2:
        raise TrustUnavailable()
    try:
        iv, sealed = unb64(parts[0], 12), unb64(parts[1], 48)
    except TrustRefused:
        raise TrustUnavailable() from None
    try:
        root = AESGCM(wrapping_key(create=False)).decrypt(iv, sealed, _wrap_aad(str(token_id), str(epoch)))
    except (TrustUnavailable, TrustBusy):
        raise
    except Exception:  # noqa: BLE001 -- InvalidTag: another key, connection or epoch
        raise TrustUnavailable() from None
    if len(root) != 32:
        raise TrustUnavailable()
    return root
