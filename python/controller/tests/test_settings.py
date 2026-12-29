from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from gateway_controller.settings import KEYS, ConfigError, check_files, load_settings, parse_settings

REPO_ROOT = Path(__file__).resolve().parents[3]
SCHEMA = REPO_ROOT / "contracts" / "config" / "controller-v1alpha1.schema.json"

MINIMAL: dict[str, Any] = {
    "cluster_id": "test-eu1",
    "namespace": "gateway-system",
    "watch_namespaces": ["gateway-system"],
}


def config(**changes: Any) -> dict[str, Any]:
    document = deepcopy(MINIMAL)
    document.update(changes)
    return document


def test_a_minimal_config_gets_the_documented_defaults() -> None:
    settings = parse_settings(MINIMAL)
    assert settings.controller_name == "gateway.example.org/controller"
    assert settings.installation == "gateway-system/zaaf-gracia-controller"
    assert (settings.health_host, settings.health_port) == ("127.0.0.1", 8472)
    assert settings.leader.lease_duration_seconds == 15
    assert settings.leader.renew_deadline_seconds == 10
    assert settings.leader.retry_period_seconds == 2
    assert (settings.limits.max_gateways, settings.limits.max_classes) == (500, 100)
    assert (settings.queue.workers, settings.queue.resync_seconds) == (2, 600)
    assert settings.kube.api_server is None


def test_the_full_shape_is_read() -> None:
    settings = parse_settings(
        config(
            controller_name="example.org/gw",
            leader={"lease_name": "lead", "lease_duration_seconds": 30, "renew_deadline_seconds": 20, "retry_period_seconds": 5},
            health={"address": "[::1]:0"},
            kube={"api_server": "http://127.0.0.1:9999", "token_file": "/t", "ca_file": None},
            limits={"max_gateways": 10, "max_classes": 3},
            queue={"workers": 4, "resync_seconds": 60},
        )
    )
    assert settings.health_host == "::1"
    assert settings.kube.api_server == "http://127.0.0.1:9999" and settings.kube.ca_file is None
    assert settings.limits.max_gateways == 10 and settings.watch_namespaces == ("gateway-system",)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"cluster_id": "Bad_Name"}, "cluster_id: must be a lower-case name"),
        ({"namespace": "a.b"}, "namespace: must be a namespace name"),
        ({"watch_namespaces": []}, "watch_namespaces: must be a list of 1 to"),
        ({"watch_namespaces": ["a", "a"]}, "watch_namespaces: names must be unique"),
        ({"watch_namespaces": [f"ns{i}" for i in range(101)]}, "watch_namespaces: must be a list of 1 to 100"),
        ({"watch_namespaces": ["a", "b", "c"], "limits": {"max_gateways": 2}}, "watch_namespaces: every namespace needs at least one slot"),
        ({"watch_namespaces": ["ok", "Bad"]}, "watch_namespaces[]: must be one of the namespace names"),
        ({"controller_name": "no-slash"}, "controller_name: must be a domain-prefixed path"),
        ({"surprise": 1}, "config: unknown key 'surprise'"),
        ({"pods": []}, "config: unknown key 'pods'"),  # the pod watches follow from `sets`; there is no key of their own
        ({"leader": {"lease_duration_seconds": 10, "renew_deadline_seconds": 10}}, "leader: retry_period_seconds x 1.2"),
        ({"leader": {"retry_period_seconds": 9}}, "leader: retry_period_seconds x 1.2"),
        ({"leader": {"lease_duration_seconds": True}}, "leader.lease_duration_seconds: must be an integer from 5 to 300"),
        ({"health": {"address": "0.0.0.0"}}, "health.address: must be HOST:PORT"),
        ({"health": {"address": "::1:80"}}, "health.address: must be HOST:PORT"),
        ({"kube": {"api_server": "http://10.0.0.1:80"}}, "kube.api_server: plain http is allowed for a loopback address only"),
        ({"kube": {"api_server": "https://host/path"}}, "kube.api_server: must be an http(s) URL with a host and no path"),
        ({"kube": {"api_server": "https://user@host"}}, "kube.api_server: must be an http(s) URL with a host and no path"),
        ({"kube": {"api_server": "ftp://host"}}, "kube.api_server: must be an http(s) URL with a host and no path"),
        ({"limits": {"max_gateways": 0}}, "limits.max_gateways: must be an integer from 1 to 5000"),
        ({"queue": {"workers": 9}}, "queue.workers: must be an integer from 1 to 8"),
        ({"queue": {"resync_seconds": 5}}, "queue.resync_seconds: must be an integer from 60 to 86400"),
    ],
)
def test_a_bad_value_names_the_key_and_never_echoes_the_value(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError) as caught:
        parse_settings(config(**changes))
    assert message in str(caught.value)


def test_a_missing_required_key_is_named() -> None:
    document = config()
    del document["watch_namespaces"]
    with pytest.raises(ConfigError, match="config: missing key 'watch_namespaces'"):
        parse_settings(document)


def test_a_value_is_never_echoed() -> None:
    with pytest.raises(ConfigError) as caught:
        parse_settings(config(cluster_id="SUPER-SECRET-MARKER"))
    assert "SUPER-SECRET-MARKER" not in str(caught.value)


def test_a_document_of_the_wrong_type_is_a_config_error() -> None:
    with pytest.raises(ConfigError, match="config: must be an object"):
        parse_settings([])


def test_load_reports_unreadable_and_invalid_files(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot be read"):
        load_settings(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_bytes(b"\xff{")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_settings(bad)
    good = tmp_path / "good.json"
    good.write_text(json.dumps(MINIMAL))
    assert load_settings(good).cluster_id == "test-eu1"


def test_check_files_looks_only_at_what_the_config_names(tmp_path: Path) -> None:
    # No api_server named and not in a pod: nothing to look at (CI runs `check` on a laptop).
    check_files(parse_settings(MINIMAL), in_cluster=False)
    token = tmp_path / "token"
    token.write_text("x")
    named = parse_settings(config(kube={"api_server": "http://127.0.0.1:1", "token_file": str(token), "ca_file": None}))
    check_files(named, in_cluster=False)
    missing = parse_settings(config(kube={"api_server": "http://127.0.0.1:1", "token_file": str(tmp_path / "nope"), "ca_file": None}))
    with pytest.raises(ConfigError, match="kube.token_file"):
        check_files(missing, in_cluster=False)
    with pytest.raises(ConfigError, match="kube.token_file"):
        check_files(parse_settings(MINIMAL), in_cluster=True)
    https = parse_settings(config(kube={"api_server": "https://127.0.0.1:1", "token_file": str(token), "ca_file": str(tmp_path / "ca.crt")}))
    with pytest.raises(ConfigError, match="kube.ca_file"):
        check_files(https, in_cluster=False)


def test_the_schema_file_lists_exactly_the_keys_the_parser_accepts() -> None:
    schema = json.loads(SCHEMA.read_text())
    properties = schema["properties"]
    sets = properties["sets"]["items"]
    nodes: dict[str, dict[str, Any]] = {
        "": schema,
        "leader": properties["leader"],
        "health": properties["health"],
        "kube": properties["kube"],
        "limits": properties["limits"],
        "queue": properties["queue"],
        "sets[]": sets,
        "sets[].gateway": sets["properties"]["gateway"],
        "sets[].data_plane": sets["properties"]["data_plane"],
        "sets[].listeners[]": sets["properties"]["listeners"]["items"],
        "defaults": properties["defaults"],
        "defaults.limits": properties["defaults"]["properties"]["limits"],
        "defaults.timeouts": properties["defaults"]["properties"]["timeouts"],
        "distributor": properties["distributor"],
        "distributor.listen": properties["distributor"]["properties"]["listen"],
        "ledger": properties["ledger"],
        "secrets": properties["secrets"],
        "validator": properties["validator"],
    }
    assert set(nodes) == set(KEYS)
    for path, node in nodes.items():
        assert node["additionalProperties"] is False, path
        assert set(node["properties"]) == KEYS[path], path
    assert set(schema["required"]) == {"cluster_id", "namespace", "watch_namespaces"}


@pytest.mark.parametrize(
    ("duration", "deadline", "retry"),
    [(15, 14, 10), (15, 13, 2), (15, 14, 1), (30, 29, 5)],
)
def test_a_timing_that_lets_leader_work_outlive_the_lease_is_refused(duration: int, deadline: int, retry: int) -> None:
    # The elector looks at the deadline once per step and a step can come 1.2 retry periods after the
    # last, so work can run until deadline + 1.2 x retry: that has to be before the Lease can be taken.
    document = config(leader={"lease_duration_seconds": duration, "renew_deadline_seconds": deadline, "retry_period_seconds": retry})
    with pytest.raises(ConfigError, match="renew_deadline_seconds plus retry_period_seconds x 1.2 must be below lease_duration_seconds"):
        parse_settings(document)


@pytest.mark.parametrize(("duration", "deadline", "retry"), [(15, 10, 2), (15, 12, 2), (30, 20, 5), (5, 3, 1)])
def test_timings_with_room_between_the_last_possible_stop_and_the_lease_are_accepted(duration: int, deadline: int, retry: int) -> None:
    settings = parse_settings(config(leader={"lease_duration_seconds": duration, "renew_deadline_seconds": deadline, "retry_period_seconds": retry}))
    assert (settings.leader.lease_duration_seconds, settings.leader.renew_deadline_seconds, settings.leader.retry_period_seconds) == (duration, deadline, retry)
    assert deadline + retry * 1.2 < duration


def test_an_invalid_ca_file_is_a_config_error_not_a_crash(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("x")
    for content in (b"this is not a certificate", b""):
        ca = tmp_path / "ca.crt"
        ca.write_bytes(content)
        https = parse_settings(config(kube={"api_server": "https://127.0.0.1:1", "token_file": str(token), "ca_file": str(ca)}))
        with pytest.raises(ConfigError, match="kube.ca_file: must be a file of PEM certificates"):
            check_files(https, in_cluster=False)
