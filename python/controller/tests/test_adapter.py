"""The adapter: a Gateway becomes one native document, the same bytes on every run (K1 design 10)."""

from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from gateway_controller import adapter
from gateway_controller.adapter import (
    ADDRESSES_UNSUPPORTED,
    FIELD_UNSUPPORTED,
    CERTIFICATE_INVALID,
    CERTIFICATE_REF_NOT_PERMITTED,
    CERTIFICATE_REF_UNSUPPORTED,
    LISTENER_CONFLICT,
    LISTENER_NAME_INVALID,
    LISTENER_PROTOCOL_UNSUPPORTED,
    LISTENER_UNMAPPED,
    REASON_LISTENERS_NOT_VALID,
    REASON_UNSUPPORTED_ADDRESS,
    REASON_UNSUPPORTED_FIELD,
    SECRET_FORBIDDEN,
    TOO_MANY_LISTENERS,
    SecretRefs,
    adapt,
    canonical,
    native_listener_id,
    secret_base,
)
from gateway_controller.ownership import set_id_for
from gateway_controller.settings import parse_settings

SET_ID = set_id_for("test-eu1", "gateway-system", "public")


def settings(listeners: list[dict[str, Any]] | None = None, tls_secrets: list[str] | None = None) -> Any:
    return parse_settings(
        {
            "cluster_id": "test-eu1",
            "namespace": "gateway-system",
            "watch_namespaces": ["gateway-system"],
            "sets": [
                {
                    "gateway": {"namespace": "gateway-system", "name": "public"},
                    "data_plane": {"namespace": "gateway-system", "statefulset": "public-dp", "pod_labels": {"app": "public-dp"}},
                    "listeners": listeners
                    or [{"gateway_listener": "http", "address": "0.0.0.0:8080"}, {"gateway_listener": "https", "address": "0.0.0.0:8443", "http2": True}],
                    "tls_secrets": tls_secrets if tls_secrets is not None else ["public-tls"],
                }
            ],
            "distributor": {"certificate_file": "/a", "private_key_file": "/b", "client_ca_file": "/c"},
        }
    )


def gateway(*listeners: dict[str, Any], addresses: bool = False, extra: tuple[str, ...] = (), count: int | None = None) -> dict[str, Any]:
    return {
        "metadata": {"namespace": "gateway-system", "name": "public", "uid": "u-1", "generation": 3},
        "spec": {
            "gatewayClassName": "zaaf",
            "listeners": list(listeners),
            "listener_count": len(listeners) if count is None else count,
            "addresses": addresses,
            "extra_fields": list(extra),
        },
        "status": {"conditions": []},
    }


def http(name: str = "http") -> dict[str, Any]:
    return {"name": name, "port": 80, "protocol": "HTTP"}


def https(name: str = "https", ref: dict[str, Any] | None = None, **tls: Any) -> dict[str, Any]:
    block: dict[str, Any] = {"mode": "Terminate", "certificateRefs": [ref or {"name": "public-tls"}], "options": False, "extra_fields": []}
    block.update(tls)
    return {"name": name, "port": 443, "protocol": "HTTPS", "tls": block}


READY = {"public-tls": SecretRefs("s-aaa-crt", "s-aaa-key")}


def run(gw: dict[str, Any], secrets: dict[str, Any] | None = None, **kw: Any) -> Any:
    entry = settings(**kw)
    return adapt(entry, entry.sets[0], SET_ID, gw, READY if secrets is None else secrets)


def test_an_http_gateway_becomes_a_native_document_with_empty_tables() -> None:
    result = run(gateway(http()), tls_secrets=[])
    assert result.accepted and result.problems == () and result.reason is None
    doc = result.document
    assert doc is not None
    assert doc["apiVersion"] == "gateway.example.org/v1alpha1" and doc["kind"] == "GatewayConfig"
    assert doc["metadata"]["name"] == f"k8s-{SET_ID.hex[:12]}"
    spec = doc["spec"]
    assert spec["listeners"] == [{"id": "http", "address": "0.0.0.0:8080", "protocol": "HTTP", "http2": False}]
    assert spec["backends"] == [] and spec["routes"] == [] and spec["policies"] == [] and spec["plugins"] == []
    assert spec["admin"] == {"socket_path": "/run/gateway/admin.sock"}
    assert spec["telemetry"]["metrics_address"] == "127.0.0.1:9090"
    assert spec["limits"]["max_in_flight"] == 1024 and spec["timeouts"]["connect_ms"] == 1000


def test_the_bytes_and_the_digest_do_not_depend_on_the_input_order() -> None:
    a, b = http("alpha"), http("beta")
    listeners = [
        {"gateway_listener": "alpha", "address": "0.0.0.0:8080"},
        {"gateway_listener": "beta", "address": "0.0.0.0:8081"},
    ]
    first = run(gateway(a, b), tls_secrets=[], listeners=listeners)
    for seed in range(5):
        order = [a, b]
        random.Random(seed).shuffle(order)
        shuffled = list(listeners)
        random.Random(seed + 1).shuffle(shuffled)
        again = run(gateway(*order), tls_secrets=[], listeners=shuffled)
        assert again.content == first.content and again.sha256 == first.sha256
    assert first.sha256 == hashlib.sha256(first.content).hexdigest()
    assert first.content == canonical(json.loads(first.content))


def test_the_document_does_not_depend_on_the_gateway_generation_or_uid() -> None:
    one = run(gateway(http()), tls_secrets=[])
    other = gateway(http())
    other["metadata"].update({"generation": 99, "uid": "u-2", "resourceVersion": "12"})
    assert run(other, tls_secrets=[]).content == one.content


def test_the_canonical_form_is_compact_sorted_and_not_ascii_escaped() -> None:
    assert canonical({"b": 1, "a": {"d": "é", "c": [1, 2]}}) == '{"a":{"c":[1,2],"d":"é"},"b":1}'.encode()


def test_https_carries_secret_refs_and_the_capabilities_follow() -> None:
    result = run(gateway(http(), https()))
    assert result.accepted
    doc = result.document
    assert doc is not None
    https_listener = next(item for item in doc["spec"]["listeners"] if item["id"] == "https")
    assert https_listener["tls"] == {"certificate_ref": "s-aaa-crt", "private_key_ref": "s-aaa-key"}
    assert https_listener["http2"] is True
    assert result.required == ("routing", "managed", "https_listeners", "managed_staleness", "secret_bundle", "kubernetes_source")
    assert result.secret_names == ("public-tls",)


def test_an_http_only_gateway_requires_no_secret_capabilities() -> None:
    result = run(gateway(http()), tls_secrets=[])
    assert result.required == ("routing", "managed", "managed_staleness", "kubernetes_source")
    assert result.secret_names == ()


def test_the_secret_ids_are_derived_from_the_namespace_and_the_name() -> None:
    base = secret_base("gateway-system", "public-tls")
    assert base == "s-" + hashlib.sha256(b"gateway-system/public-tls").hexdigest()[:24] and len(base) == 26


def test_listener_ids_follow_the_native_pattern() -> None:
    assert native_listener_id("http") == "http"
    assert native_listener_id("a" * 63) == "a" * 63
    assert native_listener_id("8080") == "l-8080"  # a digit first needs the prefix
    assert native_listener_id("1" + "a" * 60) == "l-" + "1" + "a" * 60  # 61 characters, 63 with the prefix
    assert native_listener_id("1" + "a" * 61) is None  # the prefix would not fit
    assert native_listener_id("Bad_Name") is None
    assert native_listener_id("") is None


def test_a_prefixed_id_that_collides_with_a_plain_one_is_a_listener_conflict() -> None:
    listeners = [{"gateway_listener": "80", "address": "0.0.0.0:8080"}, {"gateway_listener": "l-80", "address": "0.0.0.0:8081"}]
    result = run(gateway(http("80"), http("l-80")), tls_secrets=[], listeners=listeners)
    assert not result.accepted and result.reason == REASON_LISTENERS_NOT_VALID
    assert [(p.listener, p.code) for p in result.problems] == [("l-80", LISTENER_CONFLICT)]


def test_a_listener_without_a_mapping_is_refused_by_name() -> None:
    result = run(gateway(http("other")), tls_secrets=[])
    assert [(p.listener, p.code) for p in result.problems] == [("other", LISTENER_UNMAPPED)]
    assert result.message() == "listener other: listener_unmapped"


def test_a_listener_name_that_cannot_be_an_id_is_refused() -> None:
    result = run(gateway(http("1" + "a" * 61)), tls_secrets=[])
    assert [p.code for p in result.problems] == [LISTENER_NAME_INVALID]


def test_protocols_other_than_http_and_https_are_not_served() -> None:
    for protocol in ("TLS", "TCP", "UDP"):
        result = run(gateway({"name": "http", "port": 80, "protocol": protocol}), tls_secrets=[])
        assert [p.code for p in result.problems] == [LISTENER_PROTOCOL_UNSUPPORTED], protocol
    with_tls = {"name": "http", "port": 80, "protocol": "HTTP", "tls": {"mode": "Terminate", "certificateRefs": [], "options": False, "extra_fields": []}}
    assert [p.code for p in run(gateway(with_tls), tls_secrets=[]).problems] == [CERTIFICATE_REF_UNSUPPORTED]


def test_unsupported_tls_shapes_are_named_with_one_code_each() -> None:
    cases = {
        "passthrough": (https(mode="Passthrough"), CERTIFICATE_REF_UNSUPPORTED),
        "options": (https(options=True), CERTIFICATE_REF_UNSUPPORTED),
        "extra": (https(extra_fields=["frontendValidation"]), CERTIFICATE_REF_UNSUPPORTED),
        "two refs": (https(certificateRefs=[{"name": "public-tls"}, {"name": "other"}]), CERTIFICATE_REF_UNSUPPORTED),
        "no refs": (https(certificateRefs=[]), CERTIFICATE_REF_UNSUPPORTED),
        "other kind": (https(ref={"name": "public-tls", "kind": "ConfigMap"}), CERTIFICATE_REF_UNSUPPORTED),
        "other group": (https(ref={"name": "public-tls", "group": "example.org"}), CERTIFICATE_REF_UNSUPPORTED),
        "other namespace": (https(ref={"name": "public-tls", "namespace": "team-a"}), CERTIFICATE_REF_NOT_PERMITTED),
        "not listed": (https(ref={"name": "private-tls"}), SECRET_FORBIDDEN),
    }
    for label, (listener, code) in cases.items():
        result = run(gateway(listener))
        assert [p.code for p in result.problems] == [code], label
        assert result.reason == REASON_LISTENERS_NOT_VALID, label


def test_a_same_namespace_reference_may_name_the_namespace() -> None:
    result = run(gateway(https(ref={"name": "public-tls", "namespace": "gateway-system", "kind": "Secret", "group": ""})))
    assert result.accepted


def test_a_secret_that_failed_its_check_names_its_code() -> None:
    for state in (CERTIFICATE_INVALID, SECRET_FORBIDDEN):
        result = run(gateway(https()), secrets={"public-tls": state})
        assert [(p.listener, p.code) for p in result.problems] == [("https", state)]
    assert [p.code for p in run(gateway(https()), secrets={}).problems] == [CERTIFICATE_INVALID]


def test_the_messages_name_listeners_and_codes_only() -> None:
    hostile = https(ref={"name": "private-tls\nsecret"})
    result = run(gateway(hostile))
    assert "private-tls" not in result.message() and "\n" not in result.message()
    assert result.message() == "listener https: secret_forbidden"


def test_the_message_names_at_most_five_problems() -> None:
    names = [f"l{i}" for i in range(8)]
    result = run(gateway(*[http(n) for n in names]), tls_secrets=[])
    assert len(result.problems) == 8
    assert result.message().count("listener_unmapped") == 5 and result.message().endswith("and 3 more")


def test_addresses_unsupported_fields_and_the_listener_count_are_gateway_level() -> None:
    assert run(gateway(http(), addresses=True)).reason == REASON_UNSUPPORTED_ADDRESS
    assert run(gateway(http(), extra=("infrastructure",))).reason == REASON_UNSUPPORTED_FIELD
    assert run(gateway(*[http(f"l{i}") for i in range(3)], count=65)).reason == REASON_LISTENERS_NOT_VALID
    assert run(gateway()).reason == REASON_LISTENERS_NOT_VALID


def test_every_gateway_level_reason_is_one_the_gateway_api_defines() -> None:
    standard = {"Accepted", "ListenersNotValid", "UnsupportedAddress", "InvalidParameters", "Pending"}
    assert {REASON_LISTENERS_NOT_VALID, REASON_UNSUPPORTED_ADDRESS, REASON_UNSUPPORTED_FIELD} <= standard
    refused = run(gateway(http(), extra=("infrastructure",)))
    assert refused.message() == FIELD_UNSUPPORTED, "the detail is in the message, not in a reason of our own"


def test_an_untouched_secret_that_no_listener_uses_is_not_listed() -> None:
    result = run(gateway(http()), secrets=READY, tls_secrets=["public-tls"])
    assert result.accepted and result.secret_names == ()
    assert "secret_bundle" not in result.required


def test_a_secret_state_that_is_not_a_fixed_code_is_never_repeated() -> None:
    value = "-----" + "BEGIN " + "PRIVATE KEY" + "-----" + "\nQUJDREVGRw=="
    result = run(gateway(http(), https()), secrets={"public-tls": value})
    assert not result.accepted and result.reason == REASON_LISTENERS_NOT_VALID
    assert [(p.listener, p.code) for p in result.problems] == [("https", CERTIFICATE_INVALID)]
    assert result.message() == "listener https: certificate_invalid"
    assert "BEGIN" not in result.message() and "QUJD" not in result.message()
    assert all("BEGIN" not in p.code and "QUJD" not in p.code for p in result.problems)


def test_the_gateway_level_detail_codes_are_named() -> None:
    assert run(gateway(http(), addresses=True)).message() == ADDRESSES_UNSUPPORTED
    assert run(gateway(http(), extra=("infrastructure",))).message() == FIELD_UNSUPPORTED


def test_more_listeners_than_the_limit_name_their_own_code() -> None:
    result = run(gateway(*[http(f"l{i}") for i in range(3)], count=65))
    assert [(p.listener, p.code) for p in result.problems] == [("", TOO_MANY_LISTENERS)]


def test_a_document_over_the_nodes_4_mib_cap_is_refused_and_one_at_the_cap_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    assert adapter.MAX_DOCUMENT_BYTES == 4 * 1024 * 1024  # the node's payload cap
    size = len(run(gateway(http()), tls_secrets=[]).content)
    monkeypatch.setattr(adapter, "MAX_DOCUMENT_BYTES", size)  # no listener-only document reaches 4 MiB, so the cap is moved to the document
    assert run(gateway(http()), tls_secrets=[]).accepted
    monkeypatch.setattr(adapter, "MAX_DOCUMENT_BYTES", size - 1)
    result = run(gateway(http()), tls_secrets=[])
    assert not result.accepted and result.reason == REASON_LISTENERS_NOT_VALID
    assert [(p.listener, p.code) for p in result.problems] == [("", TOO_MANY_LISTENERS)]


def test_a_hostile_listener_name_is_refused_and_never_printed() -> None:
    result = run(gateway(http("Bad\nName; secret")), tls_secrets=[])
    assert [p.code for p in result.problems] == [LISTENER_NAME_INVALID]
    assert result.message() == "listener ?: listener_name_invalid"


def test_an_empty_tls_mode_means_terminate() -> None:
    assert run(gateway(https(mode=""))).accepted


def test_an_https_listener_without_a_tls_block_is_refused() -> None:
    result = run(gateway({"name": "https", "port": 443, "protocol": "HTTPS"}))
    assert [(p.listener, p.code) for p in result.problems] == [("https", CERTIFICATE_REF_UNSUPPORTED)]


def test_a_secret_shared_by_two_listeners_is_listed_once() -> None:
    listeners = [{"gateway_listener": "https", "address": "0.0.0.0:8443"}, {"gateway_listener": "alt", "address": "0.0.0.0:9443"}]
    result = run(gateway(https(), https("alt")), listeners=listeners)
    assert result.accepted and result.secret_names == ("public-tls",)
    assert result.required.count("secret_bundle") == 1


def test_the_secret_names_come_back_sorted_whatever_the_listener_order() -> None:
    listeners = [{"gateway_listener": "b", "address": "0.0.0.0:8443"}, {"gateway_listener": "a", "address": "0.0.0.0:9443"}]
    secrets = {"public-tls": SecretRefs("s-1-crt", "s-1-key"), "alpha-tls": SecretRefs("s-2-crt", "s-2-key")}
    result = run(
        gateway(https("b", ref={"name": "public-tls"}), https("a", ref={"name": "alpha-tls"})),
        secrets=secrets,
        listeners=listeners,
        tls_secrets=["public-tls", "alpha-tls"],
    )
    assert result.accepted and result.secret_names == ("alpha-tls", "public-tls")


def test_the_mapping_decides_http2_on_an_https_listener() -> None:
    result = run(gateway(https()), listeners=[{"gateway_listener": "https", "address": "0.0.0.0:8443"}])
    assert result.document is not None
    assert result.document["spec"]["listeners"][0]["http2"] is False


_PROCESS_SCRIPT = """
import sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import test_adapter as t
r = t.run(t.gateway(t.http("beta"), t.http("alpha"), t.https()), listeners=[
    {"gateway_listener": "beta", "address": "0.0.0.0:8081"},
    {"gateway_listener": "alpha", "address": "0.0.0.0:8080"},
    {"gateway_listener": "https", "address": "0.0.0.0:8443", "http2": True},
])
assert r.accepted
sys.stdout.write(r.sha256 + " " + r.content.decode())
"""


def test_two_processes_with_different_hash_seeds_build_the_same_bytes() -> None:
    here = Path(__file__).resolve().parent
    outputs = []
    for seed in ("0", "12345"):
        done = subprocess.run(
            [sys.executable, "-c", _PROCESS_SCRIPT, str(here.parent / "src"), str(here)],
            env={"PYTHONHASHSEED": seed, **{key: value for key, value in os.environ.items() if key == "PYTHONPATH"}},  # the core is on the path of a source checkout
            capture_output=True,
            text=True,
            check=True,
        )
        outputs.append(done.stdout)
    assert outputs[0] == outputs[1] and len(outputs[0].split(" ", 1)[0]) == 64
