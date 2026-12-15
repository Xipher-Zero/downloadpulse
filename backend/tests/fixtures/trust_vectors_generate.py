"""Shared cross-language vectors for browser trust (AUDIT-1.0.16 AC-01).

Written from the protocol's specification (GATE2-DESIGN.md §18; Matrix
m.sas.v1, spec v1.19) with pyca primitives directly -- it imports nothing of
DownloadPulse's own, so the expected values are not the implementation's own
output. Both implementations (backend/auth/browser_trust.py and the
extension's src/shared/trust.ts) are tested against trust-vectors.json.

Run once to regenerate (deterministic: fixed keys, salts, IVs):
    python3 trust_vectors_generate.py > trust-vectors.json
"""
import base64
import hashlib
import hmac
import json
import struct

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


def ub64(data):
    return base64.b64encode(data).decode().rstrip("=")


def url64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def hk(ikm, info, n, salt=None):
    return HKDF(algorithm=hashes.SHA256(), length=n, salt=salt, info=info.encode()).derive(ikm)


def framed(*items):
    out = b""
    for item in items:
        raw = item.encode() if isinstance(item, str) else item
        out += struct.pack(">I", len(raw)) + raw
    return out


def mac(key, msg):
    return ub64(hmac.new(key, msg, hashlib.sha256).digest())


e_priv = bytes(range(1, 33))
d_priv = bytes(range(101, 133))
e_key = X25519PrivateKey.from_private_bytes(e_priv)
d_key = X25519PrivateKey.from_private_bytes(d_priv)
e_pub = ub64(e_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
d_pub = ub64(d_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
e_id, d_id, txn = url64(b"E" * 16), url64(b"D" * 16), url64(b"T" * 16)
content = {"v": 1, "method": "m.sas.v1", "key_agreement_protocols": ["curve25519-hkdf-sha256"], "hashes": ["sha256"],
           "message_authentication_codes": ["hkdf-hmac-sha256.v2"], "short_authentication_string": ["decimal"],
           "transaction_id": txn, "from_device": e_id}
canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
commitment = ub64(hashlib.sha256((d_pub + canonical).encode()).digest())
Z = e_key.exchange(d_key.public_key())
assert Z == d_key.exchange(e_key.public_key())
sas_info = "|".join(["DOWNLOADPULSE_BROWSER_SAS", "browser", e_id, e_pub, "downloadpulse", d_id, d_pub, txn])
b = hk(Z, sas_info, 6)
sas = [((b[0] << 5) | (b[1] >> 3)) + 1000, (((b[1] & 7) << 10) | (b[2] << 2) | (b[3] >> 6)) + 1000,
       (((b[3] & 63) << 7) | (b[4] >> 1)) + 1000]


def key_mac(owner_user, owner_dev, other_user, other_dev, own_pub):
    kid = "x25519:" + owner_dev
    base = "DOWNLOADPULSE_BROWSER_MAC" + owner_user + owner_dev + other_user + other_dev + txn
    return {"mac": {kid: mac(hk(Z, base + kid, 32), own_pub.encode())}, "keys": mac(hk(Z, base + "KEY_IDS", 32), kid.encode())}


mac_e = key_mac("browser", e_id, "downloadpulse", d_id, e_pub)
mac_d = key_mac("downloadpulse", d_id, "browser", e_id, d_pub)
root = hk(Z, "DOWNLOADPULSE_BROWSER_TRUST_ROOT|" + "|".join([e_id, e_pub, d_id, d_pub, txn]), 32)
sub = lambda purpose: hk(root, "DOWNLOADPULSE_BROWSER/1|" + purpose, 32)
origin, token_id, epoch, label = "http://127.0.0.1:8095", "00000000-0000-4000-8000-000000000001", url64(b"P" * 16), "Firefox on Linux"
raw_token = "dp_" + "A" * 43
release_iv = bytes(range(200, 212))
release = {"iv": ub64(release_iv), "ct": ub64(AESGCM(sub("token-release|" + txn)).encrypt(
    release_iv, raw_token.encode(), framed("dp-token-release-1", txn, origin, token_id, epoch)))}
complete_pairing = mac(sub("enroll-complete|" + txn), framed("dp-enroll-complete-1", txn, origin, token_id, epoch, label, "pairing"))
complete_upgrade = mac(sub("enroll-complete|" + txn), framed("dp-enroll-complete-1", txn, origin, token_id, epoch, label, "upgrade"))
nonce = url64(b"N" * 16)
identity = mac(sub("identity"), framed("dp-identity-2", origin, token_id, epoch, nonce))
payload = json.dumps({"accepted": True}, separators=(",", ":"))
method_path = "POST /api/browser/v1/jobs/job_1/input"
answer = mac(sub("d2e"), framed("dp-d2e-1", "input-verdict", origin, token_id, epoch, nonce, method_path, payload))
seal_salt, seal_iv = bytes(range(50, 66)), bytes(range(70, 82))
plaintext = json.dumps({"challenge_id": "ch-1", "generation": 3, "binding": "b", "method": "username_password",
                        "username": "u", "password": "p"}, separators=(",", ":"))
seal_aad_items = ["dp-seal-1", "jobs.input", origin, token_id, epoch, url64(b"I" * 16), method_path, "ch-1|3"]
seal_ct = AESGCM(hk(root, "DOWNLOADPULSE_BROWSER/1|seal", 32, salt=seal_salt)).encrypt(seal_iv, plaintext.encode(),
                                                                                         framed(*seal_aad_items))
print(json.dumps({
    "about": "AC-01 browser trust vectors; generated by trust_vectors_generate.py from the specification, independent of either implementation.",
    "extension_private_hex": e_priv.hex(), "downloadpulse_private_hex": d_priv.hex(),
    "extension_key": e_pub, "downloadpulse_key": d_pub, "extension_device": e_id, "downloadpulse_device": d_id,
    "transaction": txn, "start_content": content, "commitment": commitment, "sas": sas,
    "extension_mac": mac_e, "downloadpulse_mac": mac_d, "root_hex": root.hex(),
    "origin": origin, "token_id": token_id, "epoch": epoch, "label": label, "raw_token": raw_token,
    "token_release": release, "complete_pairing": complete_pairing, "complete_upgrade": complete_upgrade,
    "nonce": nonce, "identity_proof": identity,
    "answer": {"kind": "input-verdict", "method_path": method_path, "payload": payload, "mac": answer},
    "seal": {"salt": ub64(seal_salt), "iv": ub64(seal_iv), "aad": seal_aad_items, "plaintext": plaintext,
             "ct": ub64(seal_ct)},
}, indent=1))
