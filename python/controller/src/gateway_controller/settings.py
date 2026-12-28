"""The controller's config file (K1 design sections 4.6 and 9.3): JSON, read once at startup,
unknown keys rejected.

Every error is a `ConfigError` whose message names the key, never the value. K1b reads the keys
below, and only those: a key is added to the parser and to the schema file in the slice that first
uses it. K1c adds `classes`, `pods` (or the `sets` that imply them), `defaults`, `distributor`,
`source_lease_seconds`, `ledger` and the Secret keys; until then they are unknown keys and exit 2.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_CONTROLLER_NAME = "gateway.example.org/controller"
DEFAULT_HEALTH_ADDRESS = "127.0.0.1:8472"
SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
DEFAULT_TOKEN_FILE = SERVICE_ACCOUNT_DIR / "token"
DEFAULT_CA_FILE = SERVICE_ACCOUNT_DIR / "ca.crt"

CLUSTER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
DNS_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
DNS_SUBDOMAIN_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
CONTROLLER_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?/[A-Za-z0-9._/-]{1,253}$")

# The allowed keys of every object, by path. `contracts/config/controller-v1alpha1.schema.json` lists
# the same keys, and a test keeps the two equal.
KEYS: dict[str, set[str]] = {
    "": {"cluster_id", "controller_name", "namespace", "watch_namespaces", "leader", "health", "kube", "limits", "queue"},
    "leader": {"lease_name", "lease_duration_seconds", "renew_deadline_seconds", "retry_period_seconds"},
    "health": {"address"},
    "kube": {"api_server", "token_file", "ca_file"},
    "limits": {"max_gateways", "max_classes"},
    "queue": {"workers", "resync_seconds"},
}
REQUIRED = {"cluster_id", "namespace", "watch_namespaces"}
MAX_WATCH_NAMESPACES = 100  # one informer and one watch connection each


class ConfigError(Exception):
    """The config file cannot be used (exit 2)."""


@dataclass(frozen=True)
class LeaderSettings:
    lease_name: str = "zaaf-gracia-controller"
    lease_duration_seconds: int = 15
    renew_deadline_seconds: int = 10
    retry_period_seconds: int = 2


@dataclass(frozen=True)
class KubeSettings:
    api_server: str | None = None
    token_file: Path = DEFAULT_TOKEN_FILE
    ca_file: Path | None = DEFAULT_CA_FILE


@dataclass(frozen=True)
class Limits:
    max_gateways: int = 500
    max_classes: int = 100


@dataclass(frozen=True)
class QueueSettings:
    workers: int = 2
    resync_seconds: int = 600


@dataclass(frozen=True)
class Settings:
    cluster_id: str
    controller_name: str
    namespace: str
    watch_namespaces: tuple[str, ...]
    leader: LeaderSettings
    health_host: str
    health_port: int
    kube: KubeSettings
    limits: Limits
    queue: QueueSettings

    @property
    def installation(self) -> str:
        """The installation identity of the class claim (design 7.3): `<namespace>/<lease name>`."""
        return f"{self.namespace}/{self.leader.lease_name}"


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
    except (TypeError, ValueError, OSError, RecursionError) as error:  # a check below missed a case: still exit 2
        raise ConfigError("config contains a value of the wrong type or form") from error


def _parse_settings(document: Any) -> Settings:
    top = _object(document, "config", KEYS[""], REQUIRED)
    cluster_id = _matching(top["cluster_id"], "cluster_id", CLUSTER_ID_RE, "a lower-case name of 1 to 63 characters")
    controller_name = _matching(top.get("controller_name", DEFAULT_CONTROLLER_NAME), "controller_name", CONTROLLER_NAME_RE, "a domain-prefixed path such as example.org/controller")
    namespace = _matching(top["namespace"], "namespace", DNS_LABEL_RE, "a namespace name")
    limits = _limits(top.get("limits", {}))
    watch_namespaces = _name_list(top["watch_namespaces"], "watch_namespaces", DNS_LABEL_RE, "namespace names", MAX_WATCH_NAMESPACES)
    if len(watch_namespaces) > limits.max_gateways:
        raise ConfigError("watch_namespaces: every namespace needs at least one slot of limits.max_gateways")
    health = _object(top.get("health", {}), "health", KEYS["health"])
    health_host, health_port = _bind_address(health.get("address", DEFAULT_HEALTH_ADDRESS), "health.address")
    return Settings(
        cluster_id=cluster_id,
        controller_name=controller_name,
        namespace=namespace,
        watch_namespaces=watch_namespaces,
        leader=_leader(top.get("leader", {})),
        health_host=health_host,
        health_port=health_port,
        kube=_kube(top.get("kube", {})),
        limits=limits,
        queue=_queue(top.get("queue", {})),
    )


def _leader(value: Any) -> LeaderSettings:
    section = _object(value, "leader", KEYS["leader"])
    defaults = LeaderSettings()
    name = _matching(section.get("lease_name", defaults.lease_name), "leader.lease_name", DNS_SUBDOMAIN_RE, "a Lease name")
    duration = _int(section.get("lease_duration_seconds", defaults.lease_duration_seconds), "leader.lease_duration_seconds", 5, 300)
    deadline = _int(section.get("renew_deadline_seconds", defaults.renew_deadline_seconds), "leader.renew_deadline_seconds", 3, 299)
    retry = _int(section.get("retry_period_seconds", defaults.retry_period_seconds), "leader.retry_period_seconds", 1, 60)
    # The elector checks the deadline once per step and a step can start up to 1.2 retry periods late, so
    # leader work stops no later than deadline + 1.2 x retry. That has to be before the Lease can be taken.
    if not (retry * 1.2 < deadline and deadline + retry * 1.2 < duration):
        raise ConfigError(
            "leader: retry_period_seconds x 1.2 must be below renew_deadline_seconds, "
            "and renew_deadline_seconds plus retry_period_seconds x 1.2 must be below lease_duration_seconds"
        )
    return LeaderSettings(name, duration, deadline, retry)


def _kube(value: Any) -> KubeSettings:
    section = _object(value, "kube", KEYS["kube"])
    api_server = section.get("api_server")
    if api_server is not None:
        api_server = _api_server(api_server)
    token = Path(_string(section.get("token_file", str(DEFAULT_TOKEN_FILE)), "kube.token_file"))
    ca_raw = section.get("ca_file", str(DEFAULT_CA_FILE))
    ca = None if ca_raw is None else Path(_string(ca_raw, "kube.ca_file"))
    return KubeSettings(api_server, token, ca)


def _api_server(value: Any) -> str:
    """`https://host[:port]`, or `http://` to a loopback address (a test double); no path, query or user."""
    text = _string(value, "kube.api_server")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ConfigError("kube.api_server: must be an http(s) URL with a host")
    parts = urlsplit(text)
    try:
        host, port = parts.hostname, parts.port
    except ValueError as error:
        raise ConfigError("kube.api_server: must be an http(s) URL with a host") from error
    if parts.scheme not in ("http", "https") or not host or parts.path not in ("", "/") or parts.query or parts.fragment or parts.username or parts.password:
        raise ConfigError("kube.api_server: must be an http(s) URL with a host and no path")
    if port is not None and not 1 <= port <= 65535:
        raise ConfigError("kube.api_server: port must be from 1 to 65535")
    if parts.scheme == "http" and not _is_loopback(host):
        raise ConfigError("kube.api_server: plain http is allowed for a loopback address only")
    return f"{parts.scheme}://{parts.netloc}"


def _limits(value: Any) -> Limits:
    section = _object(value, "limits", KEYS["limits"])
    defaults = Limits()
    return Limits(
        _int(section.get("max_gateways", defaults.max_gateways), "limits.max_gateways", 1, 5000),
        _int(section.get("max_classes", defaults.max_classes), "limits.max_classes", 1, 1000),
    )


def _queue(value: Any) -> QueueSettings:
    section = _object(value, "queue", KEYS["queue"])
    defaults = QueueSettings()
    return QueueSettings(
        _int(section.get("workers", defaults.workers), "queue.workers", 1, 8),
        _int(section.get("resync_seconds", defaults.resync_seconds), "queue.resync_seconds", 60, 86400),
    )


def check_files(settings: Settings, *, in_cluster: bool) -> None:
    """The files `run` needs: the service account token and, for an https API server, its CA.
    `check` calls this with `in_cluster=False` and looks only at files the config names itself."""
    named = settings.kube.api_server is not None
    if in_cluster or named:
        if not _readable(settings.kube.token_file):
            raise ConfigError("kube.token_file: must be a readable file")
        if settings.kube.ca_file is not None and (in_cluster or (settings.kube.api_server or "").startswith("https://")):
            if not _readable(settings.kube.ca_file):
                raise ConfigError("kube.ca_file: must be a readable file")
            load_ca(settings.kube.ca_file)


def load_ca(ca_file: Path) -> ssl.SSLContext:
    """The TLS context that trusts the CA file and nothing else (no system roots when a file is given).
    A file that holds no certificate is a configuration error, not a crash."""
    try:
        return ssl.create_default_context(cafile=str(ca_file))
    except (ssl.SSLError, OSError, ValueError) as error:
        raise ConfigError("kube.ca_file: must be a file of PEM certificates") from error


def _readable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.R_OK)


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


def _matching(value: Any, key: str, pattern: re.Pattern[str], what: str) -> str:
    text = _string(value, key)
    if not pattern.fullmatch(text):
        raise ConfigError(f"{key}: must be {what}")
    return text


def _int(value: Any, key: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{key}: must be an integer from {low} to {high}")
    return value


def _name_list(value: Any, key: str, pattern: re.Pattern[str], what: str, limit: int) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or len(value) > limit:
        raise ConfigError(f"{key}: must be a list of 1 to {limit} {what}")
    names = tuple(_matching(item, f"{key}[]", pattern, f"one of the {what}") for item in value)
    if len(set(names)) != len(names):
        raise ConfigError(f"{key}: names must be unique")
    return names


def _bind_address(value: Any, key: str) -> tuple[str, int]:
    """HOST:PORT with a port from 0 (any free port, tests) to 65535; an IPv6 host is a literal in brackets."""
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
        or not (_is_ipv6(host) if bracketed else ":" not in host)
    ):
        raise ConfigError(f"{key}: must be HOST:PORT with a port from 0 to 65535, an IPv6 host in brackets")
    return host, int(port_text)


def _is_ipv6(host: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(host), ipaddress.IPv6Address)
    except ValueError:
        return False


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
