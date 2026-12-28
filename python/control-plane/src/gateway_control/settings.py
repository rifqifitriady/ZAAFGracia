"""The control-plane config file (spec §2): JSON, read once at startup, unknown keys rejected.

Every error is a `ConfigError` whose message names the key, never the value, so a DSN or a path
that holds a secret is not echoed.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import ssl
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg
from psycopg.conninfo import conninfo_to_dict

ROLES = ("viewer", "editor", "publisher", "admin")
ALGORITHMS = ("RS256", "ES256")
SET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
DEFAULT_LISTEN = "127.0.0.1:8470"
DEFAULT_DISTRIBUTOR_LISTEN = "127.0.0.1:8471"
DEFAULT_DISTRIBUTOR_HEALTH = "127.0.0.1:8472"


class ConfigError(Exception):
    """The config file cannot be used (exit 2)."""


@dataclass(frozen=True)
class OidcSettings:
    issuer: str
    audience: str
    discovery_url: str
    algorithms: tuple[str, ...]
    role_claim: tuple[str, ...]
    ca_file: Path | None


@dataclass(frozen=True)
class DistributorSettings:
    """The optional `distributor` section (C2): gRPC with a required client certificate, and a
    plain-HTTP health endpoint. Port 0 picks a free port (tests). Parsing checks only the section's
    shape; `check_distributor_files` checks the files, for the distributor command only."""

    host: str
    port: int
    tls_cert_file: Path
    tls_key_file: Path = field(repr=False)
    client_ca_file: Path
    health_host: str
    health_port: int


@dataclass(frozen=True)
class SecretsSettings:
    """The optional `secrets` section (E2a): key-encryption key files by id, and which one wraps new
    data keys. Older ids stay listed while rows still use them (rotation, `rewrap-secrets`)."""

    keks: dict[str, Path] = field(repr=False)  # key file paths stay out of any repr
    active: str


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    tls_cert_file: Path | None
    tls_key_file: Path | None = field(repr=False)
    dsn: str = field(repr=False)
    gatewayd: Path
    oidc: OidcSettings
    global_roles: dict[str, str]
    set_roles: dict[str, dict[str, str]]
    distributor: DistributorSettings | None = None
    secrets: SecretsSettings | None = None


def load_settings(path: Path) -> Settings:
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise ConfigError("config file cannot be read") from error
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError) as error:  # bad UTF-8, bad JSON, a huge number, nesting too deep
        raise ConfigError("config file is not valid JSON") from error
    return parse_settings(document)


def parse_settings(document: Any) -> Settings:
    try:
        return _parse_settings(document)
    except (TypeError, ValueError, OSError, RecursionError) as error:  # a check above missed a case: still exit 2
        raise ConfigError("config contains a value of the wrong type or form") from error


def _parse_settings(document: Any) -> Settings:
    top = _object(
        document, "config", {"listen", "database", "gatewayd", "oidc", "role_mapping", "distributor", "secrets"}, {"database", "gatewayd", "oidc"}
    )
    listen = _object(top.get("listen", {}), "listen", {"address", "tls_cert_file", "tls_key_file"})
    host, port = _listen_address(_string(listen.get("address", DEFAULT_LISTEN), "listen.address"))
    cert = _optional_file(listen.get("tls_cert_file"), "listen.tls_cert_file")
    key = _optional_file(listen.get("tls_key_file"), "listen.tls_key_file")
    if (cert is None) != (key is None):
        raise ConfigError("listen: tls_cert_file and tls_key_file must be set together")
    if cert is not None and key is not None:
        _check_tls_pair(cert, key)
    if not _is_loopback(host) and cert is None:
        raise ConfigError("listen.address: a non-loopback address needs listen.tls_cert_file and listen.tls_key_file")

    database = _object(top["database"], "database", {"dsn_file"}, {"dsn_file"})
    dsn = _read_dsn(Path(_string(database["dsn_file"], "database.dsn_file")))

    gatewayd = _object(top["gatewayd"], "gatewayd", {"binary"}, {"binary"})
    binary = Path(_string(gatewayd["binary"], "gatewayd.binary"))
    if not binary.is_absolute():
        raise ConfigError("gatewayd.binary: must be an absolute path")
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ConfigError("gatewayd.binary: must be an executable regular file")

    oidc = _oidc(top["oidc"])
    mapping = _object(top.get("role_mapping", {}), "role_mapping", {"global", "sets"})
    global_roles = _role_map(mapping.get("global", {}), "role_mapping.global")
    sets_raw = _object(mapping.get("sets", {}), "role_mapping.sets", None)
    set_roles: dict[str, dict[str, str]] = {}
    for name, value in sets_raw.items():
        if not SET_NAME_RE.fullmatch(name):
            raise ConfigError("role_mapping.sets: every key must be a deployment set name")
        set_roles[name] = _role_map(value, f"role_mapping.sets.{name}")
    return Settings(
        host=host,
        port=port,
        tls_cert_file=cert,
        tls_key_file=key,
        dsn=dsn,
        gatewayd=binary,
        oidc=oidc,
        global_roles=global_roles,
        set_roles=set_roles,
        distributor=_distributor(top["distributor"]) if "distributor" in top else None,
        secrets=_secrets(top["secrets"]) if "secrets" in top else None,
    )


def _distributor(value: Any) -> DistributorSettings:
    section = _object(
        value,
        "distributor",
        {"listen", "tls_cert_file", "tls_key_file", "client_ca_file", "health_address"},
        {"tls_cert_file", "tls_key_file", "client_ca_file"},
    )
    listen = _object(section.get("listen", {}), "distributor.listen", {"address"})
    host, port = _bind_address(listen.get("address", DEFAULT_DISTRIBUTOR_LISTEN), "distributor.listen.address")
    health_host, health_port = _bind_address(section.get("health_address", DEFAULT_DISTRIBUTOR_HEALTH), "distributor.health_address")
    cert = Path(_string(section["tls_cert_file"], "distributor.tls_cert_file"))
    key = Path(_string(section["tls_key_file"], "distributor.tls_key_file"))
    ca = Path(_string(section["client_ca_file"], "distributor.client_ca_file"))
    return DistributorSettings(host, port, cert, key, ca, health_host, health_port)


KEK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
KEK_BYTES = 32
MAX_KEKS = 8


def _secrets(value: Any) -> SecretsSettings:
    section = _object(value, "secrets", {"keks", "active"}, {"keks", "active"})
    raw = _object(section["keks"], "secrets.keks", None)
    if not 1 <= len(raw) <= MAX_KEKS:
        raise ConfigError(f"secrets.keks: must list 1 to {MAX_KEKS} key files")
    keks: dict[str, Path] = {}
    for kek_id, path in raw.items():
        if not KEK_ID_RE.fullmatch(kek_id):
            raise ConfigError("secrets.keks: every key must be a key id (lowercase letters, digits, hyphens)")
        keks[kek_id] = Path(_string(path, f"secrets.keks.{kek_id}"))
    active = _string(section["active"], "secrets.active")
    if active not in keks:
        raise ConfigError("secrets.active: must name one of secrets.keks")
    return SecretsSettings(keks, active)


def load_keks(settings: SecretsSettings) -> dict[str, bytes]:
    """Reads every key-encryption key. Each file must be a regular file, mode 0600 or 0400, owned by the
    user this process runs as, and exactly 32 bytes. Raises ConfigError naming the key id, never the path
    or any content."""
    return {kek_id: _read_kek(path, f"secrets.keks.{kek_id}") for kek_id, path in settings.keks.items()}


def _read_kek(path: Path, key: str) -> bytes:
    """One key file, checked on the open descriptor, so nothing can change between the checks and the read,
    and opened without following a symbolic link or waiting on a pipe (the key file is the root of every stored
    secret; the regular-file check below refuses a pipe or a device). An operating-system error carries the
    path, so it is caught, and the ConfigError is raised after the handler: it then has no cause and no
    context that could print the path."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOCTTY)  # a FIFO at the path must not block the open
    except (OSError, ValueError):
        fd = -1
    if fd < 0:
        raise ConfigError(f"{key}: cannot be read")
    data: bytes | None = None
    try:
        try:
            info = os.fstat(fd)
        except OSError:
            info = None
        if info is None:
            raise ConfigError(f"{key}: cannot be read")
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError(f"{key}: must be a regular file")
        if stat.S_IMODE(info.st_mode) not in (0o600, 0o400):
            raise ConfigError(f"{key}: mode must be 0600 or 0400")
        if info.st_uid != os.geteuid():
            raise ConfigError(f"{key}: must be owned by the user this process runs as")
        try:
            data = os.read(fd, KEK_BYTES + 1)
        except OSError:
            data = None
    finally:
        os.close(fd)
    if data is None:
        raise ConfigError(f"{key}: cannot be read")
    if len(data) != KEK_BYTES:
        raise ConfigError(f"{key}: must hold exactly 32 bytes")
    return data


def check_distributor_files(settings: DistributorSettings) -> None:
    """The distributor's own file checks, run only by `gateway-control distributor` before it starts
    (spec §7.1: `serve` ignores the section, so a file only the distributor uses, owned by another
    account or with a bad mode, never stops the Admin API). Raises ConfigError (exit 2)."""
    try:
        _optional_file(str(settings.tls_cert_file), "distributor.tls_cert_file")
        _optional_file(str(settings.client_ca_file), "distributor.client_ca_file")
        _private_file(settings.tls_key_file, "distributor.tls_key_file")
        _check_tls_pair(settings.tls_cert_file, settings.tls_key_file, "distributor.tls_cert_file and distributor.tls_key_file")
        _check_ca_file(settings.client_ca_file, "distributor.client_ca_file")
    except (TypeError, ValueError, OSError, RecursionError) as error:
        raise ConfigError("distributor: a file has the wrong type or form") from error


def _bind_address(value: Any, key: str) -> tuple[str, int]:
    """HOST:PORT with a port from 0 (any free port) to 65535; an IPv6 host is a literal in brackets
    (`[::1]:8471`). Returns the bare host."""
    text = _string(value, key)
    host, sep, port_text = text.rpartition(":")
    bracketed = host.startswith("[") and host.endswith("]")
    if bracketed:
        host = host[1:-1]
    if (
        not sep
        or not host
        or not (port_text.isascii() and port_text.isdigit())
        or int(port_text) > 65535
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text)
        # A bare `::1:8471` is ambiguous, and `[name]` is not a literal.
        or not (_is_ipv6(host) if bracketed else ":" not in host)
    ):
        raise ConfigError(f"{key}: must be HOST:PORT with a port from 0 to 65535, an IPv6 host in brackets")
    return host, int(port_text)


def _is_ipv6(host: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(host), ipaddress.IPv6Address)
    except ValueError:
        return False


def _private_file(path: Path, key: str) -> None:
    """A regular file with mode 0600 or 0400 (private keys)."""
    try:
        info = path.stat()
    except (OSError, ValueError) as error:
        raise ConfigError(f"{key}: cannot be read") from error
    if not stat.S_ISREG(info.st_mode):
        raise ConfigError(f"{key}: must be a regular file")
    if stat.S_IMODE(info.st_mode) not in (0o600, 0o400):
        raise ConfigError(f"{key}: mode must be 0600 or 0400")


def _oidc(value: Any) -> OidcSettings:
    oidc = _object(
        value,
        "oidc",
        {"issuer", "audience", "discovery_url", "algorithms", "role_claim", "ca_file"},
        {"issuer", "audience", "role_claim"},
    )
    issuer = _https_url(oidc["issuer"], "oidc.issuer")
    audience = _string(oidc["audience"], "oidc.audience")
    default_discovery = issuer.rstrip("/") + "/.well-known/openid-configuration"
    discovery_url = _https_url(oidc.get("discovery_url", default_discovery), "oidc.discovery_url")
    algorithms = oidc.get("algorithms", list(ALGORITHMS))
    if (
        not isinstance(algorithms, list)
        or not algorithms
        or not all(isinstance(alg, str) and alg in ALGORITHMS for alg in algorithms)
        or len(set(algorithms)) != len(algorithms)
    ):
        raise ConfigError('oidc.algorithms: must be a non-empty subset of ["RS256", "ES256"]')
    role_claim = oidc["role_claim"]
    if not isinstance(role_claim, list) or not role_claim or not all(isinstance(k, str) and k for k in role_claim):
        raise ConfigError("oidc.role_claim: must be a non-empty list of object keys")
    ca_file = _optional_file(oidc.get("ca_file"), "oidc.ca_file")
    if ca_file is not None:
        _check_ca_file(ca_file)
    return OidcSettings(issuer, audience, discovery_url, tuple(algorithms), tuple(role_claim), ca_file)


def _object(value: Any, key: str, allowed: set[str] | None, required: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{key}: must be an object")
    if allowed is not None:
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise ConfigError(f"{key}: unknown key {unknown[0]!r}")
    missing = sorted((required or set()) - set(value))
    if missing:
        raise ConfigError(f"{key}: missing key {missing[0]!r}")
    return value


def _string(value: Any, key: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{key}: must be a non-empty string")
    return value


HOST_RE = re.compile(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*\.?")


def is_valid_https_url(text: str) -> bool:
    """True for an `https://` URL with a usable host and, if given, a port from 1 to 65535.

    Never raises: a malformed URL (bad IPv6 literal, non-numeric or out-of-range port, empty DNS
    label, whitespace or control characters) is simply not valid."""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return False
    try:
        parts = urlsplit(text)
        host, port = parts.hostname, parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or not host:
        return False
    if port is not None and not 1 <= port <= 65535:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    return HOST_RE.fullmatch(ascii_host) is not None


def _https_url(value: Any, key: str) -> str:
    text = _string(value, key)
    if not is_valid_https_url(text):
        raise ConfigError(f"{key}: must be an https:// URL with a host and a port from 1 to 65535")
    return text


def _listen_address(address: str) -> tuple[str, int]:
    host, sep, port_text = address.rpartition(":")
    if not sep or not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        raise ConfigError("listen.address: must be HOST:PORT with a port from 1 to 65535")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        raise ConfigError("listen.address: must be HOST:PORT with a port from 1 to 65535")
    return host, int(port_text)


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _optional_file(value: Any, key: str) -> Path | None:
    if value is None:
        return None
    path = Path(_string(value, key))
    if not path.is_file() or not os.access(path, os.R_OK):
        raise ConfigError(f"{key}: must be a readable file")
    return path


def _check_ca_file(path: Path, key: str = "oidc.ca_file") -> None:
    try:
        ssl.create_default_context(cafile=str(path))
    except (ssl.SSLError, OSError, ValueError) as error:
        raise ConfigError(f"{key}: must be a PEM certificate bundle") from error


def _check_tls_pair(cert: Path, key: Path, name: str = "listen.tls_cert_file and listen.tls_key_file") -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(str(cert), str(key), password=lambda: b"")  # never prompt for a passphrase
    except (ssl.SSLError, OSError, ValueError) as error:
        raise ConfigError(f"{name}: must be a PEM certificate and its private key") from error


def _read_dsn(path: Path) -> str:
    try:
        info = path.stat()
    except (OSError, ValueError) as error:
        raise ConfigError("database.dsn_file: cannot be read") from error
    if not stat.S_ISREG(info.st_mode):
        raise ConfigError("database.dsn_file: must be a regular file")
    if stat.S_IMODE(info.st_mode) not in (0o600, 0o400):
        raise ConfigError("database.dsn_file: mode must be 0600 or 0400")
    try:
        dsn = path.read_text("utf-8").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise ConfigError("database.dsn_file: cannot be read") from error
    if not dsn:
        raise ConfigError("database.dsn_file: is empty")
    try:
        conninfo_to_dict(dsn)
    except psycopg.ProgrammingError as error:  # libpq's message quotes the text, so it is not passed on
        raise ConfigError("database.dsn_file: is not a valid connection string") from error
    return dsn


def _role_map(value: Any, key: str) -> dict[str, str]:
    mapping = _object(value, key, None)
    for claim_value, role in mapping.items():
        if role not in ROLES:
            raise ConfigError(f"{key}: roles must be one of viewer, editor, publisher, admin")
        if not claim_value:
            raise ConfigError(f"{key}: claim values must not be empty")
    return dict(mapping)
