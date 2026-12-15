"""AUDIT-1.0.16 AC-01: the secure connection's protocol (auth.browser_trust) and
its exchange's state machine (auth.browser_pairing), without a server.

The expected values come from ``fixtures/trust-vectors.json``, generated once
from the specification by ``fixtures/trust_vectors_generate.py`` -- which
imports nothing of DownloadPulse's -- and shared byte for byte with the
extension's own tests (test/unit/trust.test.ts).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from auth import browser_trust as trust
from auth.browser_pairing import PairingRefused, PairingStore

V = json.loads((Path(__file__).parent / "fixtures" / "trust-vectors.json").read_text(encoding="utf-8"))


def _agreement() -> trust.Agreement:
    private = X25519PrivateKey.from_private_bytes(bytes.fromhex(V["downloadpulse_private_hex"]))
    return trust.agree(private, V["downloadpulse_key"], V["extension_key"], start=False,
                       own_device=V["downloadpulse_device"], peer_device=V["extension_device"],
                       transaction=V["transaction"])


def test_downloadpulse_matches_the_specifications_vectors():
    a = _agreement()
    assert trust.start_content(V["start_content"]) == V["start_content"]
    assert trust.commitment(V["downloadpulse_key"], V["start_content"]) == V["commitment"]
    assert list(trust.sas_numbers(a)) == V["sas"]
    assert trust.key_macs(a, start=False) == V["downloadpulse_mac"]
    assert trust.verify_key_macs(a, V["extension_mac"], start=True)
    assert not trust.verify_key_macs(a, V["downloadpulse_mac"], start=True)      # its own MAC reflected
    root = trust.trust_root(a)
    assert root.hex() == V["root_hex"]
    assert trust.completion_mac(root, V["transaction"], V["origin"], V["token_id"], V["epoch"], V["label"],
                                "pairing") == V["complete_pairing"]
    assert trust.completion_mac(root, V["transaction"], V["origin"], V["token_id"], V["epoch"], V["label"],
                                "upgrade") == V["complete_upgrade"]
    assert trust.identity_proof(root, V["origin"], V["token_id"], V["epoch"], V["nonce"]) == V["identity_proof"]
    answer = V["answer"]
    assert trust.answer_mac(root, answer["kind"], V["origin"], V["token_id"], V["epoch"], V["nonce"],
                            answer["method_path"], answer["payload"]) == answer["mac"]
    sealed = V["seal"]
    aad = trust.seal_aad(*sealed["aad"][1:])
    assert trust.open_sealed(root, sealed, aad).decode() == sealed["plaintext"]


def test_a_sealed_body_opens_only_under_its_own_binding():
    root, sealed = bytes.fromhex(V["root_hex"]), V["seal"]
    for index in range(1, len(sealed["aad"])):
        items = list(sealed["aad"][1:])
        items[index - 1] += "x"
        with pytest.raises(trust.TrustRefused):
            trust.open_sealed(root, sealed, trust.seal_aad(*items))
    with pytest.raises(trust.TrustRefused):
        trust.open_sealed(bytes(32), sealed, trust.seal_aad(*sealed["aad"][1:]))


def test_a_low_order_key_and_a_malformed_key_are_refused():
    private = X25519PrivateKey.generate()
    for peer in (trust.b64(bytes(32)), trust.b64(bytes([1]) + bytes(31)), "short", 7, None):
        with pytest.raises(trust.TrustRefused):
            trust.agree(private, "k", peer, start=False, own_device="d" * 22, peer_device="e" * 22, transaction="t" * 22)


def test_a_start_content_other_than_matrixs_is_refused():
    good = dict(V["start_content"])
    assert trust.start_content(good) == good
    for broken in ({**good, "method": "m.reciprocate.v1"}, {**good, "short_authentication_string": ["emoji"]},
                   {**good, "extra": 1}, {k: v for k, v in good.items() if k != "hashes"},
                   {**good, "transaction_id": "short"}, {**good, "from_device": "x" * 40}, [], "x"):
        with pytest.raises(trust.TrustRefused):
            trust.start_content(broken)


def test_nonces_are_single_use_bound_to_connection_and_epoch_and_expire():
    now = [1000.0]
    store = trust.NonceStore(clock=lambda: now[0])
    first = store.issue("token-a", "epoch-1")
    assert not store.consume(first, "token-b", "epoch-1")                         # another connection
    assert not store.consume(first, "token-a", "epoch-1")                         # popped by that attempt
    second = store.issue("token-a", "epoch-1")
    assert not store.consume(second, "token-a", "epoch-2")                        # a superseded epoch
    third = store.issue("token-a", "epoch-1")
    assert store.consume(third, "token-a", "epoch-1")
    assert not store.consume(third, "token-a", "epoch-1")                         # replayed
    late = store.issue("token-a", "epoch-1")
    now[0] += trust.NONCE_SECONDS
    assert not store.consume(late, "token-a", "epoch-1")                          # expired
    many = [store.issue("token-a", "epoch-1") for _ in range(trust.NONCES_PER_TOKEN + 3)]
    assert not store.consume(many[0], "token-a", "epoch-1")                       # evicted past the bound
    assert store.consume(many[-1], "token-a", "epoch-1")
    forgotten = store.issue("token-a", "epoch-1")
    store.forget("token-a")
    assert not store.consume(forgotten, "token-a", "epoch-1")
    # A restart is a new store: nothing issued before it is accepted.
    assert not trust.NonceStore().consume(store.issue("token-a", "epoch-1"), "token-a", "epoch-1")


def _extension():
    private = X25519PrivateKey.generate()
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    public = trust.b64(private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    content = trust.start_content({**V["start_content"], "transaction_id": trust.identifier(),
                                   "from_device": trust.identifier()})
    return private, public, content


@pytest.mark.asyncio
async def test_the_exchange_takes_one_key_and_one_mac_and_never_a_plaintext_token():
    store = PairingStore()
    private, public, content = _extension()
    pairing, device = await store.start("Firefox", "peer", enroll=content, origin=V["origin"])
    # Before its key: not in the window, and the older flow's routes never see it.
    assert await store.window_pending() == []
    with pytest.raises(PairingRefused):
        await store.pending(pairing.user_code)
    assert (await store.poll(device)).get("token") is None
    assert trust.commitment(pairing.exchange.accept_key, content) == pairing.exchange.commitment
    _, accept_key = await store.exchange_keys(device, public)
    listed = await store.window_pending()
    assert [item["kind"] for item in listed] == ["pairing"] and listed[0]["numbers"] == list(pairing.exchange.sas)
    assert "code" not in listed[0] and device not in json.dumps(listed)
    # A second key (grinding for other numbers) ends the exchange.
    with pytest.raises(PairingRefused):
        await store.exchange_keys(device, public)
    assert pairing.exchange.failed and await store.window_pending() == []
    assert (await store.confirm(device, {}))["status"] == "failed"


@pytest.mark.asyncio
async def test_a_wrong_mac_ends_the_exchange_and_a_changed_mac_is_never_accepted():
    store = PairingStore()
    private, public, content = _extension()
    pairing, device = await store.start("Firefox", "peer", enroll=content, origin=V["origin"])
    await store.exchange_keys(device, public)
    agreement = trust.agree(private, public, pairing.exchange.accept_key, start=True,
                            own_device=content["from_device"], peer_device=pairing.exchange.accept_device,
                            transaction=content["transaction_id"])
    good = trust.key_macs(agreement, start=True)
    # Pending until the window approves; the same MAC repeats; another one ends it.
    assert (await store.confirm(device, good))["status"] in {"pending", "slow_down"}
    pairing.last_poll = 0
    assert (await store.confirm(device, good))["status"] == "pending"
    assert (await store.confirm(device, {**good, "keys": good["mac"][next(iter(good["mac"]))]}))["status"] == "failed"
    # Not approvable once failed.
    with pytest.raises(PairingRefused):
        await store.window_answer(pairing.ref, True, "acct", "Firefox")

    store2 = PairingStore()
    private, public, content = _extension()
    pairing, device = await store2.start("Firefox", "peer", enroll=content, origin=V["origin"])
    await store2.exchange_keys(device, public)
    assert (await store2.confirm(device, {"mac": {}, "keys": "x"}))["status"] == "failed"


@pytest.mark.asyncio
async def test_a_secure_pairing_is_approved_only_once_its_numbers_exist_and_a_denial_issues_nothing():
    store = PairingStore()
    _, public, content = _extension()
    pairing, device = await store.start("Firefox", "peer", enroll=content, origin=V["origin"])
    with pytest.raises(PairingRefused):
        await store.window_answer(pairing.ref, True, "acct", "Firefox")         # no numbers yet
    await store.exchange_keys(device, public)
    await store.window_answer(pairing.ref, False, "acct", "Firefox")
    assert pairing.status == "denied" and pairing.token is None and pairing.token_id is None
    with pytest.raises(PairingRefused):
        await store.window_answer(pairing.ref, True, "acct", "Firefox")         # answered already


@pytest.mark.asyncio
async def test_an_upgrade_supersedes_the_one_before_and_cancel_ends_it():
    store = PairingStore()
    _, public, content = _extension()
    first = await store.start_upgrade("token-1", "acct", "Firefox", content, V["origin"], "peer")
    await store.exchange_keys(None, public, token_id="token-1")
    assert [item["ref"] for item in await store.window_pending()] == [first.ref]
    _, public2, content2 = _extension()
    second = await store.start_upgrade("token-1", "acct", "Firefox", content2, V["origin"], "peer")
    assert await store.window_pending() == []                                    # the first's prompt went with it
    with pytest.raises(PairingRefused):
        await store.window_answer(first.ref, True, "acct", "Firefox")
    await store.exchange_keys(None, public2, token_id="token-1")
    assert [item["ref"] for item in await store.window_pending()] == [second.ref]
    await store.cancel(None, token_id="token-1")
    assert await store.window_pending() == []
    assert (await store.confirm(None, {}, token_id="token-1"))["status"] == "expired"


def test_the_method_path_is_the_path_as_sent_percent_encoded_without_its_query():
    from types import SimpleNamespace
    from api.browser_routes import _method_path
    request = SimpleNamespace(method="POST", scope={"raw_path": b"/api/browser/v1/jobs/job%2F1/input?x=1"},
                              url=SimpleNamespace(path="/api/browser/v1/jobs/job/1/input"))
    assert _method_path(request) == "POST /api/browser/v1/jobs/job%2F1/input"
