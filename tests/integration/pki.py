"""Throwaway certificates for the TLS end-to-end tests.

Everything is generated in memory per test session and written to pytest's
temporary directory. Nothing here is committed or reused outside the tests.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def _key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


@dataclass
class Issued:
    cert_file: Path
    key_file: Path

    @property
    def certificate(self) -> x509.Certificate:
        """The leaf (the first certificate of the file)."""
        return x509.load_pem_x509_certificate(self.cert_file.read_bytes())

    @property
    def cert_sha256(self) -> str:
        """SHA-256 of the leaf's DER form, lower-case hex: a `revoked` entry of a `client_cert` policy."""
        return hashlib.sha256(self.certificate.public_bytes(serialization.Encoding.DER)).hexdigest()

    @property
    def spki_sha256(self) -> str:
        """SHA-256 of the leaf's SubjectPublicKeyInfo: `spki_sha256` of a mapping or a revocation."""
        der = self.certificate.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        return hashlib.sha256(der).hexdigest()


class TestCa:
    """A private CA that issues leaf certificates into `directory`."""

    __test__ = False  # not a pytest test class

    def __init__(self, directory: Path, name: str = "ZAAF Gracia test CA", issuer: TestCa | None = None):
        """A root CA, or an intermediate CA signed by `issuer`."""
        self.directory = directory
        self.name = name
        self.issuer = issuer
        self.key = _key()
        now = dt.datetime.now(dt.timezone.utc)
        signer = issuer.key if issuer else self.key
        self.cert = (
            x509.CertificateBuilder()
            .subject_name(_name(name))
            .issuer_name(issuer.cert.subject if issuer else _name(name))
            .public_key(self.key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True, content_commitment=False, key_encipherment=False,
                    data_encipherment=False, key_agreement=False, key_cert_sign=True,
                    crl_sign=True, encipher_only=False, decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(self.key.public_key()), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), critical=False
            )
            .sign(signer, hashes.SHA256())
        )
        safe = name.replace(" ", "-").lower()
        self.ca_file = directory / f"{safe}.pem"
        self.ca_file.write_bytes(self.cert.public_bytes(serialization.Encoding.PEM))

    def intermediate(self, name: str) -> TestCa:
        """An intermediate CA signed by this one. Its leaves carry its own chain (see `chain_pem`)."""
        return TestCa(self.directory, name, issuer=self)

    @property
    def chain_pem(self) -> bytes:
        """This CA's certificate and its issuers' except the root, as a client presents them after its leaf."""
        if self.issuer is None:
            return b""
        return self.cert.public_bytes(serialization.Encoding.PEM) + self.issuer.chain_pem

    def issue(self, label: str, hostnames: list[str], *, expired: bool = False) -> Issued:
        """A server certificate for `hostnames` (DNS names or IP literals)."""
        key = _key()
        now = dt.datetime.now(dt.timezone.utc)
        if expired:
            not_before, not_after = now - dt.timedelta(days=2), now - dt.timedelta(days=1)
        else:
            not_before, not_after = now - dt.timedelta(minutes=5), now + dt.timedelta(days=1)
        sans: list[x509.GeneralName] = []
        for host in hostnames:
            try:
                sans.append(x509.IPAddress(ipaddress.ip_address(host)))
            except ValueError:
                sans.append(x509.DNSName(host))
        cert = (
            x509.CertificateBuilder()
            .subject_name(_name(hostnames[0]))
            .issuer_name(self.cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(not_before)
            .not_valid_after(not_after)
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            # Python 3.13+ verifies strictly (VERIFY_X509_STRICT) and requires these.
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), critical=False
            )
            .sign(self.key, hashes.SHA256())
        )
        issued = Issued(self.directory / f"{label}.crt", self.directory / f"{label}.key")
        issued.cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        issued.key_file.write_bytes(_key_pem(key))
        return issued

    def issue_client(
        self,
        label: str,
        uris: list[str],
        *,
        dns: list[str] | None = None,
        eku: str | None = "client",
        not_before: dt.datetime | None = None,
        not_after: dt.datetime | None = None,
        same_key_as: Issued | None = None,
    ) -> Issued:
        """A client certificate whose SANs are `uris` (node identities use
        `zaaf://node/<id>`) and `dns`, valid from `not_before` (default: 5 minutes
        ago) to `not_after` (default: in one day). `eku` is the extended key usage:
        `"client"`, `"server"` (a certificate that is no client certificate) or
        `None` (no extension). `same_key_as` renews a certificate: the new one
        carries the key of that one. A leaf of an intermediate CA is followed by
        the chain. The key file has mode 0600."""
        key = _key() if same_key_as is None else serialization.load_pem_private_key(same_key_as.key_file.read_bytes(), None)
        now = dt.datetime.now(dt.timezone.utc)
        sans: list[x509.GeneralName] = [x509.UniformResourceIdentifier(uri) for uri in uris]
        sans += [x509.DNSName(name) for name in dns or []]
        usages = {"client": ExtendedKeyUsageOID.CLIENT_AUTH, "server": ExtendedKeyUsageOID.SERVER_AUTH}
        builder = (
            x509.CertificateBuilder()
            .subject_name(_name(label))
            .issuer_name(self.cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(not_before or now - dt.timedelta(minutes=5))
            .not_valid_after(not_after or now + dt.timedelta(days=1))
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), critical=False)
        )
        if eku is not None:
            builder = builder.add_extension(x509.ExtendedKeyUsage([usages[eku]]), critical=False)
        if sans:
            builder = builder.add_extension(x509.SubjectAlternativeName(sans), critical=False)
        cert = builder.sign(self.key, hashes.SHA256())
        issued = Issued(self.directory / f"{label}.crt", self.directory / f"{label}.key")
        issued.cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + self.chain_pem)
        issued.key_file.write_bytes(_key_pem(key))
        issued.key_file.chmod(0o600)
        return issued

    def other_key(self, label: str) -> Path:
        """A fresh private key that matches no certificate."""
        path = self.directory / f"{label}.key"
        path.write_bytes(_key_pem(_key()))
        return path
