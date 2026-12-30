"""The keys of the config file for the sets: sets, defaults, distributor, the lease, the ledger and the Secrets
(K1 design 7.4 S1, 9.3, 10.2, 10.6 and 11.2)."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from gateway_controller.settings import ConfigError, check_files, parse_settings

PLANE = {"namespace": "gateway-system", "statefulset": "public-dp", "pod_labels": {"app": "public-dp"}}
ENTRY: dict[str, Any] = {
    "gateway": {"namespace": "gateway-system", "name": "public"},
    "data_plane": PLANE,
    "listeners": [{"gateway_listener": "http", "address": "0.0.0.0:8080"}],
}
DISTRIBUTOR = {"certificate_file": "/pki/tls.crt", "private_key_file": "/pki/tls.key", "client_ca_file": "/pki/ca.crt"}
BASE: dict[str, Any] = {
    "cluster_id": "test-eu1",
    "namespace": "gateway-system",
    "watch_namespaces": ["gateway-system"],
    "distributor": DISTRIBUTOR,
}


def config(**changes: Any) -> dict[str, Any]:
    document = deepcopy(BASE)
    document.update(changes)
    return document


def entry(**changes: Any) -> dict[str, Any]:
    document = deepcopy(ENTRY)
    document.update(changes)
    return document


def test_a_config_without_the_set_keys_has_their_defaults() -> None:
    settings = parse_settings({k: v for k, v in BASE.items() if k != "distributor"})
    assert settings.sets == () and settings.classes == () and settings.distributor is None
    assert settings.source_lease_seconds == 60
    assert (settings.ledger.config_map, settings.ledger.retention_seconds) == ("zaaf-gracia-ledger", 86400)
    assert settings.secrets.poll_seconds == 30
    assert (settings.limits.max_sets, settings.limits.max_pods) == (200, 2000)
    defaults = settings.defaults
    assert (defaults.max_in_flight, defaults.max_header_bytes, defaults.max_body_bytes) == (1024, 32768, 16777216)
    assert (defaults.connect_ms, defaults.upstream_header_ms, defaults.idle_ms, defaults.total_ms) == (1000, 5000, 60000, 0)
    assert (defaults.admin_socket_path, defaults.metrics_address) == ("/run/gateway/admin.sock", "127.0.0.1:9090")


def test_a_set_is_read_with_its_selector_and_mapping() -> None:
    settings = parse_settings(
        config(
            classes=["zaaf"],
            source_lease_seconds=90,
            sets=[
                entry(
                    data_plane={**PLANE, "pod_labels": {"b": "2", "app.kubernetes.io/name": "dp"}},
                    listeners=[{"gateway_listener": "http", "address": "0.0.0.0:8080", "http2": True}, {"gateway_listener": "https", "address": "[::]:8443"}],
                    tls_secrets=["public-tls"],
                )
            ],
            defaults={"limits": {"max_in_flight": 10}, "timeouts": {"total_ms": 30000}, "metrics_address": "0.0.0.0:9090"},
            distributor={**DISTRIBUTOR, "listen": {"address": "0.0.0.0:0"}},
            ledger={"config_map": "ledger", "retention_seconds": 3600},
            secrets={"poll_seconds": 5},
        )
    )
    only = settings.sets[0]
    assert only.gateway == ("gateway-system", "public") and settings.set_for("gateway-system", "public") is only
    assert settings.set_for("gateway-system", "other") is None
    assert only.data_plane.selector == "app.kubernetes.io/name=dp,b=2"  # sorted: the same watch for the same labels
    assert [(m.gateway_listener, m.address, m.http2) for m in only.listeners] == [("http", "0.0.0.0:8080", True), ("https", "[::]:8443", False)]
    assert only.tls_secrets == ("public-tls",)
    assert settings.classes == ("zaaf",) and settings.source_lease_seconds == 90
    assert settings.defaults.max_in_flight == 10 and settings.defaults.total_ms == 30000 and settings.defaults.metrics_address == "0.0.0.0:9090"
    assert settings.distributor is not None and settings.distributor.port == 0 and settings.distributor.client_ca_file == Path("/pki/ca.crt")
    assert (settings.ledger.config_map, settings.secrets.poll_seconds) == ("ledger", 5)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"sets": [entry(), entry(gateway={"namespace": "gateway-system", "name": "public"}, data_plane={**PLANE, "statefulset": "other-dp"})]}, "sets[1]: maps the same Gateway as sets[0]"),
        ({"sets": [entry(), entry(gateway={"namespace": "gateway-system", "name": "second"})]}, "sets[1]: uses the same StatefulSet name as sets[0]"),
        (
            {"sets": [entry(), entry(gateway={"namespace": "team-b", "name": "public"}, data_plane={**PLANE, "namespace": "team-b"})]},
            "sets[1]: uses the same StatefulSet name as sets[0] (node ids are global)",
        ),
        ({"sets": [entry(data_plane={**PLANE, "statefulset": "a" * 61})]}, "sets[0].data_plane.statefulset: must be a StatefulSet name of at most 60 characters"),
        ({"sets": [entry(data_plane={**PLANE, "statefulset": "dp.v1"})]}, "sets[0].data_plane.statefulset: must be a StatefulSet name"),
        ({"sets": [entry(data_plane={**PLANE, "pod_labels": {}})]}, "sets[0].data_plane.pod_labels: must be an object of 1 to 8 labels"),
        ({"sets": [entry(data_plane={**PLANE, "pod_labels": {"app": "has space"}})]}, "sets[0].data_plane.pod_labels: every label must be a valid Kubernetes label"),
        ({"sets": [entry(listeners=[])]}, "sets[0].listeners: must be a list of 1 to 64 mappings"),
        ({"sets": [entry(listeners=[{"gateway_listener": "http", "address": "0.0.0.0:80"}] * 2)]}, "sets[0].listeners: gateway_listener and address must each be unique"),
        ({"sets": [entry(listeners=[{"gateway_listener": "http", "address": "0.0.0.0:0"}])]}, "sets[0].listeners[0].address: the port must be from 1 to 65535"),
        ({"sets": [entry(listeners=[{"gateway_listener": "HTTP", "address": "0.0.0.0:80"}])]}, "sets[0].listeners[0].gateway_listener: must be a Gateway listener name"),
        ({"sets": [entry(tls_secrets=["a", "a"])]}, "sets[0].tls_secrets: names must be unique"),
        ({"sets": [entry(tls_secrets=[f"s{i}" for i in range(33)])]}, "sets[0].tls_secrets: must be a list of at most 32 Secret names"),
        ({"sets": [entry(extra=1)]}, "sets[0]: unknown key 'extra'"),
        ({"sets": [{k: v for k, v in entry().items() if k != "listeners"}]}, "sets[0]: missing key 'listeners'"),
        ({"sets": [entry()], "limits": {"max_sets": 1}, "classes": ["a", "a"]}, "classes: names must be unique"),
        ({"sets": [entry(), entry(gateway={"namespace": "x", "name": "y"}, data_plane={**PLANE, "statefulset": "x-dp"})], "limits": {"max_sets": 1}}, "sets: at most limits.max_sets (1) entries"),
        ({"source_lease_seconds": 29}, "source_lease_seconds: must be an integer from 30 to 3600"),
        ({"source_lease_seconds": 3601}, "source_lease_seconds: must be an integer from 30 to 3600"),
        ({"ledger": {"retention_seconds": 59}}, "ledger.retention_seconds: must be an integer from 60 to 2592000"),
        ({"ledger": {"config_map": "Bad_Name"}}, "ledger.config_map: must be a ConfigMap name"),
        ({"secrets": {"poll_seconds": 4}}, "secrets.poll_seconds: must be an integer from 5 to 3600"),
        ({"validator": {"timeout_seconds": 0}}, "validator.timeout_seconds: must be an integer from 1 to 60"),
        ({"validator": {"binary": ""}}, "validator.binary: must be a non-empty string"),
        ({"validator": {"other": 1}}, "validator: unknown key 'other'"),
        ({"defaults": {"limits": {"max_header_bytes": 10}}}, "defaults.limits.max_header_bytes: must be an integer from 1024 to 1048576"),
        ({"defaults": {"timeouts": {"connect_ms": 0}}}, "defaults.timeouts.connect_ms: must be an integer from 1 to 60000"),
        ({"defaults": {"admin_socket_path": "relative.sock"}}, "defaults.admin_socket_path: must be an absolute path"),
        ({"distributor": {"certificate_file": "/a"}}, "distributor: missing key 'client_ca_file'"),
        ({"distributor": {**DISTRIBUTOR, "listen": {"address": "no-port"}}}, "distributor.listen.address: must be HOST:PORT"),
        ({"limits": {"max_sets": 201}}, "limits.max_sets: must be an integer from 1 to 200"),
    ],
)
def test_a_bad_set_value_names_the_key(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError) as caught:
        parse_settings(config(**changes))
    assert message in str(caught.value)


def test_sets_need_a_distributor() -> None:
    document = config(sets=[entry()])
    del document["distributor"]
    with pytest.raises(ConfigError, match="distributor: required when sets is not empty"):
        parse_settings(document)


def test_a_listener_address_is_kept_in_one_form() -> None:
    mapping = parse_settings(config(sets=[entry(listeners=[{"gateway_listener": "a", "address": "[::1]:8080"}])])).sets[0].listeners[0]
    assert mapping.address == "[::1]:8080"


def test_only_a_serving_process_looks_at_the_distributor_files(tmp_path: Path) -> None:
    paths = {name: tmp_path / name for name in ("tls.crt", "tls.key", "ca.crt")}
    document = config(distributor={"certificate_file": str(paths["tls.crt"]), "private_key_file": str(paths["tls.key"]), "client_ca_file": str(paths["ca.crt"])})
    settings = parse_settings(document)
    check_files(settings, in_cluster=False)  # `check` on a machine that has no pod mounts
    with pytest.raises(ConfigError, match="distributor.certificate_file: must be a readable file"):
        check_files(settings, in_cluster=False, serving=True)
    for path in paths.values():
        path.write_text("x")
    check_files(settings, in_cluster=False, serving=True)


def test_the_pod_watches_follow_from_the_sets_and_are_shared() -> None:
    other = {"namespace": "team-b", "statefulset": "b-dp", "pod_labels": {"app": "b"}}
    same = {**PLANE, "statefulset": "second-dp"}
    settings = parse_settings(
        config(
            sets=[
                entry(),
                entry(gateway={"namespace": "gateway-system", "name": "second"}, data_plane=same),
                entry(gateway={"namespace": "team-b", "name": "b"}, data_plane=other),
            ]
        )
    )
    assert settings.pod_watches() == (("gateway-system", "app=public-dp"), ("team-b", "app=b"))
    assert parse_settings({k: v for k, v in BASE.items() if k != "distributor"}).pod_watches() == ()


def test_the_secrets_of_all_sets_together_are_capped() -> None:
    def named(index: int, secrets: list[str]) -> dict[str, Any]:
        return entry(
            gateway={"namespace": "gateway-system", "name": f"gw{index}"},
            data_plane={**PLANE, "statefulset": f"dp{index}"},
            listeners=[{"gateway_listener": "http", "address": "0.0.0.0:8080"}],
            tls_secrets=secrets,
        )

    within = [named(0, [f"s{i}" for i in range(32)]), named(1, [f"t{i}" for i in range(32)])]
    assert len(parse_settings(config(sets=within)).sets) == 2
    shared = [named(0, [f"s{i}" for i in range(32)]), named(1, [f"s{i}" for i in range(32)])]
    assert len(parse_settings(config(sets=shared)).sets) == 2  # the same Secret of one namespace is counted once
    over = within + [named(2, ["one-more"])]
    with pytest.raises(ConfigError, match="sets: tls_secrets names at most 64 Secrets in all"):
        parse_settings(config(sets=over))
