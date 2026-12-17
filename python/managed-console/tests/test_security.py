from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from security_support import CSRF, HOST, ORIGIN, Raw, hdrs, make_app, make_settings, run_asgi

from zaaf_console_managed.logs import FIELDS
from zaaf_console_managed.security import (
    CSP,
    CSRF_HEADER,
    MAX_BODY_BYTES,
    NO_STORE_PREFIXES,
    ConsoleSecurity,
    is_unprotected_host,
)

# Spec §17.2, copied here on purpose: the test must not import the value it checks.
SPEC_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
MIB = 1024 * 1024


@pytest.fixture
def app(static_dir: Path) -> FastAPI:
    return make_app(static_dir)


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app, base_url=ORIGIN)


def calls(app: Any) -> list[str]:
    return list(app.state.calls)


def problem_code(response: Any) -> str:
    assert response.headers["content-type"].startswith("application/problem+json")
    return str(response.json()["code"])


def assert_refused(app: Any, response: Any, status: int, code: str) -> None:
    """A refusal is the exact problem, carries the request id, and never reached a handler."""
    assert response.status_code == status, response.text
    assert problem_code(response) == code
    body = response.json()
    assert body["status"] == status and body["request_id"] == response.headers["x-console-request-id"]
    assert calls(app) == []


def raw_refused(app: Any, raw: Raw, status: int, code: str) -> None:
    assert raw.status == status, raw.body
    assert raw.one("content-type").startswith("application/problem+json")
    assert raw.json()["code"] == code
    assert calls(app) == []


def stderr_records(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]


# ---------------------------------------------------------------------------------------- headers


def test_the_csp_is_the_spec_string_byte_for_byte() -> None:
    assert CSP == SPEC_CSP
    assert CSRF_HEADER == "x-zaaf-console" and MAX_BODY_BYTES == 4 * MIB
    assert NO_STORE_PREFIXES == ("/api/", "/auth/", "/health/")


def expect_headers(raw_or_response: Any, *, hsts: bool = True) -> None:
    headers = raw_or_response.headers
    get = headers.get if hasattr(headers, "get") else dict(headers).get
    assert get("x-content-type-options") == "nosniff"
    assert get("x-frame-options") == "DENY"
    assert get("referrer-policy") == "no-referrer"
    assert get("content-security-policy") == SPEC_CSP
    assert get("strict-transport-security") == ("max-age=31536000" if hsts else None)
    assert UUID.match(get("x-console-request-id") or "")


def test_every_response_class_carries_the_headers(client: TestClient, static_dir: Path) -> None:
    quiet = TestClient(client.app, base_url=ORIGIN, raise_server_exceptions=False)
    cases: list[tuple[str, Any, int]] = [
        ("200 api", client.get("/api/ping"), 200),
        ("200 shell", client.get("/"), 200),
        ("200 spa route", client.get("/sets/prod/"), 200),
        ("200 asset", client.get("/assets/app.js"), 200),
        ("200 health", client.get("/health/live"), 200),
        ("302 redirect", client.get("/auth/go", follow_redirects=False), 302),
        ("206 range", client.get("/assets/app.js", headers={"Range": "bytes=0-3"}), 206),
        ("416 range", client.get("/assets/app.js", headers={"Range": "bytes=999-"}), 416),
        ("404 api", client.get("/api/missing"), 404),
        ("404 auth", client.get("/auth/missing"), 404),
        ("404 missing asset", client.get("/assets/missing.js"), 404),
        ("405 method", client.post("/api/ping", headers=CSRF), 405),
        ("405 options", client.options("/api/ping"), 405),
        ("409 problem", client.get("/api/problem"), 409),
        ("403 host", TestClient(client.app, base_url="https://evil.example.com").get("/api/ping"), 403),
        ("403 origin", client.get("/api/ping", headers={"Origin": "https://evil.example.com"}), 403),
        ("403 csrf", client.post("/api/echo", content=b"x", headers={"Origin": ORIGIN}), 403),
        ("413 body", client.post("/api/echo", content=b"x" * (MAX_BODY_BYTES + 1), headers=CSRF), 413),
        ("500 unhandled", quiet.get("/api/boom"), 500),
    ]
    for label, response, status in cases:
        assert response.status_code == status, label
        expect_headers(response)
    assert len({r.headers["x-console-request-id"] for _, r, _ in cases}) == len(cases)
    assert calls(client.app).count("ping") == 1  # only the one real 200 reached the handler


def test_headers_on_the_asgi_level_responses_too(app: FastAPI) -> None:
    for raw in (
        run_asgi(app, "GET", "/api/ping"),
        run_asgi(app, "GET", "/api/ping", headers=hdrs(host="evil.example.com")),
        run_asgi(app, "GET", "http://console.example.com/api/ping"),
        run_asgi(app, "GET", "/api/stream"),
        run_asgi(app, "GET", "/api/late-boom"),
    ):
        expect_headers(raw)
        assert len(raw.values("content-security-policy")) == 1


def test_a_handler_cannot_weaken_or_duplicate_the_headers(app: FastAPI) -> None:
    raw = run_asgi(app, "GET", "/api/forge")
    assert raw.status == 200
    expect_headers(raw)
    for name in ("content-security-policy", "x-frame-options", "x-content-type-options", "referrer-policy",
                 "strict-transport-security", "x-console-request-id", "cache-control"):
        assert len(raw.values(name)) == 1, name
    assert raw.one("cache-control") == "no-store"
    assert raw.one("x-console-request-id") != "forged-by-the-app"


def test_hsts_only_when_the_public_origin_is_https(static_dir: Path) -> None:
    for origin, host in (("http://127.0.0.1:8480", "127.0.0.1:8480"), ("http://[::1]:8480", "[::1]:8480")):
        app = make_app(static_dir, make_settings(origin))
        raw = run_asgi(app, "GET", "/api/ping", headers=hdrs(host=host))
        assert raw.status == 200 and raw.values("strict-transport-security") == []
        expect_headers(raw, hsts=False)
    # The listener's scheme and X-Forwarded-Proto do not matter: only public_origin does.
    app = make_app(static_dir)
    spoofed = run_asgi(app, "GET", "/api/ping", headers=hdrs(("x-forwarded-proto", "http")))
    assert spoofed.one("strict-transport-security") == "max-age=31536000"


def test_cache_headers(client: TestClient) -> None:
    for path in ("/api/ping", "/health/live", "/api/problem", "/api/missing", "/auth/missing", "/api", "/auth", "/health"):
        assert client.get(path).headers["cache-control"] == "no-store", path
    assert client.get("/auth/go", follow_redirects=False).headers["cache-control"] == "no-store"
    for path in ("/", "/index.html", "/sets/prod/configuration", "/signin", "/assets"):
        assert client.get(path).headers["cache-control"] == "no-store", path
    assert client.get("/assets/app.js").headers["cache-control"] == "public, max-age=31536000, immutable"
    # A refusal on a path that is otherwise cacheable is not cached either.
    evil = TestClient(client.app, base_url="https://evil.example.com")
    assert evil.get("/").headers["cache-control"] == "no-store"
    assert client.get("/assets/missing.js").headers["cache-control"] == "no-store"


def test_a_range_request_keeps_the_cache_rules(client: TestClient) -> None:
    partial = client.get("/assets/app.js", headers={"Range": "bytes=0-6"})
    assert partial.status_code == 206 and partial.text == "console" and "immutable" in partial.headers["cache-control"]
    shell = client.get("/", headers={"Range": "bytes=0-3"})
    assert shell.headers["cache-control"] == "no-store"


def test_a_streamed_response_stays_streamed(app: FastAPI) -> None:
    raw = run_asgi(app, "GET", "/api/stream")
    assert raw.status == 200
    pieces = [m["body"] for m in raw.messages if m["type"] == "http.response.body" and m.get("body")]
    assert pieces == [b"one", b"two"]


# ----------------------------------------------------------------------------------- request id


def test_the_request_id_is_the_problem_request_id(client: TestClient) -> None:
    response = client.get("/api/problem")
    assert response.status_code == 409
    assert UUID.match(response.headers["x-console-request-id"])
    assert response.json() == {"type": "about:blank", "title": "A demo.", "status": 409, "code": "demo",
                               "request_id": response.headers["x-console-request-id"]}
    ping = client.get("/api/ping")
    assert ping.json()["request_id"] == ping.headers["x-console-request-id"] != response.headers["x-console-request-id"]


@pytest.mark.parametrize("inbound", [
    b"11111111-2222-4333-8444-555555555555",
    b"short",
    b"x" * 5000,
    b"evil\r\nSet-Cookie: session=stolen",
    b"evil\nX-Injected: 1",
    b"\x00\x01",
])
def test_an_inbound_request_id_is_never_used(app: FastAPI, inbound: bytes) -> None:
    headers = hdrs() + [(b"x-console-request-id", inbound), (b"x-request-id", inbound)]
    raw = run_asgi(app, "GET", "/api/ping", headers=headers)
    assert raw.status == 200
    sent = raw.one("x-console-request-id")
    assert UUID.match(sent) and sent.encode() != inbound and raw.json()["request_id"] == sent
    assert raw.values("set-cookie") == [] and raw.values("x-injected") == []
    refused = run_asgi(app, "GET", "/api/ping", headers=hdrs(host="evil.example.com") + [(b"x-console-request-id", inbound)])
    assert UUID.match(refused.one("x-console-request-id")) and refused.json()["request_id"] == refused.one("x-console-request-id")


# ---------------------------------------------------------------------------------------- Host


@pytest.mark.parametrize("host", ["console.example.com", "Console.Example.COM", "CONSOLE.EXAMPLE.COM"])
def test_the_public_host_is_accepted_in_any_letter_case(app: FastAPI, host: str) -> None:
    for path in ("/api/ping", "/", "/sets/x"):
        assert run_asgi(app, "GET", path, headers=hdrs(host=host)).status == 200


@pytest.mark.parametrize("host", ["console.example.com:443", "Console.Example.Com:443"])
def test_the_default_port_may_be_spelled_in_the_host_header(app: FastAPI, host: str) -> None:
    assert run_asgi(app, "GET", "/api/ping", headers=hdrs(host=host)).status == 200


def test_the_configured_origin_may_carry_the_default_port_and_a_port_is_matched_exactly(static_dir: Path) -> None:
    spelled = make_app(static_dir, make_settings("https://console.example.com:443"))
    for host in ("console.example.com", "console.example.com:443"):
        assert run_asgi(spelled, "GET", "/api/ping", headers=hdrs(("origin", ORIGIN), host=host)).status == 200
    posted = run_asgi(spelled, "POST", "/api/echo", headers=hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1")), body=[b"x"])
    assert posted.status == 200
    spelled.state.calls.clear()
    raw_refused(spelled, run_asgi(spelled, "GET", "/api/ping", headers=hdrs(("origin", ORIGIN + ":443"))), 403, "forbidden_origin")
    custom = make_app(static_dir, make_settings("https://console.example.com:8443"))
    ok = run_asgi(custom, "GET", "/api/ping", headers=hdrs(("origin", ORIGIN + ":8443"), host="console.example.com:8443"))
    assert ok.status == 200
    custom.state.calls.clear()
    for host in ("console.example.com", "console.example.com:443", "console.example.com:8444"):
        raw_refused(custom, run_asgi(custom, "GET", "/api/ping", headers=hdrs(host=host)), 403, "forbidden_host")
    raw_refused(custom, run_asgi(custom, "GET", "/api/ping", headers=hdrs(("origin", ORIGIN), host="console.example.com:8443")), 403, "forbidden_origin")
    http = make_app(static_dir, make_settings("http://127.0.0.1:80"))
    assert run_asgi(http, "GET", "/api/ping", headers=hdrs(host="127.0.0.1")).status == 200
    assert run_asgi(http, "GET", "/api/ping", headers=hdrs(host="127.0.0.1:80")).status == 200
    http.state.calls.clear()
    raw_refused(http, run_asgi(http, "GET", "/api/ping", headers=hdrs(host="127.0.0.1:443")), 403, "forbidden_host")


def test_a_trailing_dot_in_the_public_origin_is_its_own_name(static_dir: Path) -> None:
    dotted = make_app(static_dir, make_settings("https://console.example.com."))
    assert run_asgi(dotted, "GET", "/api/ping", headers=hdrs(host="console.example.com.")).status == 200
    dotted.state.calls.clear()
    raw_refused(dotted, run_asgi(dotted, "GET", "/api/ping", headers=hdrs(host="console.example.com")), 403, "forbidden_host")


@pytest.mark.parametrize("host", [
    "evil.example.com",
    "console.example.com.",
    "console.example.com:8443",
    "console.example.com:80",
    "console.example.com:",
    "console.example.com:0443",
    "console.example.com.evil.com",
    "evil.com, console.example.com",
    "console.example.com, evil.com",
    "xconsole.example.com",
    "console.example.com\t",
    "127.0.0.1",
    "",
])
def test_any_other_host_is_refused(app: FastAPI, host: str) -> None:
    for path in ("/api/ping", "/", "/sets/x", "/assets/app.js", "/auth/login", "/health", "/healthz"):
        raw_refused(app, run_asgi(app, "GET", path, headers=hdrs(host=host)), 403, "forbidden_host")


def test_a_missing_or_repeated_host_header_is_refused(app: FastAPI) -> None:
    raw_refused(app, run_asgi(app, headers=hdrs(host=None)), 403, "forbidden_host")
    both = hdrs(host=None) + [(b"host", HOST.encode()), (b"host", HOST.encode())]
    raw_refused(app, run_asgi(app, headers=both), 403, "forbidden_host")
    for pair in ((HOST, "evil.example.com"), ("evil.example.com", HOST)):
        headers = hdrs(host=None) + [(b"host", pair[0].encode()), (b"host", pair[1].encode())]
        raw_refused(app, run_asgi(app, headers=headers), 403, "forbidden_host")


def test_forwarded_host_headers_are_ignored(app: FastAPI) -> None:
    spoof = (("x-forwarded-host", HOST), ("forwarded", f"host={HOST}"), ("x-original-host", HOST), ("x-host", HOST))
    raw_refused(app, run_asgi(app, headers=hdrs(*spoof, host="evil.example.com")), 403, "forbidden_host")
    harmless = (("x-forwarded-host", "evil.example.com"), ("forwarded", "host=evil.example.com"))
    assert run_asgi(app, headers=hdrs(*harmless)).status == 200


def test_an_absolute_form_target_is_refused(app: FastAPI) -> None:
    for target in ("http://console.example.com/api/ping", "https://evil.example.com/api/ping", "*", "api/ping"):
        raw = run_asgi(app, "GET", target, headers=hdrs())
        raw_refused(app, raw, 400, "request_invalid")
    # Even when the path part looks fine, a raw target that is not origin-form is refused.
    raw = run_asgi(app, "GET", "/api/ping", raw_path=b"http://evil.example.com/api/ping")
    raw_refused(app, raw, 400, "request_invalid")
    # And the health exemption does not apply to a target that is not a path.
    raw = run_asgi(app, "GET", "http://x/health/live", headers=hdrs(host="evil.example.com"))
    raw_refused(app, raw, 400, "request_invalid")


def test_the_host_check_is_exempt_only_under_health(app: FastAPI) -> None:
    for host in ("10.1.2.3:8480", "evil.example.com", ""):
        probe = run_asgi(app, "GET", "/health/live", headers=hdrs(host=host))
        assert probe.status == 200 and probe.json() == {"status": "live"}
        expect_headers(probe)
    assert run_asgi(app, "GET", "/health/live", headers=hdrs(host=None)).status == 200
    for path in ("/health", "/healthz", "/api/health/live", "/Health/live", "/api/ping", "/"):
        raw_refused(app, run_asgi(app, "GET", path, headers=hdrs(host="10.1.2.3:8480")), 403, "forbidden_host")
    assert [is_unprotected_host(p) for p in ("/health/live", "/health/", "/health", "/healthz", "/api/health/live")] == [
        True, True, False, False, False,
    ]


def test_a_path_under_health_does_not_reach_anything_else(app: FastAPI) -> None:
    # "/health/../api/ping" skips the Host check by its prefix, but nothing resolves dot segments: the
    # router sees a path that is not /api/ping, and the static layer answers 404 for the health prefix.
    raw = run_asgi(app, "GET", "/health/../api/ping", headers=hdrs(host="evil.example.com"))
    assert raw.status == 404 and raw.json()["code"] == "not_found" and calls(app) == []


# --------------------------------------------------------------------------------------- Origin


GOOD_ORIGIN = ("origin", ORIGIN)
BAD_ORIGINS = [
    "https://evil.example.com",
    "null",
    "http://console.example.com",
    "https://console.example.com:443",
    "https://console.example.com:8443",
    ORIGIN + "/",
    ORIGIN + "/path",
    "https://user@console.example.com",
    "https://user:pass@console.example.com",
    "HTTPS://CONSOLE.EXAMPLE.COM",
    "https://console.example.com.evil.com",
    "https://evil.com#" + ORIGIN,
    ORIGIN + " ",
    "",
]


@pytest.mark.parametrize("origin", BAD_ORIGINS)
def test_a_wrong_origin_is_refused_on_reads_and_changes(app: FastAPI, origin: str) -> None:
    raw_refused(app, run_asgi(app, "GET", "/api/ping", headers=hdrs(("origin", origin))), 403, "forbidden_origin")
    raw_refused(app, run_asgi(app, "GET", "/", headers=hdrs(("origin", origin))), 403, "forbidden_origin")
    change = hdrs(("origin", origin), ("x-zaaf-console", "1"))
    raw_refused(app, run_asgi(app, "POST", "/api/echo", headers=change, body=[b"x"]), 403, "forbidden_origin")


def test_the_exact_origin_is_accepted_and_none_is_fine_on_reads(app: FastAPI) -> None:
    assert run_asgi(app, "GET", "/api/ping", headers=hdrs(GOOD_ORIGIN)).status == 200
    assert run_asgi(app, "GET", "/api/ping").status == 200
    post = run_asgi(app, "POST", "/api/echo", headers=hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1")), body=[b"abc"])
    assert post.status == 200 and post.json() == {"length": 3}


def test_several_origin_headers_are_refused_even_when_one_is_right(app: FastAPI) -> None:
    for pair in ((ORIGIN, ORIGIN), (ORIGIN, "https://evil.example.com"), ("https://evil.example.com", ORIGIN)):
        headers = hdrs(*[("origin", value) for value in pair], ("x-zaaf-console", "1"))
        raw_refused(app, run_asgi(app, "GET", "/api/ping", headers=headers), 403, "forbidden_origin")
        raw_refused(app, run_asgi(app, "POST", "/api/echo", headers=headers, body=[b"x"]), 403, "forbidden_origin")


def test_a_change_without_an_origin_is_refused(client: TestClient) -> None:
    refused = client.post("/api/echo", content=b"abc", headers={"X-ZAAF-Console": "1"})
    assert_refused(client.app, refused, 403, "forbidden_origin")


# ---------------------------------------------------------------------------------------- CSRF


def test_a_change_with_the_header_the_origin_and_no_cross_site_fetch_passes(client: TestClient) -> None:
    assert client.post("/api/echo", content=b"abc", headers=CSRF).json() == {"length": 3}
    assert calls(client.app) == ["echo"]
    lower = {"x-zaaf-console": "1", "origin": ORIGIN}  # header names are case-insensitive
    assert client.post("/api/echo", content=b"abc", headers=lower).status_code == 200


def test_a_missing_csrf_header_is_csrf_invalid(client: TestClient) -> None:
    assert_refused(client.app, client.post("/api/echo", content=b"abc", headers={"Origin": ORIGIN}), 403, "csrf_invalid")


@pytest.mark.parametrize("value", ["true", "0", "", "01", "1 1", "1,1", "1, 1", "yes", "2", "１", "1\t1", "+1", "1;"])
def test_a_csrf_header_with_any_other_value_is_csrf_invalid(app: FastAPI, value: str) -> None:
    headers = hdrs(GOOD_ORIGIN) + [(b"x-zaaf-console", value.encode("utf-8"))]
    raw_refused(app, run_asgi(app, "POST", "/api/echo", headers=headers, body=[b"x"]), 403, "csrf_invalid")


def test_a_repeated_csrf_header_is_csrf_invalid(app: FastAPI) -> None:
    for values in (("1", "1"), ("1", "0"), ("0", "1")):
        headers = hdrs(GOOD_ORIGIN, *[("x-zaaf-console", v) for v in values])
        raw_refused(app, run_asgi(app, "POST", "/api/echo", headers=headers, body=[b"x"]), 403, "csrf_invalid")


@pytest.mark.parametrize("site", ["cross-site", "Cross-Site", "CROSS-SITE", " cross-site ", "same-origin, cross-site", "cross-site, same-origin"])
def test_a_cross_site_fetch_is_refused_on_a_change(app: FastAPI, site: str) -> None:
    headers = hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1"), ("sec-fetch-site", site))
    raw_refused(app, run_asgi(app, "POST", "/api/echo", headers=headers, body=[b"x"]), 403, "forbidden_origin")


def test_repeated_sec_fetch_site_headers_are_refused_on_a_change(app: FastAPI) -> None:
    headers = hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1"), ("sec-fetch-site", "same-origin"), ("sec-fetch-site", "same-origin"))
    raw_refused(app, run_asgi(app, "POST", "/api/echo", headers=headers, body=[b"x"]), 403, "forbidden_origin")


@pytest.mark.parametrize("site", ["same-origin", "same-site", "none"])
def test_the_other_fetch_sites_pass_a_change(app: FastAPI, site: str) -> None:
    # Spec D4 refuses only "cross-site"; same-site and none cannot carry the console's own Origin
    # without being the console, and the Origin and header checks are what they are held to.
    headers = hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1"), ("sec-fetch-site", site))
    assert run_asgi(app, "POST", "/api/echo", headers=headers, body=[b"x"]).status == 200


def test_a_cross_site_navigation_by_get_is_not_blocked(app: FastAPI) -> None:
    # The IdP redirects the browser to /auth/callback as a cross-site top-level GET.
    assert run_asgi(app, "GET", "/api/ping", headers=hdrs(("sec-fetch-site", "cross-site"))).status == 200


def test_the_check_order_is_host_then_origin_then_fetch_site_then_header(app: FastAPI) -> None:
    base = [("origin", ORIGIN), ("x-zaaf-console", "1")]
    both_bad = hdrs(("origin", "null"), ("sec-fetch-site", "cross-site"), host="evil.example.com")
    raw_refused(app, run_asgi(app, "POST", "/api/echo", headers=both_bad), 403, "forbidden_host")
    bad_origin_and_header = hdrs(("origin", "null"))
    raw_refused(app, run_asgi(app, "POST", "/api/echo", headers=bad_origin_and_header), 403, "forbidden_origin")
    cross_and_no_header = hdrs(("origin", ORIGIN), ("sec-fetch-site", "cross-site"))
    raw_refused(app, run_asgi(app, "POST", "/api/echo", headers=cross_and_no_header), 403, "forbidden_origin")
    assert run_asgi(app, "POST", "/api/echo", headers=hdrs(*base), body=[b"x"]).status == 200


# ---------------------------------------------------------------------------------------- methods


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "TRACE", "CONNECT", "PROPFIND", "FOO", "get", "Head", "HEAD"])
def test_every_method_but_get_and_head_needs_the_csrf_rules(app: FastAPI, method: str) -> None:
    for path in ("/api/ping", "/api/echo", "/", "/auth/go", "/health/live"):
        no_origin = run_asgi(app, method, path, headers=hdrs(("x-zaaf-console", "1")))
        raw_refused(app, no_origin, 403, "forbidden_origin")
        no_header = run_asgi(app, method, path, headers=hdrs(("origin", ORIGIN)))
        raw_refused(app, no_header, 403, "csrf_invalid")


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "TRACE", "FOO"])
def test_with_the_csrf_rules_met_the_app_still_decides_the_method(app: FastAPI, method: str) -> None:
    for path in ("/api/ping", "/api/echo", "/"):
        raw = run_asgi(app, method, path, headers=hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1")))
        assert raw.status == 405 and raw.json()["code"] == "method_not_allowed"
        expect_headers(raw)
    assert calls(app) == []


def test_head_is_not_a_safe_method(app: FastAPI) -> None:
    # Spec D4: every non-GET request is a mutation for the guards, so HEAD gets no exemption.
    raw_refused(app, run_asgi(app, "HEAD", "/api/ping"), 403, "forbidden_origin")
    raw_refused(app, run_asgi(app, "HEAD", "/api/ping", headers=hdrs(GOOD_ORIGIN)), 403, "csrf_invalid")
    raw_refused(app, run_asgi(app, "HEAD", "/", headers=hdrs(("x-zaaf-console", "1"))), 403, "forbidden_origin")
    allowed = run_asgi(app, "HEAD", "/api/ping", headers=hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1")))
    assert allowed.status == 405 and allowed.json()["code"] == "method_not_allowed"  # then the app decides: GET only
    expect_headers(allowed)


def test_options_is_refused_and_cors_is_never_enabled(client: TestClient) -> None:
    for path in ("/api/ping", "/", "/auth/go", "/assets/app.js", "/api/missing"):
        for headers in (
            {"Origin": ORIGIN, "Access-Control-Request-Method": "GET"},
            {"Origin": "https://evil.example.com", "Access-Control-Request-Method": "POST",
             "Access-Control-Request-Headers": "x-zaaf-console"},
            {},
        ):
            response = client.options(path, headers=headers)
            assert_refused(client.app, response, 405, "method_not_allowed")
            assert not [h for h in response.headers if h.lower().startswith("access-control-")]
    for path in ("/api/ping", "/api/missing", "/", "/assets/app.js"):
        for origin in ({"Origin": ORIGIN}, {}):
            assert not [h for h in client.get(path, headers=origin).headers if h.lower().startswith("access-control-")]
    assert not [h for h in client.get("/api/ping", headers={"Origin": "https://evil.example.com"}).headers
                if h.lower().startswith("access-control-")]


def test_a_websocket_is_closed_and_never_reaches_the_app() -> None:
    seen: list[dict[str, Any]] = []
    reached: list[str] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        reached.append(scope["type"])

    async def send(message: dict[str, Any]) -> None:
        seen.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    asyncio.run(ConsoleSecurity(inner, make_settings())({"type": "websocket", "path": "/api/ping", "headers": []}, receive, send))
    assert seen == [{"type": "websocket.close", "code": 1008}] and reached == []
    asyncio.run(ConsoleSecurity(inner, make_settings())({"type": "lifespan"}, receive, send))
    assert reached == ["lifespan"]


# ------------------------------------------------------------------------------------ body size


def test_a_declared_oversize_body_is_refused_before_the_handler_runs(client: TestClient) -> None:
    response = client.post("/api/echo", content=b"x" * (MAX_BODY_BYTES + 1), headers=CSRF)
    assert_refused(client.app, response, 413, "request_invalid")
    assert response.json()["title"] == "The request body is larger than 4 MiB."
    expect_headers(response)


@pytest.mark.parametrize("declared", ["abc", "-1", "+5", "1 2", "", "1.5", "0x10", "５", "1,2", "9" * 5000, "9" * 400_000 + "x"])
def test_a_malformed_content_length_is_a_400_not_a_500(app: FastAPI, declared: str) -> None:
    headers = hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1")) + [(b"content-length", declared.encode("utf-8"))]
    raw = run_asgi(app, "POST", "/api/echo", headers=headers, body=[b"x"])
    if declared.isascii() and declared.isdigit():  # numeric, however long: over the cap
        raw_refused(app, raw, 413, "request_invalid")
    else:
        raw_refused(app, raw, 400, "request_invalid")
    expect_headers(raw)
    assert raw.one("cache-control") == "no-store"


def test_a_repeated_content_length_is_a_400(app: FastAPI) -> None:
    headers = hdrs(("content-length", "1"), ("content-length", "1"))
    raw_refused(app, run_asgi(app, "GET", "/api/ping", headers=headers), 400, "request_invalid")


def test_content_length_with_leading_zeros_is_read_as_a_number(app: FastAPI) -> None:
    headers = hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1"), ("content-length", "0" * 6000 + "3"))
    assert run_asgi(app, "POST", "/api/echo", headers=headers, body=[b"abc"]).json() == {"length": 3}


def test_the_body_cap_boundary(app: FastAPI) -> None:
    exact = run_asgi(app, "POST", "/api/echo", headers=hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1"),
                                                           ("content-length", str(MAX_BODY_BYTES))), body=[b"x" * MAX_BODY_BYTES])
    assert exact.status == 200 and exact.json() == {"length": MAX_BODY_BYTES}
    over = run_asgi(app, "POST", "/api/echo", headers=hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1"),
                                                          ("content-length", str(MAX_BODY_BYTES + 1))), body=[b"x" * (MAX_BODY_BYTES + 1)])
    assert over.status == 413 and over.json()["code"] == "request_invalid"
    assert calls(app) == ["echo"]


def test_a_declared_length_is_enough_to_refuse_a_get_too(app: FastAPI) -> None:
    headers = hdrs(("content-length", str(MAX_BODY_BYTES + 1)))
    raw_refused(app, run_asgi(app, "GET", "/api/ping", headers=headers), 413, "request_invalid")


def test_a_chunked_body_over_the_cap_is_refused_without_a_content_length(app: FastAPI) -> None:
    headers = hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1"), ("transfer-encoding", "chunked"))
    chunks = [b"x" * MIB] * 4 + [b"x"]
    raw = run_asgi(app, "POST", "/api/echo", headers=headers, body=chunks)
    assert raw.status == 413 and raw.json()["code"] == "request_invalid" and len(raw.starts) == 1
    expect_headers(raw)
    assert calls(app) == []  # the handler never finished reading, so it never ran to the end


def test_what_the_app_sends_after_the_refusal_is_dropped(app: FastAPI) -> None:
    headers = hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1"), ("transfer-encoding", "chunked"))
    raw = run_asgi(app, "POST", "/api/stubborn", headers=headers, body=[b"x" * MIB] * 5)
    assert calls(app) == ["stubborn"]  # the handler did run on to its own 200 ...
    assert raw.status == 413 and raw.json()["code"] == "request_invalid"  # ... and the client never saw it
    assert len([m for m in raw.messages if m["type"] == "http.response.body"]) == 1


def test_many_small_chunks_add_up(app: FastAPI) -> None:
    headers = hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1"), ("transfer-encoding", "chunked"))
    raw = run_asgi(app, "POST", "/api/echo", headers=headers, body=[b"y" * 1024] * (4 * 1024 + 1))
    assert raw.status == 413 and calls(app) == []
    fits = run_asgi(app, "POST", "/api/echo", headers=headers, body=[b"y" * 1024] * (4 * 1024))
    assert fits.status == 200 and fits.json() == {"length": MAX_BODY_BYTES}


def test_a_chunked_oversize_body_through_a_real_client(client: TestClient) -> None:
    def pieces() -> Any:
        for _ in range(5):
            yield b"z" * MIB

    response = client.post("/api/echo", content=pieces(), headers=CSRF)
    assert_refused(client.app, response, 413, "request_invalid")


def test_an_oversize_body_does_not_log_as_an_unhandled_exception(app: FastAPI, capsys: pytest.CaptureFixture[str]) -> None:
    headers = hdrs(GOOD_ORIGIN, ("x-zaaf-console", "1"))
    run_asgi(app, "POST", "/api/echo", headers=headers, body=[b"x" * MIB] * 5)
    records = stderr_records(capsys)
    assert [r["event"] for r in records] == ["request"] and records[0]["status"] == 413 and records[0]["code"] == "request_invalid"


# --------------------------------------------------------------------------------- exceptions


def test_an_unhandled_error_is_a_generic_500_with_the_headers(client: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    response = client.get("/api/boom")  # the default client re-raises server errors: there is none to see
    assert response.status_code == 500 and problem_code(response) == "internal"
    assert response.json()["title"] == "Internal server error."
    assert "internal detail" not in response.text and "RuntimeError" not in response.text
    expect_headers(response)
    assert response.headers["cache-control"] == "no-store"
    records = stderr_records(capsys)
    assert [r["event"] for r in records] == ["unhandled_exception", "request"]
    assert records[0]["reason"] == "RuntimeError" and records[1]["status"] == 500
    assert "internal detail" not in json.dumps(records)


def test_an_exception_message_never_reaches_the_log(app: FastAPI, capsys: pytest.CaptureFixture[str]) -> None:
    raw = run_asgi(app, "GET", "/api/secret-boom")
    assert raw.status == 500 and b"TOKEN-IN-AN-EXCEPTION" not in raw.body
    assert "TOKEN-IN-AN-EXCEPTION" not in capsys.readouterr().err


def test_an_exception_after_the_response_started_does_not_start_a_second_response(
    app: FastAPI, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = run_asgi(app, "GET", "/api/late-boom")
    assert raw.status == 200 and len(raw.starts) == 1
    expect_headers(raw)
    assert b"partial" in raw.body and b"internal" not in raw.body
    records = stderr_records(capsys)
    assert [r["event"] for r in records] == ["unhandled_exception", "request"]
    assert records[1]["status"] == 200


def test_a_problem_that_no_handler_caught_is_still_rendered(static_dir: Path) -> None:
    bare = make_app(static_dir, handlers=False)
    raw = run_asgi(bare, "GET", "/api/problem")
    assert raw.status == 409 and raw.json()["code"] == "demo"
    expect_headers(raw)


# ------------------------------------------------------------------------------------------ log


def test_the_request_log_has_only_the_allowed_fields(client: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    secrets = ("SECRETVALUE", "TOKENVALUE", "AUTHCODE", "STATEVALUE", "BODYSECRET", "PATHSECRET")
    client.get("/api/ping", headers={"Cookie": "__Host-zaaf_session=SECRETVALUE", "Authorization": "Bearer TOKENVALUE"})
    client.get("/sets/PATHSECRET?code=AUTHCODE&state=STATEVALUE")
    client.post("/api/echo", content=b"BODYSECRET", headers={**CSRF, "Cookie": "__Host-zaaf_session=SECRETVALUE"})
    records = stderr_records(capsys)
    assert [r["event"] for r in records] == ["request"] * 3
    ping, spa, echo = records
    assert ping["route"] == "/api/ping" and ping["status"] == 200 and ping["method"] == "GET"
    assert spa["route"] == "/{path:path}" and spa["status"] == 200
    assert echo["route"] == "/api/echo" and echo["method"] == "POST"
    allowed = {"ts", "level", "event", *FIELDS}
    for record in records:
        assert set(record) <= allowed and UUID.match(record["request_id"]) and record["duration_ms"] >= 0
        for secret in secrets:
            assert secret not in json.dumps(record)


def test_one_request_line_per_request_including_refusals(app: FastAPI, capsys: pytest.CaptureFixture[str]) -> None:
    run_asgi(app, "GET", "/api/ping", headers=hdrs(("cookie", "s=SECRETVALUE"), host="evil.example.com"))
    run_asgi(app, "POST", "/api/echo", headers=hdrs(GOOD_ORIGIN), body=[b"BODYSECRET"])
    records = stderr_records(capsys)
    assert [(r["event"], r["status"], r["code"]) for r in records] == [
        ("request", 403, "forbidden_host"), ("request", 403, "csrf_invalid"),
    ]
    assert all("route" not in r for r in records)  # no route matched, so no raw path is logged instead
    assert "SECRETVALUE" not in json.dumps(records) and "BODYSECRET" not in json.dumps(records)


# ------------------------------------------------------------------------------------------ static


def test_the_spa_shell_and_assets(client: TestClient, static_dir: Path) -> None:
    shell = (static_dir / "index.html").read_text()
    for path in ("/", "/sets/prod/configuration/rollouts/abc", "/signin", "/index.html", "/assets", "/sets/"):
        response = client.get(path)
        assert response.status_code == 200 and response.text == shell, path
        assert response.headers["content-type"].startswith("text/html")
    asset = client.get("/assets/app.js")
    assert asset.text == "console.log('app')" and "javascript" in asset.headers["content-type"]


@pytest.mark.parametrize("path", [
    "/api/nothing", "/api/", "/api", "/auth/nothing", "/auth", "/health/nothing", "/health",
    "/API/ping", "/Api/ping", "/AUTH/login", "/Health/live", "/api/ping/extra",
])
def test_the_spa_never_answers_api_auth_or_health(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 404 and problem_code(response) == "not_found", path
    assert "<title>" not in response.text


def test_extra_leading_slashes_do_not_get_the_shell_under_the_reserved_names(app: FastAPI) -> None:
    for path in ("//api/ping", "///auth/x", "//health/live", "//API/x"):
        raw = run_asgi(app, "GET", path)
        assert raw.status == 404 and raw.json()["code"] == "not_found", path
        assert raw.one("cache-control") == "no-store"
    assert calls(app) == []


def test_a_missing_asset_is_a_404_not_the_shell(client: TestClient) -> None:
    for path in ("/assets/missing.js", "/assets/", "/assets/nested/missing.css"):
        response = client.get(path)
        assert response.status_code == 404 and problem_code(response) == "not_found", path


@pytest.mark.parametrize(
    "path",
    ["/assets//app.js", "/assets/./app.js", "/assets///app.js", "/assets/app.js/", "/assets/./", "/assets//", "/assets/.hidden.js", "/assets/sub//x.js"],
)
def test_an_asset_has_one_spelling_only_empty_dot_and_dotfile_segments_are_a_404(hostile_tree: Path, path: str) -> None:
    """`/assets//app.js` resolves to the very file `/assets/app.js` on disk: serving it would give a file a second, cacheable URL."""
    app = make_app(hostile_tree)
    raw = run_asgi(app, "GET", path)
    assert raw.status == 404 and b"console.log" not in raw.body and b"TOPSECRET" not in raw.body, path
    assert b"not_found" in raw.body
    expect_headers(raw)
    if "/./" not in path:  # an HTTP client folds `/./` away before it sends the request
        response = TestClient(app, base_url=ORIGIN).get(path)
        assert response.status_code == 404 and "console.log" not in response.text and problem_code(response) == "not_found", path


def test_the_one_spelling_of_an_asset_is_still_served(hostile_tree: Path) -> None:
    raw = run_asgi(make_app(hostile_tree), "GET", "/assets/app.js")
    assert raw.status == 200 and b"console.log" in raw.body


def test_empty_and_dot_segments_outside_assets_are_the_shell_never_a_file(hostile_tree: Path) -> None:
    (hostile_tree / "robots.txt").write_text("User-agent: *")
    app = make_app(hostile_tree)
    shell = (hostile_tree / "index.html").read_text()
    for path in ("//robots.txt", "/./robots.txt", "/sets//x", "/robots.txt/", "/.env/", "/sets/./x"):
        raw = run_asgi(app, "GET", path)
        assert raw.status == 200 and raw.body.decode() == shell and dict(raw.headers)["cache-control"] == "no-store", path


def test_only_get_reaches_the_static_files(client: TestClient) -> None:
    response = client.post("/", headers=CSRF)
    assert response.status_code == 405 and problem_code(response) == "method_not_allowed"
    assert client.delete("/assets/app.js", headers=CSRF).status_code == 405


@pytest.fixture
def hostile_tree(tmp_path: Path, static_dir: Path) -> Path:
    """static_dir plus things that must never be served: a file beside it, dotfiles and symlinks."""
    (tmp_path / "secret.txt").write_text("TOPSECRET-OUTSIDE")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "inner.txt").write_text("TOPSECRET-OUTSIDE-DIR")
    (static_dir / ".env").write_text("TOPSECRET-DOTFILE")
    (static_dir / ".git").mkdir()
    (static_dir / ".git" / "config").write_text("TOPSECRET-DOTDIR")
    (static_dir / "assets" / ".hidden.js").write_text("TOPSECRET-HIDDEN")
    (static_dir / "assets" / "back\\slash.js").write_text("TOPSECRET-BACKSLASH")
    (static_dir / "assets" / "escape.txt").symlink_to(tmp_path / "secret.txt")
    (static_dir / "assets" / "escape-dir").symlink_to(outside, target_is_directory=True)
    (static_dir / "assets" / "to-dotfile.js").symlink_to(static_dir / ".env")
    (static_dir / "assets" / "dangling.js").symlink_to(tmp_path / "does-not-exist")
    (static_dir / "assets" / "alias.js").symlink_to(static_dir / "assets" / "app.js")
    return static_dir


TRAVERSAL = [
    "/../secret.txt",
    "/%2e%2e/secret.txt",
    "/%2E%2E/secret.txt",
    "/%2e%2e%2fsecret.txt",
    "/..%2fsecret.txt",
    "/assets/../../secret.txt",
    "/assets/%2e%2e/%2e%2e/secret.txt",
    "/assets/..%2f..%2fsecret.txt",
    "/..%5csecret.txt",
    "/..\\secret.txt",
    "/assets/..\\..\\secret.txt",
    "/%252e%252e/secret.txt",
    "/assets/app.js%00.txt",
    "/assets/%00",
    "/%00",
    "/assets/./app.js/../../../secret.txt",
    "/.env",
    "/%2eenv",
    "/.git/config",
    "/assets/.hidden.js",
    "/assets/back%5cslash.js",
    "/assets/escape.txt",
    "/assets/escape-dir/inner.txt",
    "/assets/to-dotfile.js",
    "/assets/dangling.js",
]


def hostile_leaks(response: Any) -> bool:
    return "TOPSECRET" in response.text


@pytest.mark.parametrize("path", TRAVERSAL)
def test_nothing_outside_the_built_spa_is_served(hostile_tree: Path, path: str) -> None:
    app = make_app(hostile_tree)
    shell = (hostile_tree / "index.html").read_text()
    client = TestClient(app, base_url=ORIGIN)
    response = client.get(path)
    assert not hostile_leaks(response), path
    assert response.status_code in (200, 404)
    if response.status_code == 200:
        assert response.text == shell  # the SPA answers; it is never a file
    # The same path decoded by hand, as a server hands it to the app.
    raw = run_asgi(app, "GET", unquote(path), raw_path=path.encode("latin-1"))
    assert b"TOPSECRET" not in raw.body and raw.status in (200, 404)
    expect_headers(raw)


def test_an_absolute_filesystem_path_is_not_a_file_of_the_spa(hostile_tree: Path) -> None:
    app = make_app(hostile_tree)
    outside = hostile_tree.parent / "secret.txt"
    for path in ("/" + str(outside), "//" + str(outside).lstrip("/"), "/" + str(hostile_tree.parent / "outside" / "inner.txt")):
        raw = run_asgi(app, "GET", path)
        assert b"TOPSECRET" not in raw.body and raw.status in (200, 404), path


def test_other_files_of_the_build_are_served_but_not_marked_immutable(static_dir: Path) -> None:
    (static_dir / "robots.txt").write_text("User-agent: *")
    client = TestClient(make_app(static_dir), base_url=ORIGIN)
    response = client.get("/robots.txt")
    assert response.status_code == 200 and response.text == "User-agent: *"
    assert "immutable" not in response.headers.get("cache-control", "")


def test_case_variants_of_the_shell_and_assets_get_the_same_cache_rules(static_dir: Path) -> None:
    if not (static_dir / "INDEX.HTML").exists():
        pytest.skip("this filesystem is case-sensitive: INDEX.HTML is not index.html")
    client = TestClient(make_app(static_dir), base_url=ORIGIN)
    for path in ("/INDEX.HTML", "/Index.Html"):
        response = client.get(path)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store", path
    for path in ("/Assets/app.js", "/ASSETS/APP.JS"):
        response = client.get(path)
        assert response.status_code == 200 and response.headers["cache-control"] == "public, max-age=31536000, immutable", path
    assert client.get("/Assets/missing.js").status_code == 404


def test_a_symlink_in_assets_to_the_shell_is_not_an_asset(static_dir: Path) -> None:
    (static_dir / "assets" / "shell-alias.js").symlink_to(static_dir / "index.html")
    response = TestClient(make_app(static_dir), base_url=ORIGIN).get("/assets/shell-alias.js")
    assert response.status_code == 404 and problem_code(response) == "not_found"
    assert "immutable" not in response.headers["cache-control"]


def test_a_symlink_in_assets_to_another_build_file_is_not_immutable(static_dir: Path) -> None:
    (static_dir / "robots.txt").write_text("User-agent: *")
    (static_dir / "assets" / "robots-alias.txt").symlink_to(static_dir / "robots.txt")
    response = TestClient(make_app(static_dir), base_url=ORIGIN).get("/assets/robots-alias.txt")
    assert response.text == "User-agent: *" and "immutable" not in response.headers.get("cache-control", "")


def test_a_symlink_that_stays_inside_the_directory_is_served(hostile_tree: Path) -> None:
    client = TestClient(make_app(hostile_tree), base_url=ORIGIN)
    assert client.get("/assets/alias.js").text == "console.log('app')"


def test_the_static_dir_itself_may_be_a_symlink(tmp_path: Path, static_dir: Path) -> None:
    link = tmp_path / "dist-link"
    link.symlink_to(static_dir, target_is_directory=True)
    client = TestClient(make_app(link), base_url=ORIGIN)
    assert client.get("/assets/app.js").text == "console.log('app')" and "<title>" in client.get("/").text


def test_conftest_static_dir_has_no_hostile_files(static_dir: Path) -> None:
    # Guards the traversal tests above: a leak can only be detected if the planted marker is the only source.
    assert sorted(p.name for p in static_dir.rglob("*") if p.is_file()) == ["app.js", "index.html"]
