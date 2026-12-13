from __future__ import annotations

from conftest import BASE_URL, CSRF, NEW_PASSWORD, FakeClock, sign_in, sign_in_and_change_password
from fastapi.testclient import TestClient


def test_unauthenticated_requests_get_401_problem(make_client) -> None:
    client = make_client()
    for method, path in [("GET", "/api/auth/session"), ("POST", "/api/auth/password")]:
        response = client.request(method, path, json={}, headers=CSRF)
        assert response.status_code == 401
        assert response.headers["content-type"] == "application/problem+json"
        assert response.json()["code"] == "unauthenticated"


def test_login_sets_a_strict_http_only_session_cookie(make_client) -> None:
    client = make_client()
    response = sign_in(client)
    assert response.status_code == 200
    assert response.json() == {"user": "admin", "must_change_password": True}
    cookie = response.headers["set-cookie"].lower()
    assert cookie.startswith("zaaf_session=")
    for attribute in ("httponly", "samesite=strict", "path=/", "max-age=28800"):
        assert attribute in cookie


def test_wrong_password_and_unknown_user_look_the_same(make_client) -> None:
    client = make_client()
    wrong = client.post("/api/auth/login", json={"username": "admin", "password": "x"}, headers=CSRF)
    unknown = client.post("/api/auth/login", json={"username": "root", "password": "x"}, headers=CSRF)
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()


def test_password_change_rules(make_client) -> None:
    client = make_client()
    sign_in(client)
    cases = [
        ({"current_password": "nope", "new_password": NEW_PASSWORD}, "invalid_current_password"),
        ({"current_password": "admin123", "new_password": "short"}, "password_policy"),
        ({"current_password": "admin123", "new_password": "admin123"}, "password_policy"),
    ]
    for body, code in cases:
        response = client.post("/api/auth/password", json=body, headers=CSRF)
        assert response.status_code == 400
        assert response.json()["code"] == code


def test_password_change_rotates_the_session(make_client) -> None:
    client = make_client()
    sign_in(client)
    old_cookie = client.cookies["zaaf_session"]
    response = client.post(
        "/api/auth/password", json={"current_password": "admin123", "new_password": NEW_PASSWORD}, headers=CSRF
    )
    assert response.json() == {"user": "admin", "must_change_password": False}
    assert client.cookies["zaaf_session"] != old_cookie
    assert client.get("/api/auth/session").json() == {"user": "admin", "must_change_password": False}
    stale = TestClient(client.app, base_url=BASE_URL, cookies={"zaaf_session": old_cookie})
    assert stale.get("/api/auth/session").status_code == 401


def test_password_change_revokes_the_users_other_sessions(make_client) -> None:
    client = make_client()
    sign_in(client)
    other = TestClient(client.app, base_url=BASE_URL)
    assert sign_in(other).status_code == 200
    assert other.get("/api/auth/session").status_code == 200
    response = client.post(
        "/api/auth/password", json={"current_password": "admin123", "new_password": NEW_PASSWORD}, headers=CSRF
    )
    assert response.status_code == 200
    assert other.get("/api/auth/session").status_code == 401
    assert client.get("/api/auth/session").status_code == 200


def test_five_failures_lock_the_username_for_30_seconds(make_client, clock: FakeClock) -> None:
    client = make_client()
    for _ in range(5):
        assert sign_in(client, "wrong").status_code == 401
    locked = sign_in(client)  # even the right password is refused while locked
    assert locked.status_code == 429
    assert locked.json()["code"] == "login_locked"
    assert locked.headers["retry-after"] == "30"
    clock.advance(30)
    assert sign_in(client).status_code == 200


def test_locked_login_does_not_verify_or_count_more_failures(make_client, clock: FakeClock, monkeypatch) -> None:
    from zaaf_console.auth_store import AuthStore

    client = make_client()
    for _ in range(5):
        assert sign_in(client, "wrong").status_code == 401
    calls: list[str] = []
    real_verify = AuthStore.verify

    def counting_verify(self, username, password):
        calls.append(username)
        return real_verify(self, username, password)

    monkeypatch.setattr(AuthStore, "verify", counting_verify)
    for _ in range(3):
        assert sign_in(client, "wrong").status_code == 429
    assert calls == []
    clock.advance(30)
    # Lock expired; the refused attempts above must not have extended it or kept a failure count.
    assert sign_in(client, "wrong").status_code == 401
    assert sign_in(client).status_code == 200
    assert calls == ["admin", "admin"]


def test_cheap_rejections_do_not_count_toward_the_lockout(make_client) -> None:
    client = make_client()
    for _ in range(6):
        too_long = client.post("/api/auth/login", json={"username": "admin", "password": "x" * 1025}, headers=CSRF)
        assert too_long.status_code == 400
        assert too_long.json()["code"] == "invalid_request"
        long_name = client.post("/api/auth/login", json={"username": "a" * 129, "password": "x"}, headers=CSRF)
        assert long_name.status_code == 400
        malformed = client.post("/api/auth/login", content=b"{not json", headers={**CSRF, "Content-Type": "application/json"})
        assert malformed.status_code == 400
        assert client.post("/api/auth/login", json={"username": "admin"}, headers=CSRF).status_code == 400
    assert sign_in(client).status_code == 200


def test_lone_surrogates_are_a_400_problem_not_a_500(make_client) -> None:
    client = make_client()
    json_headers = {**CSRF, "Content-Type": "application/json"}
    for _ in range(6):  # a cheap rejection: never counts toward the lockout
        for body in (b'{"username": "admin", "password": "\\ud800"}', b'{"username": "\\udfff", "password": "x"}'):
            response = client.post("/api/auth/login", content=body, headers=json_headers)
            assert response.status_code == 400
            assert response.json()["code"] == "invalid_request"
    assert sign_in(client).status_code == 200
    for body in (
        b'{"current_password": "\\ud800", "new_password": "correct horse battery"}',
        b'{"current_password": "admin123", "new_password": "\\ud800\\ud800\\ud800\\ud800\\ud800\\ud800\\ud800\\ud800\\ud800\\ud800\\ud800\\ud800"}',
    ):
        response = client.post("/api/auth/password", content=body, headers=json_headers)
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_request"


def test_wrong_current_password_counts_toward_the_lockout(make_client, clock: FakeClock) -> None:
    client = make_client()
    assert sign_in(client).status_code == 200
    wrong = {"current_password": "nope", "new_password": NEW_PASSWORD}
    for _ in range(5):
        response = client.post("/api/auth/password", json=wrong, headers=CSRF)
        assert response.json()["code"] == "invalid_current_password"
    locked = client.post(
        "/api/auth/password", json={"current_password": "admin123", "new_password": NEW_PASSWORD}, headers=CSRF
    )
    assert locked.status_code == 429
    assert locked.json()["code"] == "login_locked"
    assert locked.headers["retry-after"] == "30"
    # The same username is locked out of signing in too.
    assert sign_in(TestClient(client.app, base_url=BASE_URL)).status_code == 429
    clock.advance(30)
    ok = client.post(
        "/api/auth/password", json={"current_password": "admin123", "new_password": NEW_PASSWORD}, headers=CSRF
    )
    assert ok.status_code == 200


def test_logout_ends_the_session(make_client) -> None:
    client = make_client()
    sign_in_and_change_password(client)
    assert client.post("/api/auth/logout", headers=CSRF).status_code == 204
    assert client.get("/api/auth/session").status_code == 401


def test_session_expires_after_30_idle_minutes(make_client, clock: FakeClock) -> None:
    client = make_client()
    sign_in_and_change_password(client)
    clock.advance(30 * 60)
    assert client.get("/api/auth/session").json()["code"] == "unauthenticated"


def test_reset_password_applies_to_a_running_server(make_client, tmp_path) -> None:
    from zaaf_console.auth_store import AuthStore

    client = make_client()
    sign_in_and_change_password(client)
    AuthStore(tmp_path / "state" / "auth.json").reset()
    assert client.get("/api/auth/session").json() == {"user": "admin", "must_change_password": True}
    assert sign_in(client).status_code == 200


def _slow_verify(monkeypatch, calls: list[str]) -> None:
    import time

    from zaaf_console.auth_store import AuthStore

    real_verify = AuthStore.verify

    def slow(self, username, password):
        calls.append(username)
        time.sleep(0.2)
        return real_verify(self, username, password)

    monkeypatch.setattr(AuthStore, "verify", slow)


def test_a_parallel_burst_of_wrong_logins_gets_at_most_five_verifications(make_client, monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    client = make_client()
    calls: list[str] = []
    _slow_verify(monkeypatch, calls)
    with ThreadPoolExecutor(30) as pool:
        codes = list(pool.map(lambda i: sign_in(client, f"guess-{i}").status_code, range(30)))
    assert codes.count(401) <= 5
    assert codes.count(429) >= 25
    assert set(codes) <= {401, 429}
    assert len(calls) <= 5


def test_a_parallel_burst_of_wrong_current_passwords_is_capped_too(make_client, monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    client = make_client()
    assert sign_in(client).status_code == 200
    calls: list[str] = []
    import time

    from zaaf_console.auth_store import AuthStore

    real_matches = AuthStore._password_matches

    def slow_matches(self, password_hash, password):
        calls.append(password)
        time.sleep(0.2)
        return real_matches(self, password_hash, password)

    monkeypatch.setattr(AuthStore, "_password_matches", slow_matches)
    body = {"current_password": "nope", "new_password": NEW_PASSWORD}
    with ThreadPoolExecutor(20) as pool:
        codes = list(pool.map(lambda _: client.post("/api/auth/password", json=body, headers=CSRF).status_code, range(20)))
    assert codes.count(400) <= 5
    assert codes.count(429) >= 15
    assert len(calls) <= 5


def test_successful_password_change_clears_earlier_wrong_attempts(make_client) -> None:
    client = make_client()
    assert sign_in(client).status_code == 200
    for _ in range(3):
        wrong = {"current_password": "nope", "new_password": NEW_PASSWORD}
        assert client.post("/api/auth/password", json=wrong, headers=CSRF).status_code == 400
    ok = {"current_password": "admin123", "new_password": NEW_PASSWORD}
    assert client.post("/api/auth/password", json=ok, headers=CSRF).status_code == 200
    # Four more wrong sign-ins would have hit the lock (3 + 4 > 5) if the count had lingered.
    for _ in range(4):
        assert sign_in(client, "wrong").status_code == 401
    assert sign_in(client, NEW_PASSWORD).status_code == 200


def test_logout_clears_the_cookie(make_client) -> None:
    client = make_client()
    sign_in_and_change_password(client)
    response = client.post("/api/auth/logout", headers=CSRF)
    cookie = response.headers["set-cookie"].lower()
    assert cookie.startswith('zaaf_session="";') or cookie.startswith("zaaf_session=;")
    assert "max-age=0" in cookie
    assert "path=/" in cookie
    assert "zaaf_session" not in client.cookies


def test_login_replaces_a_pre_existing_session(make_client) -> None:
    client = make_client()
    sign_in_and_change_password(client)
    old_cookie = client.cookies["zaaf_session"]
    assert sign_in(client, NEW_PASSWORD).status_code == 200
    assert client.cookies["zaaf_session"] != old_cookie
    stale = TestClient(client.app, base_url=BASE_URL, cookies={"zaaf_session": old_cookie})
    assert stale.get("/api/auth/session").status_code == 401
    assert client.get("/api/auth/session").status_code == 200
