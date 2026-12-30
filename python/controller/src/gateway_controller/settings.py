"""The controller's config file (K1 design sections 4.6 and 9.3): JSON, read once at startup,
unknown keys rejected.

Every error is a `ConfigError` whose message names the key, never the value. A key is added to the
parser and to the schema file in the slice that first uses it. The process keys come first; the keys
for `classes`, `sets` (which imply the pod watches), `defaults`, `distributor`, `source_lease_seconds`,
`ledger`, `secrets` and `limits.max_sets` / `limits.max_pods` were added with the sets and the ledger.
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
LABEL_KEY_RE = re.compile(r"^([a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?/)?[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$")
LABEL_VALUE_RE = re.compile(r"^([A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?)?$")
LISTENER_NAME_RE = DNS_LABEL_RE  # RFC 1123 label, the form of a Gateway listener name
# A StatefulSet name followed by `-<ordinal>` has to be a node id: ^[a-z0-9][a-z0-9-]{0,62}$ (design 11.2). The longest
# ordinal this allows is 2 digits plus the dash, so the name itself is at most 60 characters.
STATEFULSET_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,58}[a-z0-9])?$")
SOCKET_PATH_RE = re.compile(r"^/[^\x00-\x1f\x7f]{0,511}$")
DEFAULT_SOURCE_LEASE_SECONDS = 60
MAX_LISTENERS_PER_SET = 64  # design 9.3
MAX_SECRETS_PER_SET = 32  # design 10.6
MAX_SECRETS_TOTAL = 64

# The allowed keys of every object, by path. `contracts/config/controller-v1alpha1.schema.json` lists
# the same keys, and a test keeps the two equal.
KEYS: dict[str, set[str]] = {
    "": {
        "cluster_id", "controller_name", "namespace", "watch_namespaces", "leader", "health", "kube", "limits", "queue",
        "classes", "sets", "defaults", "distributor", "source_lease_seconds", "ledger", "secrets", "validator",
    },
    "leader": {"lease_name", "lease_duration_seconds", "renew_deadline_seconds", "retry_period_seconds"},
    "health": {"address"},
    "kube": {"api_server", "token_file", "ca_file"},
    "limits": {"max_gateways", "max_classes", "max_sets", "max_pods"},
    "queue": {"workers", "resync_seconds"},
    "sets[]": {"gateway", "data_plane", "listeners", "tls_secrets"},
    "sets[].gateway": {"namespace", "name"},
    "sets[].data_plane": {"namespace", "statefulset", "pod_labels"},
    "sets[].listeners[]": {"gateway_listener", "address", "http2"},
    "defaults": {"limits", "timeouts", "admin_socket_path", "metrics_address"},
    "defaults.limits": {"max_in_flight", "max_header_bytes", "max_body_bytes"},
    "defaults.timeouts": {"connect_ms", "upstream_header_ms", "idle_ms", "total_ms"},
    "distributor": {"listen", "certificate_file", "private_key_file", "client_ca_file"},
    "distributor.listen": {"address"},
    "ledger": {"config_map", "retention_seconds"},
    "secrets": {"poll_seconds"},
    "validator": {"binary", "timeout_seconds"},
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
    max_sets: int = 200  # design 8.3: one ConfigMap holds the ledger
    max_pods: int = 2000  # per data-plane namespace (design 9.3)


@dataclass(frozen=True)
class QueueSettings:
    workers: int = 2
    resync_seconds: int = 600


@dataclass(frozen=True)
class ListenerMapping:
    """A Gateway listener name and the address the data plane binds for it (design 10.2)."""

    gateway_listener: str
    address: str
    http2: bool = False


@dataclass(frozen=True)
class DataPlane:
    namespace: str
    statefulset: str
    pod_labels: tuple[tuple[str, str], ...]  # sorted; an equality selector

    @property
    def selector(self) -> str:
        return ",".join(f"{key}={value}" for key, value in self.pod_labels)


@dataclass(frozen=True)
class SetConfig:
    """One `sets[]` entry: the Gateway it serves, its data plane, the listener mapping and the Secrets a
    Gateway of this set may name."""

    gateway_namespace: str
    gateway_name: str
    data_plane: DataPlane
    listeners: tuple[ListenerMapping, ...]
    tls_secrets: tuple[str, ...] = ()

    @property
    def gateway(self) -> tuple[str, str]:
        return (self.gateway_namespace, self.gateway_name)


@dataclass(frozen=True)
class Defaults:
    """The node's limits and timeouts, and the two bootstrap-owned values the schema requires (design 10.2)."""

    max_in_flight: int = 1024
    max_header_bytes: int = 32768
    max_body_bytes: int = 16777216
    connect_ms: int = 1000
    upstream_header_ms: int = 5000
    idle_ms: int = 60000
    total_ms: int = 0
    admin_socket_path: str = "/run/gateway/admin.sock"
    metrics_address: str = "127.0.0.1:9090"


@dataclass(frozen=True)
class DistributorSettings:
    host: str
    port: int
    certificate_file: Path
    private_key_file: Path
    client_ca_file: Path


@dataclass(frozen=True)
class LedgerSettings:
    config_map: str = "zaaf-gracia-ledger"
    retention_seconds: int = 86400


@dataclass(frozen=True)
class SecretSettings:
    poll_seconds: int = 30


@dataclass(frozen=True)
class ValidatorSettings:
    """The `gatewayd check` run that vets every document before it is sent (K1 design 4.4)."""

    binary: str = "gatewayd"  # a bare name is looked up on PATH
    timeout_seconds: int = 5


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
    classes: tuple[str, ...] = ()  # empty: every class that names `controller_name`
    sets: tuple[SetConfig, ...] = ()
    defaults: Defaults = Defaults()
    distributor: DistributorSettings | None = None
    source_lease_seconds: int = DEFAULT_SOURCE_LEASE_SECONDS
    ledger: LedgerSettings = LedgerSettings()
    secrets: SecretSettings = SecretSettings()
    validator: ValidatorSettings = ValidatorSettings()

    def set_for(self, namespace: str, name: str) -> SetConfig | None:
        return next((entry for entry in self.sets if entry.gateway == (namespace, name)), None)

    def pod_watches(self) -> tuple[tuple[str, str], ...]:
        """The distinct `(namespace, label selector)` pairs of the data planes, sorted: one pod informer
        each (design 9.1). Two sets with the same pair share one informer."""
        return tuple(sorted({(entry.data_plane.namespace, entry.data_plane.selector) for entry in self.sets}))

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
    classes = _classes(top.get("classes", []), limits.max_classes)
    sets = _sets(top.get("sets", []), limits.max_sets)
    distributor = _distributor(top["distributor"]) if "distributor" in top else None
    if sets and distributor is None:
        raise ConfigError("distributor: required when sets is not empty")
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
        classes=classes,
        sets=sets,
        defaults=_defaults(top.get("defaults", {})),
        distributor=distributor,
        source_lease_seconds=_int(top.get("source_lease_seconds", DEFAULT_SOURCE_LEASE_SECONDS), "source_lease_seconds", 30, 3600),
        ledger=_ledger(top.get("ledger", {})),
        secrets=_secrets(top.get("secrets", {})),
        validator=_validator(top.get("validator", {})),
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
        _int(section.get("max_sets", defaults.max_sets), "limits.max_sets", 1, 200),
        _int(section.get("max_pods", defaults.max_pods), "limits.max_pods", 1, 10000),
    )


def _queue(value: Any) -> QueueSettings:
    section = _object(value, "queue", KEYS["queue"])
    defaults = QueueSettings()
    return QueueSettings(
        _int(section.get("workers", defaults.workers), "queue.workers", 1, 8),
        _int(section.get("resync_seconds", defaults.resync_seconds), "queue.resync_seconds", 60, 86400),
    )


def _classes(value: Any, limit: int) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > limit:
        raise ConfigError(f"classes: must be a list of at most {limit} class names")
    names = tuple(_matching(item, "classes[]", DNS_SUBDOMAIN_RE, "a GatewayClass name") for item in value)
    if len(set(names)) != len(names):
        raise ConfigError("classes: names must be unique")
    return names


def _sets(value: Any, limit: int) -> tuple[SetConfig, ...]:
    if not isinstance(value, list):
        raise ConfigError("sets: must be a list")
    if len(value) > limit:
        raise ConfigError(f"sets: at most limits.max_sets ({limit}) entries")
    entries = tuple(_set(item, index) for index, item in enumerate(value))
    _check_sets(entries)
    return entries


def _set(value: Any, index: int) -> SetConfig:
    where = f"sets[{index}]"
    section = _object(value, where, KEYS["sets[]"], {"gateway", "data_plane", "listeners"})
    gateway = _object(section["gateway"], f"{where}.gateway", KEYS["sets[].gateway"], {"namespace", "name"})
    plane = _object(section["data_plane"], f"{where}.data_plane", KEYS["sets[].data_plane"], {"namespace", "statefulset", "pod_labels"})
    listeners = section["listeners"]
    if not isinstance(listeners, list) or not 1 <= len(listeners) <= MAX_LISTENERS_PER_SET:
        raise ConfigError(f"{where}.listeners: must be a list of 1 to {MAX_LISTENERS_PER_SET} mappings")
    mappings = tuple(_listener_mapping(item, f"{where}.listeners[{n}]") for n, item in enumerate(listeners))
    names = [mapping.gateway_listener for mapping in mappings]
    addresses = [mapping.address for mapping in mappings]
    if len(set(names)) != len(names) or len(set(addresses)) != len(addresses):
        raise ConfigError(f"{where}.listeners: gateway_listener and address must each be unique")
    secrets = section.get("tls_secrets", [])
    if not isinstance(secrets, list) or len(secrets) > MAX_SECRETS_PER_SET:
        raise ConfigError(f"{where}.tls_secrets: must be a list of at most {MAX_SECRETS_PER_SET} Secret names")
    secret_names = tuple(_matching(item, f"{where}.tls_secrets[]", DNS_SUBDOMAIN_RE, "a Secret name") for item in secrets)
    if len(set(secret_names)) != len(secret_names):
        raise ConfigError(f"{where}.tls_secrets: names must be unique")
    return SetConfig(
        gateway_namespace=_matching(gateway["namespace"], f"{where}.gateway.namespace", DNS_LABEL_RE, "a namespace name"),
        gateway_name=_matching(gateway["name"], f"{where}.gateway.name", DNS_SUBDOMAIN_RE, "a Gateway name"),
        data_plane=DataPlane(
            namespace=_matching(plane["namespace"], f"{where}.data_plane.namespace", DNS_LABEL_RE, "a namespace name"),
            statefulset=_matching(
                plane["statefulset"], f"{where}.data_plane.statefulset", STATEFULSET_NAME_RE,
                "a StatefulSet name of at most 60 characters without dots (its pod names are node ids)",
            ),
            pod_labels=_pod_labels(plane["pod_labels"], f"{where}.data_plane.pod_labels"),
        ),
        listeners=mappings,
        tls_secrets=secret_names,
    )


def _pod_labels(value: Any, key: str) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, dict) or not 1 <= len(value) <= 8:
        raise ConfigError(f"{key}: must be an object of 1 to 8 labels")
    labels = []
    for name, text in value.items():
        if not isinstance(name, str) or not LABEL_KEY_RE.fullmatch(name) or not isinstance(text, str) or not LABEL_VALUE_RE.fullmatch(text):
            raise ConfigError(f"{key}: every label must be a valid Kubernetes label")
        labels.append((name, text))
    return tuple(sorted(labels))


def _listener_mapping(value: Any, key: str) -> ListenerMapping:
    section = _object(value, key, KEYS["sets[].listeners[]"], {"gateway_listener", "address"})
    name = _matching(section["gateway_listener"], f"{key}.gateway_listener", LISTENER_NAME_RE, "a Gateway listener name")
    host, port = _bind_address(section["address"], f"{key}.address")
    if port == 0:
        raise ConfigError(f"{key}.address: the port must be from 1 to 65535")
    http2 = section.get("http2", False)
    if not isinstance(http2, bool):
        raise ConfigError(f"{key}.http2: must be a boolean")
    return ListenerMapping(name, f"[{host}]:{port}" if ":" in host else f"{host}:{port}", http2)


def _check_sets(entries: tuple[SetConfig, ...]) -> None:
    """Design 7.4 S1 and 10.6. Node ids are global to the distributor, so a StatefulSet name may serve one set only,
    whatever its namespace; a Gateway may be mapped once. Each error names the entries, never a value."""
    gateways: dict[tuple[str, str], int] = {}
    statefulsets: dict[str, int] = {}
    secrets: set[tuple[str, str]] = set()
    for index, entry in enumerate(entries):
        if entry.gateway in gateways:
            raise ConfigError(f"sets[{index}]: maps the same Gateway as sets[{gateways[entry.gateway]}]")
        gateways[entry.gateway] = index
        name = entry.data_plane.statefulset
        if name in statefulsets:
            raise ConfigError(f"sets[{index}]: uses the same StatefulSet name as sets[{statefulsets[name]}] (node ids are global)")
        statefulsets[name] = index
        secrets.update((entry.gateway_namespace, secret) for secret in entry.tls_secrets)
    if len(secrets) > MAX_SECRETS_TOTAL:
        raise ConfigError(f"sets: tls_secrets names at most {MAX_SECRETS_TOTAL} Secrets in all")


def _defaults(value: Any) -> Defaults:
    section = _object(value, "defaults", KEYS["defaults"])
    base = Defaults()
    limits = _object(section.get("limits", {}), "defaults.limits", KEYS["defaults.limits"])
    timeouts = _object(section.get("timeouts", {}), "defaults.timeouts", KEYS["defaults.timeouts"])
    socket = _string(section.get("admin_socket_path", base.admin_socket_path), "defaults.admin_socket_path")
    if not SOCKET_PATH_RE.fullmatch(socket):
        raise ConfigError("defaults.admin_socket_path: must be an absolute path of at most 512 characters")
    host, port = _bind_address(section.get("metrics_address", base.metrics_address), "defaults.metrics_address")
    return Defaults(
        max_in_flight=_int(limits.get("max_in_flight", base.max_in_flight), "defaults.limits.max_in_flight", 1, 1_000_000),
        max_header_bytes=_int(limits.get("max_header_bytes", base.max_header_bytes), "defaults.limits.max_header_bytes", 1024, 1_048_576),
        max_body_bytes=_int(limits.get("max_body_bytes", base.max_body_bytes), "defaults.limits.max_body_bytes", 0, 1_073_741_824),
        connect_ms=_int(timeouts.get("connect_ms", base.connect_ms), "defaults.timeouts.connect_ms", 1, 60_000),
        upstream_header_ms=_int(timeouts.get("upstream_header_ms", base.upstream_header_ms), "defaults.timeouts.upstream_header_ms", 1, 300_000),
        idle_ms=_int(timeouts.get("idle_ms", base.idle_ms), "defaults.timeouts.idle_ms", 1, 86_400_000),
        total_ms=_int(timeouts.get("total_ms", base.total_ms), "defaults.timeouts.total_ms", 0, 86_400_000),
        admin_socket_path=socket,
        metrics_address=f"[{host}]:{port}" if ":" in host else f"{host}:{port}",
    )


def _distributor(value: Any) -> DistributorSettings:
    section = _object(value, "distributor", KEYS["distributor"], {"certificate_file", "private_key_file", "client_ca_file"})
    listen = _object(section.get("listen", {}), "distributor.listen", KEYS["distributor.listen"])
    host, port = _bind_address(listen.get("address", "0.0.0.0:8471"), "distributor.listen.address")
    return DistributorSettings(
        host=host,
        port=port,
        certificate_file=Path(_string(section["certificate_file"], "distributor.certificate_file")),
        private_key_file=Path(_string(section["private_key_file"], "distributor.private_key_file")),
        client_ca_file=Path(_string(section["client_ca_file"], "distributor.client_ca_file")),
    )


def _ledger(value: Any) -> LedgerSettings:
    section = _object(value, "ledger", KEYS["ledger"])
    base = LedgerSettings()
    return LedgerSettings(
        _matching(section.get("config_map", base.config_map), "ledger.config_map", DNS_SUBDOMAIN_RE, "a ConfigMap name"),
        _int(section.get("retention_seconds", base.retention_seconds), "ledger.retention_seconds", 60, 30 * 86400),
    )


def _secrets(value: Any) -> SecretSettings:
    section = _object(value, "secrets", KEYS["secrets"])
    return SecretSettings(_int(section.get("poll_seconds", SecretSettings().poll_seconds), "secrets.poll_seconds", 5, 3600))


def _validator(value: Any) -> ValidatorSettings:
    section = _object(value, "validator", KEYS["validator"])
    base = ValidatorSettings()
    binary = _string(section.get("binary", base.binary), "validator.binary")
    if "\x00" in binary:
        raise ConfigError("validator.binary: must be a program name or an absolute path")
    return ValidatorSettings(binary, _int(section.get("timeout_seconds", base.timeout_seconds), "validator.timeout_seconds", 1, 60))


def check_files(settings: Settings, *, in_cluster: bool, serving: bool = False) -> None:
    """The files `run` needs: the service account token, for an https API server its CA, and, with
    `serving`, the distributor's certificate, key and client CA. `check` calls this with
    `in_cluster=False` and not serving: it looks only at files the config names for the API server,
    because the distributor files are mounted into the pod and are not on the machine that checks."""
    named = settings.kube.api_server is not None
    if in_cluster or named:
        if not _readable(settings.kube.token_file):
            raise ConfigError("kube.token_file: must be a readable file")
        if settings.kube.ca_file is not None and (in_cluster or (settings.kube.api_server or "").startswith("https://")):
            if not _readable(settings.kube.ca_file):
                raise ConfigError("kube.ca_file: must be a readable file")
            load_ca(settings.kube.ca_file)
    distributor = settings.distributor
    if serving and distributor is not None:
        for key, path in (("certificate_file", distributor.certificate_file), ("private_key_file", distributor.private_key_file), ("client_ca_file", distributor.client_ca_file)):
            if not _readable(path):
                raise ConfigError(f"distributor.{key}: must be a readable file")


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
