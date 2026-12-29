"""The key grammar, the verifier and the set digest, against the vector the node reads too."""

from __future__ import annotations

import json
import random
from pathlib import Path

from gateway_control import api_keys as k

VECTOR = json.loads((Path(__file__).resolve().parents[3] / "contracts/config/test-vectors/api-key-v1.json").read_text())


def test_keys_and_macs_match_the_shared_vector() -> None:
    for case in VECTOR["keys"]:
        lookup_id, secret = bytes.fromhex(case["lookup_id_hex"]), bytes.fromhex(case["secret_hex"])
        assert k.format_key(lookup_id, secret) == case["key"], case["name"]
        assert k.parse(case["key"]) == (lookup_id, secret), case["name"]
        assert k.mac(bytes.fromhex(case["verifier_key_hex"]), lookup_id, secret).hex() == case["mac_hex"], case["name"]


def test_every_rejected_spelling_is_refused() -> None:
    for case in VECTOR["rejected_keys"]:
        assert k.parse(case["key"]) is None, case["name"]


def test_set_digests_match_the_shared_vector() -> None:
    for case in VECTOR["sets"]:
        digest = k.set_digest(
            [k.DigestConsumer(c["id"], c["tenant"], tuple(c["scopes"]), tuple(c["roles"])) for c in case["consumers"]],
            {v["version"]: k.key_digest(bytes.fromhex(v["key_hex"])) for v in case["verifier_keys"]},
            [
                k.DigestCredential(bytes.fromhex(m["lookup_id_hex"]), m["vk_version"], bytes.fromhex(m["mac_hex"]), m["consumer"], m["expires_at"])
                for m in case["credentials"]
            ],
            {bytes.fromhex(t["lookup_id_hex"]): t["until"] for t in case["tombstones"]},
        )
        assert digest.hex() == case["sha256_hex"], case["name"]


def _digest_with(scopes: tuple[str, ...], roles: tuple[str, ...]) -> bytes:
    return k.set_digest([k.DigestConsumer("acme", "default", scopes, roles)], {}, [], {})


def test_scopes_and_roles_cannot_be_made_to_read_the_same() -> None:
    assert _digest_with(("a,b",), ()) != _digest_with(("a", "b"), ())
    assert _digest_with((), ("a,b",)) != _digest_with((), ("a", "b"))
    assert _digest_with(("-",), ()) != _digest_with((), ())
    assert _digest_with(("a",), ("b",)) != _digest_with(("b",), ("a",))


def test_the_digest_sees_scopes_and_roles_as_the_node_holds_them() -> None:
    assert _digest_with(("b", "a", "b"), ("y", "x")) == _digest_with(("a", "b"), ("x", "y"))


def test_generated_keys_have_the_documented_shape() -> None:
    seen = set()
    for _ in range(50):
        key = k.generate()
        assert len(key.text) == 73 and key.text.startswith("zgk1_") and "." not in key.text
        assert k.parse(key.text) == (key.lookup_id, key.secret)
        seen.add(key.text)
    assert len(seen) == 50


def test_a_random_corruption_is_never_parsed_as_the_same_key() -> None:
    rng = random.Random(7)
    key = k.generate().text
    for _ in range(500):
        position = rng.randrange(len(key))
        other = rng.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567_abc0.")
        mutated = key[:position] + other + key[position + 1 :]
        if mutated != key:
            parsed = k.parse(mutated)
            assert parsed is None or k.format_key(*parsed) == mutated  # a different key, never the same one spelled differently


def test_the_repr_of_a_new_key_hides_the_secret() -> None:
    key = k.generate()
    for shown in (repr(key), str(key), f"{key}", f"{key!r}"):
        assert k.b32encode(key.secret) not in shown
        assert key.secret.hex() not in shown
        assert key.text not in shown
