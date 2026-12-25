"""Spike S3 (E2a pre-coding items O5 and O6): facts the secret store, the publish pins and the
distributor depend on, shown once and kept as regression tests."""

from __future__ import annotations

import hashlib
import os
import socket
import ssl
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import RunningDistributor, execute, insert_set, rows
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pki import Issued, TestCa


def test_aes_gcm_binds_the_associated_data() -> None:
    key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    sealed = AESGCM(key).encrypt(nonce, b"value", b"set|secret|1|tls_private_key")
    assert AESGCM(key).decrypt(nonce, sealed, b"set|secret|1|tls_private_key") == b"value"
    with pytest.raises(InvalidTag):
        AESGCM(key).decrypt(nonce, sealed, b"set|other|1|tls_private_key")
    with pytest.raises(InvalidTag):
        AESGCM(AESGCM.generate_key(bit_length=256)).decrypt(nonce, sealed, b"set|secret|1|tls_private_key")


def test_a_key_file_owner_check_is_possible(tmp_path: Path) -> None:
    path = tmp_path / "kek"
    path.write_bytes(os.urandom(32))
    path.chmod(0o400)
    info = path.stat()
    assert stat.S_IMODE(info.st_mode) == 0o400
    assert info.st_uid == os.geteuid()


def test_two_revisions_may_have_the_same_content(database: str) -> None:
    """O6, first half: the revision table has no uniqueness on content, so a publish whose only
    change is its secret pins can be stored as a new generation with the same document."""
    set_id = insert_set(database, "assumptions")
    document = b'{"kind":"x"}'
    for generation in (1, 2):
        execute(
            database,
            """INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version)
               VALUES (%s, %s, %s, %s, 'tester', 0)""",
            (set_id, generation, hashlib.sha256(document).digest(), document),
        )
    stored = rows(database, "SELECT generation, content_sha256 FROM revisions WHERE set_id = %s ORDER BY generation", (set_id,))
    assert [row[0] for row in stored] == [1, 2]
    assert stored[0][1] == stored[1][1]


def _handshake(port: int, ca: TestCa, node: Issued, *, maximum: ssl.TLSVersion | None, minimum: ssl.TLSVersion | None = None) -> str | None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(str(ca.ca_file))
    context.load_cert_chain(str(node.cert_file), str(node.key_file))
    context.check_hostname = False
    if maximum is not None:
        context.maximum_version = maximum
    if minimum is not None:
        context.minimum_version = minimum
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw, context.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
            return tls.version()
    except (ssl.SSLError, OSError):
        return None


def test_the_distributor_tls_versions(
    start_distributor: Callable[..., RunningDistributor], test_ca: TestCa
) -> None:
    """O5: which versions the distributor's gRPC server negotiates. Both outcomes are printed and
    recorded; only the 1.3 handshake is asserted (grpcio has no minimum-version setting, so a 1.2 client
    is expected to connect, and Task 15 holds secrets back on such a stream)."""
    running = start_distributor()
    node = test_ca.issue_client("s3-node", ["zaaf://node/s3-node"])
    tls13 = _handshake(running.port, test_ca, node, maximum=None, minimum=ssl.TLSVersion.TLSv1_3)
    tls12 = _handshake(running.port, test_ca, node, maximum=ssl.TLSVersion.TLSv1_2)
    print(f"S3.tls: tls13={tls13} tls12_only_client={tls12}")
    assert tls13 == "TLSv1.3"


def test_the_auth_context_of_a_stream_names_the_tls_version(
    start_distributor: Callable[..., RunningDistributor], connect_node: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """O5, second half, and the base of decision D-D on the distributor side (Task 15): the property
    list grpcio gives a server handler for a stream holds the negotiated protocol version. The spike wraps
    `peer_identity`, which the distributor calls first on every stream, and copies what it was given. The
    node is not registered, so the distributor refuses the stream after that call; that is enough."""
    from gateway_control.distributor import server as server_module

    seen: dict[str, list[bytes]] = {}
    real = server_module.peer_identity

    def spy(auth_context: Any) -> Any:
        seen.update({key: [bytes(value) for value in values] for key, values in auth_context.items()})
        return real(auth_context)

    monkeypatch.setattr(server_module, "peer_identity", spy)
    running = start_distributor()
    connect_node(running, "s3-node")
    deadline = time.monotonic() + 10
    while not seen:
        assert time.monotonic() < deadline, "the distributor never read an auth context"
        time.sleep(0.05)
    print(f"S3.auth_context_keys: {sorted(seen)}")
    assert seen.get("ssl_tls_version") == [b"TLSv1.3"], "the auth context does not name the TLS version: D-D cannot be enforced on the distributor (see the rule below)"
