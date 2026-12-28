"""The reserved `x-zaaf-auth` request headers (E2b1): a client can never send one to an upstream, in any
spelling, on any kind of route; the gateway sets the hyphen spelling itself, only on request."""

from __future__ import annotations

import json
import socket

import httpx
import pytest

from conftest import backend, make_config
from test_policy import HOST, jwks, jwt_policy, policy_config, signing_key, trust, wait_for  # noqa: F401

# Every spelling a CGI-style upstream could read as the trusted header.
SPELLINGS = [
    "x-zaaf-auth-consumer",
    "X-Zaaf-Auth-Consumer",
    "x_zaaf_auth_consumer",
    "X_ZAAF_AUTH_CONSUMER",
    "X_Zaaf-Auth_Consumer",
    "x-zaaf-auth",
    "X_ZAAF_AUTH",
    "x-zaaf-auth-",
    "x-zaaf-auth-roles",
    "x_zaaf_auth_tenant",
]


def reserved(name: str) -> bool:
    n = name.lower().replace("_", "-")
    return n == "x-zaaf-auth" or n.startswith("x-zaaf-auth-")


def raw_get(port: int, path: str, headers: list[tuple[str, str]]) -> tuple[int, dict]:
    """HTTP/1.1 request with the header lines exactly as given (case, underscores, duplicates)."""
    lines = [f"GET {path} HTTP/1.1", "Host: api.localhost", "Connection: close"]
    lines += [f"{name}: {value}" for name, value in headers]
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    if b"transfer-encoding: chunked" in head.lower():
        body = b"".join(body.split(b"\r\n")[1::2])
    return status, json.loads(body) if body.startswith(b"{") else {}


def upstream_names(payload: dict) -> list[str]:
    return [name for name, _ in payload["headers"]]


def spoof(extra: list[tuple[str, str]] | None = None) -> list[tuple[str, str]]:
    headers = [(name, "jwt:root") for name in SPELLINGS]
    headers += [("x-zaaf-auth-consumer", "jwt:second-line"), ("x-zaaf-authx", "kept")]
    return headers + (extra or [])


def three_routes(port: int, upstream: str, jwt_url: str, forward: bool, http2: bool = False) -> dict:
    """/api authenticated, /open without a policy; any other path has no route (404) and is not tested."""
    identity = {"forward": True, "role_claim": ["roles"], "tenant_claim": "tid"} if forward else {}
    config = policy_config(port, upstream, [jwt_policy(jwt_url, identity=identity)], ["jwt"])
    config["spec"]["listeners"][0]["http2"] = http2
    open_route = json.loads(json.dumps(config["spec"]["routes"][0]))
    open_route.update(id="open", policy_ids=[])
    open_route["matches"][0]["path"]["value"] = "/open"
    config["spec"]["routes"].append(open_route)
    return config


def test_no_spelling_reaches_the_upstream_on_any_route(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    gw = start_gateway(three_routes(port, echo().address, jwks.url, forward=False), env=trust)
    token = signing_key.token("alice")
    wait_for(lambda: raw_get(port, "/api/x", [("authorization", f"Bearer {token}")])[0] == 200)

    # Authenticated route, with and without a valid token; and a route that binds no policy.
    for path, extra, expected in [
        ("/api/x", [("authorization", f"Bearer {token}")], 200),
        ("/api/x", [], 401),
        ("/open/x", [], 200),
    ]:
        status, payload = raw_get(port, path, spoof(extra))
        assert status == expected, path
        if status == 200:
            seen = upstream_names(payload)
            assert not [n for n in seen if reserved(n)], (path, seen)
            assert "x-zaaf-authx" in seen  # a neighbour that is not in the prefix is untouched
    # The gateway sets nothing when `identity.forward` is off.
    assert not [n for n in upstream_names(raw_get(port, "/api/x", [("authorization", f"Bearer {token}")])[1])
                if reserved(n)]
    # The strip does not change what the access log records.
    lines = gw.access_log(until=lambda l: len(l) >= 4)
    assert all("x-zaaf" not in json.dumps(line).lower() for line in lines)


def test_http2_clients_are_stripped_too(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    start_gateway(three_routes(port, echo().address, jwks.url, forward=False, http2=True), env=trust)
    token = signing_key.token("alice")
    with httpx.Client(http1=False, http2=True, timeout=10) as client:
        def ask(extra):
            headers = {"host": "api.localhost", **extra}
            return client.get(f"http://127.0.0.1:{port}/api/x", headers=headers)
        wait_for(lambda: ask({"authorization": f"Bearer {token}"}).status_code == 200)
        spoofed = {name.lower(): "jwt:root" for name in SPELLINGS}
        spoofed["authorization"] = f"Bearer {token}"
        response = ask(spoofed)
        assert response.status_code == 200
        assert response.http_version == "HTTP/2"
        seen = upstream_names(response.json())
        assert not [n for n in seen if reserved(n)], seen


def test_forward_sets_only_the_hyphen_spelling_from_the_identity(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    start_gateway(three_routes(port, echo().address, jwks.url, forward=True), env=trust)
    token = signing_key.token("alice", scope="orders:write orders:read", roles=["ops", "viewer"], tid="acme")
    headers = [("authorization", f"Bearer {token}")]
    wait_for(lambda: raw_get(port, "/api/x", headers)[0] == 200)
    status, payload = raw_get(port, "/api/x", spoof(headers))
    assert status == 200
    seen = payload["headers"]
    names = [n for n, _ in seen]
    ours = {n: v for n, v in seen if reserved(n)}
    assert ours == {
        "x-zaaf-auth-method": "jwt",
        "x-zaaf-auth-consumer": "jwt:alice",
        "x-zaaf-auth-tenant": "acme",
        "x-zaaf-auth-scopes": "orders:read orders:write",
        "x-zaaf-auth-roles": "ops viewer",
    }
    assert len([n for n in names if reserved(n)]) == len(ours)  # no duplicate line, no underscore variant
    # A route without the policy gets nothing, even for a client that tries.
    assert not [n for n in upstream_names(raw_get(port, "/open/x", spoof())[1]) if reserved(n)]


def test_an_oversize_identity_value_is_dropped_not_truncated(start_gateway, echo, port, jwks, trust, signing_key):  # noqa: F811
    gw = start_gateway(three_routes(port, echo().address, jwks.url, forward=True), env=trust)
    many = " ".join(f"scope-{n:0>30}" for n in range(60))  # more than 2 KiB once joined
    token = signing_key.token("alice", scope=many, tid="acme")
    headers = [("authorization", f"Bearer {token}")]
    wait_for(lambda: raw_get(port, "/api/x", headers)[0] == 200)
    status, payload = raw_get(port, "/api/x", headers)
    names = upstream_names(payload)
    assert status == 200 and "x-zaaf-auth-scopes" not in names and "x-zaaf-auth-consumer" in names
    text = httpx.get(gw.metrics_url, timeout=5).text
    dropped = [line for line in text.splitlines() if line.startswith("gatewayd_identity_headers_dropped_total ")]
    assert dropped and int(dropped[0].split()[1]) >= 1
    lines = gw.access_log(until=lambda l: any("identity_headers_dropped" in x for x in l))
    assert any(x.get("identity_headers_dropped") == 1 for x in lines)


@pytest.mark.parametrize("name", ["x-zaaf-auth-consumer", "x_zaaf_auth_consumer", "x-zaaf-auth"])
def test_a_filter_naming_the_prefix_is_refused_at_start(start_gateway, echo, port, name):
    config = make_config(port, [backend("echo", echo().address)])
    config["spec"]["routes"][0]["filters"] = [
        {"type": "request_header_modifier", "set": [{"name": name, "value": "x"}]}
    ]
    with pytest.raises(RuntimeError, match="managed by the gateway"):
        start_gateway(config)


SEE_IDENTITY = """return { before_upstream = function(ctx, config)
  local seen = {}
  for name, _ in pairs(ctx.headers) do
    if string.find(string.lower(name):gsub('_', '-'), '^x%-zaaf%-auth') and name ~= 'x-zaaf-authx' then seen[#seen + 1] = name end
  end
  return { request_header_mutations = {
    { op = 'set', name = 'x-plugin-saw', values = { #seen == 0 and 'none' or table.concat(seen, ',') } },
  } } end }"""


def test_a_lua_plugin_never_sees_a_client_identity_header(start_gateway, echo, port, tmp_path):
    from test_lua import with_plugin, write_bundle

    write_bundle(tmp_path / "bundles", "see", SEE_IDENTITY)
    config = with_plugin(make_config(port, [backend("echo", echo().address)]), "bundles", "see")
    gw = start_gateway(config)
    status, payload = raw_get(port, "/api/x", spoof())
    assert status == 200
    seen = dict(payload["headers"])
    assert seen["x-plugin-saw"] == "none"
    assert not [n for n in upstream_names(payload) if reserved(n)]
    assert gw.url


def credential_config(port: int, upstream: str, jwt_url: str, forward_credential: bool | None, http2: bool = False) -> dict:
    overrides = {} if forward_credential is None else {"forward_credential": forward_credential}
    config = policy_config(port, upstream, [jwt_policy(jwt_url, **overrides)], ["jwt"])
    config["spec"]["listeners"][0]["http2"] = http2
    return config


@pytest.mark.parametrize("setting, reaches", [(None, True), (True, True), (False, False)])
def test_forward_credential_decides_whether_the_token_reaches_the_upstream(  # noqa: F811
    start_gateway, echo, port, jwks, trust, signing_key, setting, reaches,
):
    start_gateway(credential_config(port, echo().address, jwks.url, setting), env=trust)
    token = signing_key.token("alice")
    wait_for(lambda: raw_get(port, "/api/x", [("authorization", f"Bearer {token}")])[0] == 200)
    # The default and `true` are today's behaviour: the header is forwarded. `false` removes it, whatever the
    # case of the name, and touches no other header.
    for name in ("authorization", "Authorization", "AUTHORIZATION"):
        status, payload = raw_get(port, "/api/x", [(name, f"Bearer {token}"), ("cookie", "a=b"), ("x-other", "1")])
        assert status == 200
        seen = {n.lower(): v for n, v in payload["headers"]}
        assert ("authorization" in seen) is reaches, (name, seen)
        assert seen["cookie"] == "a=b" and seen["x-other"] == "1"
        if reaches:
            assert seen["authorization"] == f"Bearer {token}"
    # The credential is still required: a request without one is refused whatever the setting says.
    assert raw_get(port, "/api/x", [])[0] == 401


@pytest.mark.parametrize("setting, reaches", [(None, True), (True, True), (False, False)])
def test_forward_credential_over_http2(  # noqa: F811
    start_gateway, echo, port, jwks, trust, signing_key, setting, reaches,
):
    start_gateway(credential_config(port, echo().address, jwks.url, setting, http2=True), env=trust)
    token = signing_key.token("alice")
    # HTTP/2 sends the header names in lower case; the removal has to work on that form as well.
    with httpx.Client(http1=False, http2=True, timeout=10) as client:
        def ask(extra):
            headers = {"host": "api.localhost", **extra}
            return client.get(f"http://127.0.0.1:{port}/api/x", headers=headers)
        wait_for(lambda: ask({"authorization": f"Bearer {token}"}).status_code == 200)
        response = ask({"authorization": f"Bearer {token}", "cookie": "a=b", "x-other": "1"})
        assert response.status_code == 200
        assert response.http_version == "HTTP/2"
        seen = {n.lower(): v for n, v in response.json()["headers"]}
        assert ("authorization" in seen) is reaches, seen
        assert seen["cookie"] == "a=b" and seen["x-other"] == "1"
        if reaches:
            assert seen["authorization"] == f"Bearer {token}"
        # The credential is still required over HTTP/2.
        assert ask({}).status_code == 401


SEE_CREDENTIAL = """return { before_upstream = function(ctx, config)
  local saw = 'no'
  for name, _ in pairs(ctx.headers) do
    if string.lower(name) == 'authorization' then saw = 'yes' end
  end
  return { request_header_mutations = {
    { op = 'set', name = 'x-plugin-saw-credential', values = { saw } },
  } } end }"""


@pytest.mark.parametrize("setting, reaches", [(None, True), (False, False)])
def test_a_plugin_never_sees_the_credential_and_the_upstream_follows_the_setting(  # noqa: F811
    start_gateway, echo, port, jwks, trust, signing_key, tmp_path, setting, reaches,
):
    from test_lua import with_plugin, write_bundle

    write_bundle(tmp_path / "bundles", "see-credential", SEE_CREDENTIAL)
    config = with_plugin(credential_config(port, echo().address, jwks.url, setting), "bundles", "see-credential")
    start_gateway(config, env=trust)
    token = signing_key.token("alice")
    wait_for(lambda: raw_get(port, "/api/x", [("authorization", f"Bearer {token}")])[0] == 200)
    status, payload = raw_get(port, "/api/x", [("authorization", f"Bearer {token}")])
    assert status == 200
    seen = {n.lower(): v for n, v in payload["headers"]}
    # Plugin input hides credential headers, with or without the setting.
    assert seen["x-plugin-saw-credential"] == "no"
    assert ("authorization" in seen) is reaches



def python_plugin_config(port: int, upstream: str, socket_path: str, input_headers: list[str]) -> dict:
    from test_python_plugin import python_plugin, with_python

    config = make_config(port, [backend("echo", upstream)])
    return with_python(config, socket_path, [python_plugin("p", input_headers=input_headers)])


def test_a_python_plugin_never_receives_a_client_identity_header(start_gateway, echo, port):
    from plugin_servers import FakePlugin

    # A binding may name any header it wants to read. Naming one of the reserved family must not let a client
    # value through: the plugin sees only what is left after the gateway removed the family from the request.
    plugin = FakePlugin()
    try:
        names = [name.lower() for name in SPELLINGS] + ["x-zaaf-authx", "x-user"]
        start_gateway(python_plugin_config(port, echo().address, plugin.socket, sorted(set(names))))
        status, payload = raw_get(port, "/api/x", spoof([("x-user", "alice")]))
        assert status == 200
        event = plugin.wait_event("execute")
        received = {name.lower() for name in event["headers"]}
        assert not [n for n in received if reserved(n)], received
        assert {"x-zaaf-authx", "x-user"} <= received  # the neighbour and an ordinary header do arrive
        assert not [n for n in upstream_names(payload) if reserved(n)]
    finally:
        plugin.stop()


def test_a_python_plugin_cannot_set_a_reserved_header(start_gateway, echo, port):
    from plugin_servers import FakePlugin

    # The mutation is refused, so a plugin cannot put the family on the upstream request either.
    plugin = FakePlugin()
    try:
        config = python_plugin_config(port, echo().address, plugin.socket, ["x-user"])
        gw = start_gateway(config)
        plugin.command('mutate [{"op": "set", "name": "x-zaaf-auth-consumer", "values": ["jwt:root"]}]')
        status, payload = raw_get(port, "/api/x", [("x-user", "alice")])
        assert status == 500, payload
        assert "x-zaaf-auth-consumer" not in json.dumps(payload)
        assert gw.url
    finally:
        plugin.stop()
