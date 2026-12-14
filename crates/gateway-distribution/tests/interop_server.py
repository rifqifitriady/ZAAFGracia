"""grpc.aio mTLS server for `tests/interop.rs` (C2 spec §4 proof).

Usage: interop_server.py DIRECTORY [keepalive]. Writes a CA, a server certificate for 127.0.0.1, a node
certificate with URI SAN zaaf://node/interop-1 and a node certificate from an untrusted CA into
DIRECTORY, starts `ConfigurationService.Connect` on 127.0.0.1:0 and prints one JSON line with the
port. Messages are raw protobuf bytes, so no generated code is needed: every received message is
reported on stdout as hex and answered with ControlMessage{heartbeat{sequence: n}}.

`keepalive` adds the distributor's keepalive options (`gateway_control/distributor/server.py`) with
a 200 ms PING interval and a 1 s timeout, so a node that does not answer PINGs is cut within about
a second, and a server that took the node's PINGs as abuse would send GOAWAY `too_many_pings`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import json
import sys
from pathlib import Path

import grpc
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

METHOD = "/gateway.control.v1.ConfigurationService/Connect"


def varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def heartbeat(sequence: int) -> bytes:
    inner = b"\x08" + varint(sequence)
    return b"\x12" + varint(len(inner)) + inner


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _pem_key(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def _ca(cn: str) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(_name(cn)).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return key, cert


def _leaf(ca_key, ca_cert, san: x509.GeneralName, usage) -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder().subject_name(_name("leaf")).issuer_name(ca_cert.subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([san]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM), _pem_key(key)


def write_pki(directory: Path) -> None:
    ca_key, ca_cert = _ca("interop CA")
    other_key, other_cert = _ca("untrusted CA")
    (directory / "ca.pem").write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    files = {
        "server": _leaf(ca_key, ca_cert, x509.IPAddress(ipaddress.ip_address("127.0.0.1")), ExtendedKeyUsageOID.SERVER_AUTH),
        "node": _leaf(ca_key, ca_cert, x509.UniformResourceIdentifier("zaaf://node/interop-1"), ExtendedKeyUsageOID.CLIENT_AUTH),
        "stranger": _leaf(other_key, other_cert, x509.UniformResourceIdentifier("zaaf://node/interop-1"), ExtendedKeyUsageOID.CLIENT_AUTH),
    }
    for label, (cert, key) in files.items():
        (directory / f"{label}.crt").write_bytes(cert)
        (directory / f"{label}.key").write_bytes(key)


async def connect(requests, context: grpc.aio.ServicerContext):
    auth = context.auth_context()
    pem = auth["x509_pem_cert"][0]
    cert = x509.load_pem_x509_certificate(pem)
    uris = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
        x509.UniformResourceIdentifier
    )
    print(json.dumps({"event": "peer", "uris": uris}), flush=True)
    sequence = 0
    async for message in requests:
        sequence += 1
        print(json.dumps({"event": "received", "hex": message.hex()}), flush=True)
        yield heartbeat(sequence)


KEEPALIVE_OPTIONS = [
    ("grpc.keepalive_time_ms", 200),
    ("grpc.keepalive_timeout_ms", 1000),
    ("grpc.http2.ping_timeout_ms", 1000),
    ("grpc.http2.max_pings_without_data", 0),
]


async def main(directory: Path, mode: str) -> None:
    write_pki(directory)
    server = grpc.aio.server(options=KEEPALIVE_OPTIONS if mode == "keepalive" else None)
    handler = grpc.method_handlers_generic_handler(
        "gateway.control.v1.ConfigurationService", {"Connect": grpc.stream_stream_rpc_method_handler(connect)}
    )
    server.add_generic_rpc_handlers((handler,))
    credentials = grpc.ssl_server_credentials(
        [((directory / "server.key").read_bytes(), (directory / "server.crt").read_bytes())],
        root_certificates=(directory / "ca.pem").read_bytes(),
        require_client_auth=True,
    )
    port = server.add_secure_port("127.0.0.1:0", credentials)
    await server.start()
    print(json.dumps({"event": "listening", "port": port}), flush=True)
    await server.wait_for_termination()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), sys.argv[2] if len(sys.argv) > 2 else ""))
