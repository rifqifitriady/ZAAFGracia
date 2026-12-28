"""Throwaway certificates for the TLS tests, made with the `openssl` command at test time.

Nothing is committed and nothing outlives the test's temporary directory. A missing `openssl` fails
the test with a clear message instead of skipping it, so the TLS checks cannot be silently absent.
"""

from __future__ import annotations

import shutil
import ssl
import subprocess
from dataclasses import dataclass
from pathlib import Path


def _openssl(*args: str) -> None:
    binary = shutil.which("openssl")
    assert binary is not None, "the TLS tests need the openssl command on PATH"
    subprocess.run([binary, *args], check=True, capture_output=True)


@dataclass(frozen=True)
class Ca:
    cert: Path
    key: Path


def make_ca(directory: Path, name: str) -> Ca:
    directory.mkdir(parents=True, exist_ok=True)
    cert, key = directory / f"{name}.crt", directory / f"{name}.key"
    _openssl(
        "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
        "-keyout", str(key), "-out", str(cert), "-subj", f"/CN={name}",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign",
    )  # fmt: skip
    return Ca(cert, key)


def server_context(directory: Path, ca: Ca) -> ssl.SSLContext:
    """A server context whose certificate names 127.0.0.1 and localhost and is signed by `ca`."""
    key, request, cert, extensions = (directory / n for n in ("server.key", "server.csr", "server.crt", "server.ext"))
    extensions.write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\nextendedKeyUsage=serverAuth\n")
    _openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", str(key), "-out", str(request), "-subj", "/CN=localhost")
    _openssl(
        "x509", "-req", "-in", str(request), "-CA", str(ca.cert), "-CAkey", str(ca.key), "-CAcreateserial",
        "-out", str(cert), "-days", "1", "-extfile", str(extensions),
    )  # fmt: skip
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    return context
