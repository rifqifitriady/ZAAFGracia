"""The key grammar, the verifier and the set digest, against the vector the node reads too."""

from __future__ import annotations

import hashlib
import json
import random
import uuid
from pathlib import Path

import pytest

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


SET_ID = uuid.UUID("6f1c2b7e-3d4a-4e5f-8a9b-0c1d2e3f4a5b")


def test_verifier_key_aad_is_the_json_array_the_stored_data_was_bound_to() -> None:
    assert k.verifier_key_aad(SET_ID, "partners", 3) == b'["verifier-key","6f1c2b7e-3d4a-4e5f-8a9b-0c1d2e3f4a5b","partners",3]'


def test_verifier_key_aad_escapes_a_quote_in_the_key_set() -> None:
    aad = k.verifier_key_aad(SET_ID, 'a","b', 1)
    assert json.loads(aad) == ["verifier-key", str(SET_ID), 'a","b', 1]
    assert aad != k.verifier_key_aad(SET_ID, "a", 1)


def test_verifier_key_aad_refuses_a_non_uuid_set_id_or_a_non_int_version() -> None:
    with pytest.raises(TypeError):
        k.verifier_key_aad(str(SET_ID), "partners", 1)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        k.verifier_key_aad(SET_ID, "partners", True)
    with pytest.raises(TypeError):
        k.verifier_key_aad(SET_ID, "partners", "1")  # type: ignore[arg-type]


def test_generated_verifier_keys_are_32_random_bytes() -> None:
    first, second = k.generate_verifier_key(), k.generate_verifier_key()
    assert len(first) == k.VERIFIER_KEY_BYTES == 32
    assert first != second


def test_key_digest_is_the_sha256_of_the_verifier_key() -> None:
    vk = bytes(range(32))
    assert k.key_digest(vk) == hashlib.sha256(vk).digest()
    assert len(k.key_digest(vk)) == 32


def test_lookup_text_round_trips_and_refuses_other_spellings() -> None:
    lookup_id = bytes(range(10))
    text = k.lookup_text(lookup_id)
    assert len(text) == 16 and k.lookup_from_text(text) == lookup_id
    assert k.lookup_from_text(text.lower()) is None
    assert k.lookup_from_text(text[:-1]) is None


def test_mac_refuses_inputs_of_the_wrong_length() -> None:
    vk, lookup_id, secret = b"\x01" * 32, b"\x02" * 10, b"\x03" * 32
    assert len(k.mac(vk, lookup_id, secret)) == 32
    with pytest.raises(ValueError):
        k.mac(b"", lookup_id, secret)
    with pytest.raises(ValueError):
        k.mac(vk[:31], lookup_id, secret)
    with pytest.raises(ValueError):
        k.mac(vk, b"\x02" * 9, secret)
    with pytest.raises(ValueError):
        k.mac(vk, lookup_id, b"\x03" * 33)
