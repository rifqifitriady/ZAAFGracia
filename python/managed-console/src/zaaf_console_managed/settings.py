"""The console server's config file (spec §5.1): JSON, read once, unknown keys rejected.

`ConfigError` is a bad shape or value (exit 2). `FileUnusable` is a file, certificate or directory
that cannot be used (exit 3). Messages name the key, never the value, so a secret file's path or a
client secret is not echoed.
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

DEFAULT_LISTEN = "127.0.0.1:8480"
ALGORITHMS = ("RS256", "ES256")
# Parameters the console server sets itself; `oidc.extra_authorize_params` may not override them.
RESERVED_AUTHORIZE_PARAMS = frozenset(
    {"response_type", "client_id", "redirect_uri", "scope", "state", "nonce", "code_challenge",
     "code_challenge_method", "prompt", "max_age", "login_hint", "id_token_hint", "response_mode",
     "request", "request_uri"}
)


class ConfigError(Exception):
    """The config file has a bad shape or value (exit 2)."""


class FileUnusable(Exception):
    """A file, certificate or directory named by the config cannot be used (exit 3)."""


def default_static_dir() -> Path:
    # python/managed-console/src/zaaf_console_managed/settings.py -> the repository root is parents[4]
    return Path(__file__).resolve().parents[4] / "apps" / "web-console" / "dist"


@dataclass(frozen=True)
class OidcSettings:
    issuer: str
    client_id: str
    client_secret_file: Path | None
    scopes: tuple[str, ...]
    extra_authorize_params: dict[str, str]
    ca_file: Path | None
    algorithms: tuple[str, ...]


@dataclass(frozen=True)
class SessionSettings:
    absolute_seconds: int = 28800
    idle_seconds: int = 1800
    max_sessions: int = 1000


@dataclass(frozen=True)
class StepUpSettings:
    """Spec D5. Turning it off lowers the posture: forced promotion, immediate publish, rollback and the
    policy write are then protected by the session alone."""

    enabled: bool = True
    window_seconds: int = 600


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    tls_cert_file: Path | None
    tls_key_file: Path | None
    public_origin: str
    control_plane_url: str
    control_plane_ca: Path | None
    oidc: OidcSettings
    session: SessionSettings
    static_dir: Path = field(default_factory=default_static_dir)
    step_up: StepUpSettings = field(default_factory=StepUpSettings)

    @property
    def secure(self) -> bool:
        """Cookies and HSTS follow `public_origin`, not the listener (spec D20)."""
        return self.public_origin.startswith("https://")

    @property
    def public_host(self) -> str:
        return urlsplit(self.public_origin).netloc

    @property
    def redirect_uri(self) -> str:
        return f"{self.public_origin}/auth/callback"

    def read_client_secret(self) -> str | None:
        if self.oidc.client_secret_file is None:
            return None
        try:
            secret = self.oidc.client_secret_file.read_text("utf-8").strip()
        except (OSError, ValueError) as error:  # ValueError: a NUL byte in the path, or undecodable text
            raise FileUnusable("oidc.client_secret_file: cannot be read") from error
        if not secret:
            raise FileUnusable("oidc.client_secret_file: is empty")
        return secret


def load_settings(path: Path) -> Settings:
    """Parses the file and checks every file it names. Raises ConfigError or FileUnusable."""
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise ConfigError("config file cannot be read") from error
    try:
        document = json.loads(raw, object_pairs_hook=_no_duplicate_keys)
    except (ValueError, RecursionError) as error:
        raise ConfigError("config file is not valid JSON") from error
    settings = parse_settings(document)
    check_files(settings)
    return settings


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise ConfigError("config contains a duplicate key")
        result[name] = value
    return result


def parse_settings(document: Any) -> Settings:
    try:
        return _parse(document)
    except (TypeError, ValueError, RecursionError) as error:  # a check below missed a case: still exit 2
        raise ConfigError("config contains a value of the wrong type or form") from error


def _parse(document: Any) -> Settings:
    top = _object(
        document, "config", {"listen", "public_origin", "control_plane", "oidc", "session", "static_dir", "step_up"},
        {"public_origin", "control_plane", "oidc"},
    )
    listen = _object(top.get("listen", {}), "listen", {"address", "tls_cert_file", "tls_key_file"})
    host, port = _listen_address(_string(listen.get("address", DEFAULT_LISTEN), "listen.address"))
    cert = _optional_path(listen.get("tls_cert_file"), "listen.tls_cert_file")
    key = _optional_path(listen.get("tls_key_file"), "listen.tls_key_file")
    if (cert is None) != (key is None):
        raise ConfigError("listen: tls_cert_file and tls_key_file must be set together")
    if not is_loopback(host) and cert is None:
        raise ConfigError("listen.address: a non-loopback address needs listen.tls_cert_file and listen.tls_key_file")
    public_origin = _origin(top["public_origin"], "public_origin")
    control_plane = _object(top["control_plane"], "control_plane", {"url", "ca_file"}, {"url"})
    control_plane_url = _origin(control_plane["url"], "control_plane.url")
    return Settings(
        host=host,
        port=port,
        tls_cert_file=cert,
        tls_key_file=key,
        public_origin=public_origin,
        control_plane_url=control_plane_url,
        control_plane_ca=_optional_path(control_plane.get("ca_file"), "control_plane.ca_file"),
        oidc=_oidc(top["oidc"]),
        session=_session(top.get("session", {})),
        static_dir=Path(_string(top["static_dir"], "static_dir")) if "static_dir" in top else default_static_dir(),
        step_up=_step_up(top.get("step_up", {})),
    )


def _oidc(value: Any) -> OidcSettings:
    oidc = _object(
        value, "oidc",
        {"issuer", "client_id", "client_secret_file", "scopes", "extra_authorize_params", "ca_file", "algorithms"},
        {"issuer", "client_id"},
    )
    issuer = _string(oidc["issuer"], "oidc.issuer")
    parts = urlsplit(issuer)
    if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment or parts.username or parts.password:
        raise ConfigError("oidc.issuer: must be an https:// URL without query, fragment or credentials")
    scopes = oidc.get("scopes", ["openid"])
    if (
        not isinstance(scopes, list)
        or "openid" not in scopes
        or not all(isinstance(s, str) and re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]+", s) for s in scopes)
        or len(set(scopes)) != len(scopes)
    ):
        raise ConfigError('oidc.scopes: must be a list of scope names that includes "openid"')
    extra = _object(oidc.get("extra_authorize_params", {}), "oidc.extra_authorize_params", None)
    for name, param in extra.items():
        if name.lower() in RESERVED_AUTHORIZE_PARAMS:
            raise ConfigError("oidc.extra_authorize_params: a parameter the console sets itself cannot be overridden")
        if not isinstance(param, str) or _has_control(name) or _has_control(param) or not name:
            raise ConfigError("oidc.extra_authorize_params: names and values must be clean strings")
    algorithms = oidc.get("algorithms", list(ALGORITHMS))
    if (
        not isinstance(algorithms, list)
        or not algorithms
        or not all(isinstance(a, str) and a in ALGORITHMS for a in algorithms)
        or len(set(algorithms)) != len(algorithms)
    ):
        raise ConfigError('oidc.algorithms: must be a non-empty subset of ["RS256", "ES256"]')
    client_id = _string(oidc["client_id"], "oidc.client_id")
    if _has_control(client_id):
        raise ConfigError("oidc.client_id: must not contain control characters")
    return OidcSettings(
        issuer=issuer,
        client_id=client_id,
        client_secret_file=_optional_path(oidc.get("client_secret_file"), "oidc.client_secret_file"),
        scopes=tuple(scopes),
        extra_authorize_params=dict(extra),
        ca_file=_optional_path(oidc.get("ca_file"), "oidc.ca_file"),
        algorithms=tuple(algorithms),
    )


def _session(value: Any) -> SessionSettings:
    section = _object(value, "session", {"absolute_seconds", "idle_seconds", "max_sessions"})
    defaults = SessionSettings()
    absolute = _integer(section.get("absolute_seconds", defaults.absolute_seconds), "session.absolute_seconds", 60, 604800)
    idle = _integer(section.get("idle_seconds", defaults.idle_seconds), "session.idle_seconds", 60, 86400)
    if idle > absolute:
        raise ConfigError("session.idle_seconds: must not exceed session.absolute_seconds")
    return SessionSettings(absolute, idle, _integer(section.get("max_sessions", defaults.max_sessions), "session.max_sessions", 1, 100000))


def check_files(settings: Settings) -> None:
    """Every file the config names must be usable now (exit 3)."""
    for key, path in (("listen.tls_cert_file", settings.tls_cert_file), ("control_plane.ca_file", settings.control_plane_ca),
                      ("oidc.ca_file", settings.oidc.ca_file)):
        if path is not None and not (path.is_file() and os.access(path, os.R_OK)):
            raise FileUnusable(f"{key}: must be a readable file")
    for key, ca in (("control_plane.ca_file", settings.control_plane_ca), ("oidc.ca_file", settings.oidc.ca_file)):
        if ca is not None:
            try:
                ssl.create_default_context(cafile=str(ca))
            except (ssl.SSLError, OSError, ValueError) as error:
                raise FileUnusable(f"{key}: must be a PEM certificate bundle") from error
    if settings.tls_cert_file is not None and settings.tls_key_file is not None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            context.load_cert_chain(str(settings.tls_cert_file), str(settings.tls_key_file), password=lambda: b"")
        except (ssl.SSLError, OSError, ValueError) as error:
            raise FileUnusable("listen.tls_cert_file and listen.tls_key_file: must be a PEM certificate and its private key") from error
    secret_file = settings.oidc.client_secret_file
    if secret_file is not None:
        try:
            info = secret_file.stat()
        except (OSError, ValueError) as error:
            raise FileUnusable("oidc.client_secret_file: cannot be read") from error
        if not stat.S_ISREG(info.st_mode):
            raise FileUnusable("oidc.client_secret_file: must be a regular file")
        if stat.S_IMODE(info.st_mode) not in (0o600, 0o400):
            raise FileUnusable("oidc.client_secret_file: mode must be 0600 or 0400")
        settings.read_client_secret()
    if not (settings.static_dir / "index.html").is_file():
        raise FileUnusable("static_dir: must hold the built web console (index.html)")


def _boolean(value: Any, key: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{key}: must be true or false")
    return value


def _step_up(value: Any) -> StepUpSettings:
    section = _object(value, "step_up", {"enabled", "window_seconds"})
    defaults = StepUpSettings()
    return StepUpSettings(
        _boolean(section.get("enabled", defaults.enabled), "step_up.enabled"),
        _integer(section.get("window_seconds", defaults.window_seconds), "step_up.window_seconds", 60, 3600),
    )


# --- helpers ---------------------------------------------------------------------------------------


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


def _integer(value: Any, key: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{key}: must be an integer from {low} to {high}")
    return value


def _has_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _optional_path(value: Any, key: str) -> Path | None:
    return None if value is None else Path(_string(value, key))


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _listen_address(address: str) -> tuple[str, int]:
    host, sep, port_text = address.rpartition(":")
    if not sep or not port_text.isascii() or not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        raise ConfigError("listen.address: must be HOST:PORT with a port from 1 to 65535")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or _has_control(host) or " " in host:
        raise ConfigError("listen.address: must be HOST:PORT with a port from 1 to 65535")
    return host, int(port_text)


def _origin(value: Any, key: str) -> str:
    """`scheme://host[:port]` only; https unless the host is loopback. Returned lowercase, no slash,
    and without the scheme's default port (443, 80): browsers leave it out of `Origin` and `Host`, so
    keeping it would make the console refuse every request."""
    text = _string(value, key)
    if _has_control(text) or " " in text:
        raise ConfigError(f"{key}: must be an origin such as https://console.example.com")
    parts = urlsplit(text)
    try:
        port = parts.port
    except ValueError:
        raise ConfigError(f"{key}: must be an origin such as https://console.example.com") from None
    host = parts.hostname
    if (
        parts.scheme not in ("http", "https")
        or not host
        or parts.query
        or parts.fragment
        or parts.username
        or parts.password
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ConfigError(f"{key}: must be an origin such as https://console.example.com")
    if parts.path not in ("", "/"):
        raise ConfigError(f"{key}: must be an origin such as https://console.example.com")
    if parts.scheme == "http" and not is_loopback(host):
        raise ConfigError(f"{key}: must be https unless the host is loopback")
    netloc = f"[{host}]" if ":" in host else host
    default_port = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{netloc}" + (f":{port}" if port is not None and port != default_port else "")
