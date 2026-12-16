from __future__ import annotations

import copy

from zaaf_console.restart_check import restart_required

BASE = {
    "spec": {
        "listeners": [
            {"id": "http", "address": "127.0.0.1:8080", "protocol": "HTTP"},
            {"id": "https", "address": "127.0.0.1:8443", "protocol": "HTTPS", "http2": True,
             "tls": {"certificate_file": "/etc/gateway/tls/cert.pem", "private_key_file": "/etc/gateway/tls/key.pem"}},
        ],
        "admin": {"socket_path": "/run/gateway/admin.sock"},
        "telemetry": {"metrics_address": "127.0.0.1:9090"},
        "routes": [],
    }
}


def changed(mutate) -> dict:
    document = copy.deepcopy(BASE)
    mutate(document["spec"])
    return document


def pointers(candidate: dict) -> list[str]:
    return [p["pointer"] for p in restart_required(BASE, candidate)]


def test_reloadable_changes_need_no_restart() -> None:
    assert pointers(changed(lambda s: s["routes"].append({"id": "x"}))) == []
    # A tls block on an HTTP listener is ignored by the compiler, so it is not a restart change.
    assert pointers(changed(lambda s: s["listeners"][0].update(tls={"certificate_file": "a", "private_key_file": "b"}))) == []


def test_listener_and_endpoint_changes_need_a_restart() -> None:
    def edit(s: dict) -> None:
        s["listeners"][0]["address"] = "127.0.0.1:8081"
        s["listeners"][1]["http2"] = False
        s["listeners"][1]["tls"]["certificate_file"] = "/etc/gateway/tls/other.pem"
        s["admin"]["socket_path"] = "/run/other/admin.sock"
        s["telemetry"]["metrics_address"] = "127.0.0.1:9091"

    assert pointers(changed(edit)) == [
        "/spec/listeners/0/address",
        "/spec/listeners/1/http2",
        "/spec/listeners/1/tls",
        "/spec/admin/socket_path",
        "/spec/telemetry/metrics_address",
    ]


def test_listener_count_change_is_one_problem() -> None:
    assert pointers(changed(lambda s: s["listeners"].pop())) == ["/spec/listeners"]


def test_messages_never_contain_values() -> None:
    problems = restart_required(BASE, changed(lambda s: s["listeners"][0].update(address="10.9.8.7:1234")))
    assert all("10.9.8.7" not in p["message"] for p in problems)
    assert problems[0]["code"] == "RESTART_REQUIRED"


def test_listener_id_and_protocol_changes_need_a_restart() -> None:
    assert pointers(changed(lambda s: s["listeners"][0].update(id="renamed"))) == ["/spec/listeners/0/id"]
    # HTTP -> HTTPS with a tls block: the protocol and the new certificate/key paths both need one.
    def to_tls(s: dict) -> None:
        s["listeners"][0].update(protocol="HTTPS", tls={"certificate_file": "a", "private_key_file": "b"})

    assert pointers(changed(to_tls)) == ["/spec/listeners/0/protocol", "/spec/listeners/0/tls"]


def test_key_path_change_needs_a_restart() -> None:
    assert pointers(changed(lambda s: s["listeners"][1]["tls"].update(private_key_file="/etc/gateway/tls/k2.pem"))) == [
        "/spec/listeners/1/tls"
    ]


def test_http2_default_false_is_the_same_as_explicit_false() -> None:
    assert pointers(changed(lambda s: s["listeners"][0].update(http2=False))) == []


def test_equivalent_socket_address_spellings_are_not_a_restart() -> None:
    # gatewayd compares parsed socket addresses, not text.
    base = copy.deepcopy(BASE)
    base["spec"]["listeners"][0]["address"] = "[::1]:8080"
    other = copy.deepcopy(base)
    other["spec"]["listeners"][0]["address"] = "[0:0:0:0:0:0:0:1]:8080"
    assert restart_required(base, other) == []
    other["spec"]["listeners"][0]["address"] = "[::1]:8081"
    assert [p["pointer"] for p in restart_required(base, other)] == ["/spec/listeners/0/address"]


def test_garbled_documents_do_not_raise() -> None:
    assert restart_required({}, {}) == []
    assert restart_required(BASE, {"spec": {"listeners": ["x", 3]}}) != []
    assert [p["pointer"] for p in restart_required({"spec": {"listeners": [None]}}, {"spec": {"listeners": [{"id": "a"}]}})] == [
        "/spec/listeners/0/id"
    ]


def test_client_ip_changes_need_no_restart() -> None:
    """E1a: `client_ip` is read per request from the pinned snapshot (hot)."""
    trusted = {"trusted_proxies": ["10.0.0.0/8"], "header": "forwarded", "max_hops": 3}
    assert pointers(changed(lambda s: s["listeners"][0].update(client_ip=trusted))) == []
    with_client_ip = changed(lambda s: s["listeners"][0].update(client_ip=trusted))
    assert [p["pointer"] for p in restart_required(with_client_ip, BASE)] == []


def test_route_filters_need_no_restart() -> None:
    """E1b: route `filters` are compiled into the snapshot and read per request (hot)."""
    filters = [{"type": "url_rewrite", "hostname": "orders.internal"}]
    candidate = changed(lambda s: s["routes"].append({"id": "x", "filters": filters}))
    assert pointers(candidate) == []
    assert [p["pointer"] for p in restart_required(candidate, BASE)] == []
