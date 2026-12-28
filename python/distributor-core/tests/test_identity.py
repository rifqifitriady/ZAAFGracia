"""The node identity from a client certificate: exactly one `zaaf://node/<id>` URI SAN (C2 spec §3.2)."""

from __future__ import annotations

import pytest
from certs import node_certificate_pem

from gateway_distributor.identity import REQUIRED_TLS_VERSION, IdentityInvalid, node_id_of, peer_identity


def test_one_node_uri_is_the_identity_and_other_sans_are_ignored() -> None:
    assert node_id_of(["zaaf://node/edge-1"]) == "edge-1"
    assert node_id_of(["spiffe://x/y", "zaaf://node/edge-1", "https://example.org"]) == "edge-1"
    assert node_id_of(["ZAAF://NODE/edge-1"]) == "edge-1", "scheme and host are compared without case"


@pytest.mark.parametrize(
    "uris",
    [
        [],
        ["spiffe://x/y"],
        ["zaaf://node/Edge-1"],  # the id is compared exactly: no case folding
        ["zaaf://node/edge-1/"],
        ["zaaf://node/"],
        ["zaaf://other/edge-1"],
        ["zaaf://node/edge-1", "zaaf://node/edge-2"],  # a second `zaaf:` URI of any shape
        ["zaaf://node/edge-1", "zaaf:x"],
    ],
)
def test_anything_else_is_not_an_identity(uris: list[str]) -> None:
    assert node_id_of(uris) is None


def test_the_peer_identity_reads_the_certificate_and_the_tls_version() -> None:
    pem = node_certificate_pem("edge-1")
    peer = peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"TLSv1.3"]})
    assert (peer.node_id, peer.tls_version) == ("edge-1", REQUIRED_TLS_VERSION)
    assert peer.serial == peer.serial.lower() and not peer.serial.startswith("0")
    assert peer_identity({"x509_pem_cert": [pem]}).tls_version is None
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"TLSv1.3", b"TLSv1.2"]}).tls_version is None
    for bad in ({}, {"x509_pem_cert": [pem, pem]}, {"x509_pem_cert": [b"not a certificate"]}):
        with pytest.raises(IdentityInvalid):
            peer_identity(bad)
