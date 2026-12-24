from __future__ import annotations

import base64
import inspect
import itertools
import re
from urllib.parse import unquote, urljoin, urlsplit

import pytest
from conftest import FakeClock

from zaaf_console_managed import sessions as sessions_module
from zaaf_console_managed.oidc import Identity, Tokens
from zaaf_console_managed.sessions import (
    EVICTABLE_IDLE_SECONDS,
    LOGIN_TTL_SECONDS,
    MAX_PENDING_LOGINS,
    RETURN_PATH_MAX,
    STEP_UP_BACKWARD_SKEW_SECONDS,
    LoginStore,
    SessionStore,
    TooManySessions,
    safe_return_path,
)
from zaaf_console_managed.settings import SessionSettings

IDENTITY = Identity("alice", "Alice", None)
URL_SAFE = re.compile(r"[A-Za-z0-9_-]+")


def tokens(clock: FakeClock) -> Tokens:
    return Tokens("AT-secret", "RT-secret", "IT-secret", clock() + 3600)


def store(clock: FakeClock, **kwargs: int) -> SessionStore:
    return SessionStore(SessionSettings(**kwargs), clock)


def entropy_bits(value: str) -> int:
    return len(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))) * 8


# --- sessions: identifiers ------------------------------------------------------------------------


def test_create_gives_unique_unguessable_ids_and_csrf_tokens(clock: FakeClock) -> None:
    sessions = store(clock)
    a, b = sessions.create(IDENTITY, tokens(clock), stepped_up=True), sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    assert a.id != b.id and a.csrf_token != b.csrf_token and a.csrf_token != a.id
    assert len(a.id) >= 43  # 256 bits, URL-safe base64
    assert URL_SAFE.fullmatch(a.id) and URL_SAFE.fullmatch(a.csrf_token)  # fit a cookie value and a header
    assert entropy_bits(a.id) >= 256 and entropy_bits(a.csrf_token) >= 256
    assert (a.subject, a.display, a.authenticated_at) == ("alice", "Alice", clock())
    assert (a.created_at, a.last_seen) == (clock(), clock())
    assert (a.access_token, a.refresh_token, a.id_token) == ("AT-secret", "RT-secret", "IT-secret")
    assert a.access_expires_at == clock() + 3600 and a.in_flight == 0


def test_a_thousand_ids_never_collide_and_a_removed_id_is_not_reused(clock: FakeClock) -> None:
    sessions = store(clock, max_sessions=3000)
    created = [sessions.create(IDENTITY, tokens(clock), stepped_up=True) for _ in range(2000)]
    assert len({s.id for s in created}) == 2000 and len({s.csrf_token for s in created}) == 2000
    gone = created[0].id
    sessions.delete(gone)
    assert gone not in {sessions.create(IDENTITY, tokens(clock), stepped_up=True).id for _ in range(50)}


def test_session_and_csrf_secrets_come_from_the_csprng_with_256_bits(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int | None] = []

    def fake_token_urlsafe(nbytes: int | None = None) -> str:
        calls.append(nbytes)
        return f"from-secrets-{len(calls)}"

    monkeypatch.setattr(sessions_module.secrets, "token_urlsafe", fake_token_urlsafe)
    session = store(clock).create(IDENTITY, tokens(clock), stepped_up=True)
    assert {session.id, session.csrf_token} == {"from-secrets-1", "from-secrets-2"}
    assert len(calls) == 2 and all(n is not None and n >= 32 for n in calls)


def test_sign_in_cannot_adopt_an_id_so_there_is_no_fixation(clock: FakeClock) -> None:
    # `create` has no way to be handed an identifier: the caller (the callback) cannot pass the cookie in.
    assert list(inspect.signature(SessionStore.create).parameters) == ["self", "identity", "tokens", "stepped_up"]
    assert inspect.signature(SessionStore.create).parameters["stepped_up"].default is inspect.Parameter.empty  # no safe-looking default to forget
    sessions = store(clock)
    old = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    new = sessions.create(IDENTITY, tokens(clock), stepped_up=True)  # the same user signing in again
    assert new.id != old.id and sessions.get(new.id) is new


def test_repr_never_shows_tokens_session_id_or_csrf_token(clock: FakeClock) -> None:
    session = store(clock).create(IDENTITY, tokens(clock), stepped_up=True)
    text = repr(session)
    for secret in ("AT-secret", "RT-secret", "IT-secret", session.id, session.csrf_token):
        assert secret not in text


# --- sessions: expiry -----------------------------------------------------------------------------


def test_idle_and_absolute_expiry(clock: FakeClock) -> None:
    sessions = store(clock)
    session = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(1799)
    assert sessions.get(session.id) is session  # touching it restarts the idle timer
    clock.advance(1799)
    assert sessions.get(session.id) is session
    clock.advance(1800)
    assert sessions.get(session.id) is None
    assert len(sessions) == 0

    keep = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    for _ in range(16):
        clock.advance(1700)
        assert sessions.get(keep.id) is not None
    clock.advance(1700)
    assert sessions.get(keep.id) is None  # 8 hours since creation, however active


def test_idle_boundary_is_exact_and_get_marks_the_session_used(clock: FakeClock) -> None:
    sessions = store(clock, idle_seconds=100, absolute_seconds=10_000)
    session = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(99)
    assert sessions.get(session.id) is session and session.last_seen == clock()
    clock.advance(100)  # idle for exactly the limit: over
    assert sessions.get(session.id) is None


def test_a_lookup_can_leave_the_idle_timer_alone_and_touch_marks_activity_later(clock: FakeClock) -> None:
    sessions = store(clock, idle_seconds=100, absolute_seconds=10_000)
    session = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    created = session.last_seen
    clock.advance(60)
    assert sessions.get(session.id, touch=False) is session and session.last_seen == created
    clock.advance(40)  # 100 s since the last real activity: over, whatever the lookups did
    assert sessions.get(session.id, touch=False) is None
    other = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(60)
    sessions.touch(other)
    assert other.last_seen == clock()
    clock.advance(99)
    assert sessions.get(other.id) is other


def test_absolute_boundary_is_exact_even_for_an_active_session(clock: FakeClock) -> None:
    sessions = store(clock, idle_seconds=2000, absolute_seconds=3600)
    session = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(1800)
    assert sessions.get(session.id) is session
    clock.advance(1799)  # 3599 s since creation
    assert sessions.get(session.id) is session
    clock.advance(1)  # 3600 s
    assert sessions.get(session.id) is None
    assert len(sessions) == 0


def test_an_expired_session_is_gone_for_good(clock: FakeClock) -> None:
    sessions = store(clock, idle_seconds=60)
    session = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(61)
    assert sessions.get(session.id) is None
    clock.now -= 61  # even if the clock were set back, the session was deleted, not just hidden
    assert sessions.get(session.id) is None


def test_unknown_id_and_delete(clock: FakeClock) -> None:
    sessions = store(clock)
    assert sessions.get("nope") is None
    session = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    sessions.delete(session.id)
    sessions.delete(session.id)
    assert sessions.get(session.id) is None
    assert len(sessions) == 0


# --- sessions: the cap ----------------------------------------------------------------------------


def test_cap_evicts_only_a_long_idle_session(clock: FakeClock) -> None:
    sessions = store(clock, max_sessions=2)
    first = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(10)
    sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    with pytest.raises(TooManySessions):
        sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(EVICTABLE_IDLE_SECONDS)
    newest = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    assert sessions.get(first.id) is None and sessions.get(newest.id) is newest
    assert len(sessions) == 2


def test_eviction_threshold_is_exactly_300_seconds_idle(clock: FakeClock) -> None:
    assert EVICTABLE_IDLE_SECONDS == 300
    sessions = store(clock, max_sessions=1)
    first = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(EVICTABLE_IDLE_SECONDS - 1)
    with pytest.raises(TooManySessions):
        sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    assert sessions.get(first.id) is first and len(sessions) == 1  # the refusal changed nothing
    clock.advance(EVICTABLE_IDLE_SECONDS)  # idle 299 + 300: the get above restarted the idle timer
    second = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    assert sessions.get(first.id) is None and sessions.get(second.id) is second


def test_cap_evicts_the_longest_idle_session_not_the_oldest_one(clock: FakeClock) -> None:
    sessions = store(clock, max_sessions=2)
    oldest = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(100)
    idle = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(300)  # oldest has been idle 400 s, idle 300 s
    assert sessions.get(oldest.id) is oldest  # the oldest session is the one in use
    newcomer = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    assert sessions.get(oldest.id) is oldest, "an active user was signed out for a newcomer"
    assert sessions.get(idle.id) is None and sessions.get(newcomer.id) is newcomer


def test_cap_never_exceeds_max_sessions(clock: FakeClock) -> None:
    sessions = store(clock, max_sessions=5)
    for _ in range(5):
        sessions.create(IDENTITY, tokens(clock), stepped_up=True)
        clock.advance(EVICTABLE_IDLE_SECONDS)  # each earlier one is evictable by the time the next arrives
    for _ in range(20):
        sessions.create(IDENTITY, tokens(clock), stepped_up=True)
        assert len(sessions) <= 5
        clock.advance(EVICTABLE_IDLE_SECONDS)


def test_default_cap_is_a_thousand(clock: FakeClock) -> None:
    sessions = SessionStore(SessionSettings(), clock)
    created = [sessions.create(IDENTITY, tokens(clock), stepped_up=True) for _ in range(1000)]
    with pytest.raises(TooManySessions):
        sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    assert len(sessions) == 1000 and sessions.get(created[0].id) is created[0]


def test_cap_frees_expired_sessions_first(clock: FakeClock) -> None:
    sessions = store(clock, max_sessions=1, idle_seconds=60)
    sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(61)
    assert sessions.create(IDENTITY, tokens(clock), stepped_up=True) is not None


def test_purging_expired_sessions_keeps_the_live_ones(clock: FakeClock) -> None:
    sessions = store(clock, max_sessions=10, idle_seconds=100, absolute_seconds=10_000)
    stale = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(60)
    live = sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    clock.advance(60)  # stale idle 120 s, live idle 60 s
    sessions.create(IDENTITY, tokens(clock), stepped_up=True)
    assert len(sessions) == 2  # the stale one was purged, nothing live was evicted
    assert sessions.get(stale.id) is None and sessions.get(live.id) is live


# --- sessions: tokens -----------------------------------------------------------------------------


def test_apply_replaces_the_tokens(clock: FakeClock) -> None:
    session = store(clock).create(IDENTITY, tokens(clock), stepped_up=True)
    session.apply(Tokens("a2", "r2", None, clock() + 99))
    assert (session.access_token, session.refresh_token, session.access_expires_at) == ("a2", "r2", clock() + 99)
    assert session.id_token == "IT-secret"  # the ID token only changes at sign-in


def test_apply_never_takes_an_id_token_from_a_refresh(clock: FakeClock) -> None:
    session = store(clock).create(IDENTITY, tokens(clock), stepped_up=True)
    session.apply(Tokens("a2", "r2", "UNVERIFIED-ID-TOKEN", clock() + 99))
    assert session.id_token == "IT-secret"
    assert (session.access_token, session.refresh_token) == ("a2", "r2")


def test_apply_keeps_what_it_is_given_when_the_idp_dropped_the_refresh_token(clock: FakeClock) -> None:
    session = store(clock).create(IDENTITY, tokens(clock), stepped_up=True)
    session.apply(Tokens("a2", None, None, clock() + 99))
    assert session.refresh_token is None  # `refresh()` carries the old one forward; this class does not guess


# --- login state ----------------------------------------------------------------------------------


def test_login_state_is_single_use_and_expires(clock: FakeClock) -> None:
    logins = LoginStore(clock)
    login = logins.create("/sets/prod/")
    assert len({login.state, login.nonce, login.verifier, login.binder}) == 4
    assert logins.take(login.state) == login
    assert logins.take(login.state) is None
    expired = logins.create(None)
    clock.advance(LOGIN_TTL_SECONDS)
    assert logins.take(expired.state) is None
    assert logins.take("unknown") is None


def test_login_ttl_boundary_is_exact_and_an_expired_state_is_consumed(clock: FakeClock) -> None:
    assert LOGIN_TTL_SECONDS == 600
    logins = LoginStore(clock)
    just_in_time, too_late = logins.create(None), logins.create(None)
    clock.advance(LOGIN_TTL_SECONDS - 1)
    assert logins.take(just_in_time.state) == just_in_time
    clock.advance(1)
    assert logins.take(too_late.state) is None
    clock.now -= 1  # even with the clock back inside the window, an expired state was consumed by the take
    assert logins.take(too_late.state) is None


def test_login_values_are_distinct_random_and_fit_pkce(clock: FakeClock) -> None:
    logins = LoginStore(clock)
    batch = [logins.create(None) for _ in range(200)]
    for field_name in ("state", "nonce", "verifier", "binder"):
        assert len({getattr(login, field_name) for login in batch}) == 200
    sample = batch[0]
    for value in (sample.state, sample.nonce, sample.binder):
        assert URL_SAFE.fullmatch(value) and entropy_bits(value) >= 256
    assert URL_SAFE.fullmatch(sample.verifier) and 43 <= len(sample.verifier) <= 128  # RFC 7636 section 4.1
    assert entropy_bits(sample.verifier) >= 256
    assert sample.created_at == clock()


def test_login_secrets_come_from_the_csprng_with_256_bits(clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int | None] = []

    def fake_token_urlsafe(nbytes: int | None = None) -> str:
        calls.append(nbytes)
        return f"from-secrets-{len(calls)}"

    monkeypatch.setattr(sessions_module.secrets, "token_urlsafe", fake_token_urlsafe)
    login = LoginStore(clock).create(None)
    assert {login.state, login.nonce, login.verifier, login.binder} == {f"from-secrets-{i}" for i in (1, 2, 3, 4)}
    assert len(calls) == 4 and all(n is not None and n >= 32 for n in calls)


def test_login_repr_hides_state_nonce_verifier_and_binder(clock: FakeClock) -> None:
    login = LoginStore(clock).create("/sets/prod/")
    text = repr(login)
    for secret in (login.state, login.nonce, login.verifier, login.binder):
        assert secret not in text


def test_pending_logins_are_capped(clock: FakeClock) -> None:
    logins = LoginStore(clock)
    first = logins.create(None)
    for _ in range(MAX_PENDING_LOGINS):
        logins.create(None)
    assert logins.take(first.state) is None


def test_pending_cap_drops_only_the_oldest_and_keeps_the_newest(clock: FakeClock) -> None:
    assert MAX_PENDING_LOGINS == 1000
    logins = LoginStore(clock)
    created = []
    for _ in range(MAX_PENDING_LOGINS + 3):
        created.append(logins.create(None))
        clock.advance(0.1)  # 1003 sign-ins span 100 s: all still inside the TTL
    assert len(logins) == MAX_PENDING_LOGINS
    assert [logins.take(login.state) for login in created[:3]] == [None, None, None]
    assert logins.take(created[3].state) == created[3]  # the oldest survivor
    assert logins.take(created[-1].state) == created[-1]


def test_login_create_sanitizes_the_return_path(clock: FakeClock) -> None:
    logins = LoginStore(clock)
    assert logins.create("/sets/prod/?tab=1").return_path == "/sets/prod/?tab=1"
    for evil in (None, "", "//evil.example.com", "/\\evil.example.com", "https://evil.example.com/", "/api/managed/me"):
        assert logins.create(evil).return_path == "/"


# --- the return path allow-list -------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        ("/", "/"),
        ("/sets/prod/configuration", "/sets/prod/configuration"),
        ("/sets/prod/?tab=1", "/sets/prod/?tab=1"),
        (None, "/"),
        ("", "/"),
        ("sets/prod", "/"),
        ("//evil.example.com", "/"),
        ("/\\evil.example.com", "/"),
        ("https://evil.example.com/", "/"),
        ("javascript:alert(1)", "/"),
        ("/a\nb", "/"),
        ("/a\x00b", "/"),
        ("/" + "a" * 512, "/"),
        ("/" + "a" * 511, "/" + "a" * 511),
        ("/api/managed/me", "/"),
        ("/auth/login", "/"),
        ("/apiary", "/apiary"),
    ],
)
def test_return_path_allow_list(value: str | None, expected: str) -> None:
    assert safe_return_path(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "/sets/prod/#section",
        "/sets/prod/?tab=1&x=2",
        "/sets?next=//not-a-redirect-just-a-query",
        "/sets?q=a%20b",
        "/?next=%2Fsets%2Fprod",  # an encoded slash inside a query value is data
        "/sets/prod%2Fx",
        "/authors",
        "/api-docs",
        "/apiary/",
        "/sets/api/x",  # only a leading api or auth segment is refused
        "/sets/auth",
        "/" + "a" * (RETURN_PATH_MAX - 1),
    ],
)
def test_return_path_keeps_ordinary_spa_paths_verbatim(value: str) -> None:
    assert len(value) <= RETURN_PATH_MAX
    assert safe_return_path(value) == value


@pytest.mark.parametrize(
    "value",
    [
        # a second leading slash or a backslash: a protocol-relative URL, including how browsers read `\`
        "///evil.example.com",
        "/\\\\evil.example.com",
        "\\\\evil.example.com",
        "\\/evil.example.com",
        "/\\/evil.example.com",
        "/sets\\prod",
        "/sets/prod\\",
        # schemes and anything that is not an absolute path
        "HTTP://evil.example.com",
        "http:evil.example.com",
        "data:text/html,<script>alert(1)</script>",
        "mailto:a@evil.example.com",
        "https:\\\\evil.example.com",
        " /sets",
        "\t/sets",
        "sets",
        ".",
        "?x=/sets",
        "#/sets",
        # encoded variants: a client or proxy that decodes once or twice must still end up same-origin
        "/%2fevil.example.com",
        "/%2Fevil.example.com",
        "/%2f/evil.example.com",
        "/%5cevil.example.com",
        "/%5Cevil.example.com",
        "/sets%5Cprod",
        "/%255cevil.example.com",
        "/%252f%252fevil.example.com",
        "/%25255cevil.example.com",
        "/%255Cevil.example.com",
        "/%2e%2e/%2e%2e/evil",
        # control characters, raw and encoded
        "/a\rb",
        "/a\tb",
        "/a\x1bb",
        "/a\x7fb",
        "/a\x85b",
        "/%0d%0aSet-Cookie:%20pwned=1",
        "/%0a",
        "/%00",
        "/%09",
        "/%7f",
        "/%250d%250a",
        "/%e2%80%aeevil",  # encoded right-to-left override, zero-width space, line and paragraph separators, BOM
        "/%e2%80%8bevil",
        "/%e2%80%a8",
        "/%e2%80%a9",
        "/%ef%bb%bf",
        "/%c2%85",
        # Unicode: slash and backslash lookalikes, bidirectional and invisible characters, separators, surrogates
        "/\uff0f\uff0fevil.example.com",
        "/\uff3cevil.example.com",
        "/\u2215evil.example.com",
        "/\u2044evil.example.com",
        "/\u29f5evil.example.com",
        "/\u202eevil",
        "/\u200bevil",
        "/\u2028",
        "/\u2029",
        "/\ufeff",
        "/\ud800",
        "/\u00e9",
        "/\U0001f600",
        "/sets/prod name",
        # dot segments that would climb into the API or auth paths
        "/sets/../api/managed/me",
        "/./api/managed/me",
        "/sets/./x",
        "/..",
        "/%2e%2e/api/managed/me",
        "/%2E%2E/%61pi/managed/me",
        "/sets/%2e%2e/auth/login",
        # the API and the auth endpoints, however they are spelled
        "/api",
        "/api/",
        "/api?x=1",
        "/api#x",
        "/API/managed/me",
        "/Api/managed/me",
        "/%61pi/managed/me",
        "/%41PI",
        "/api%3fx=1",
        "/api%23x",
        "/api%2fmanaged",
        "/auth",
        "/auth/",
        "/auth?x=1",
        "/Auth/callback",
        "/AUTH/login",
        "/%61uth/login",
        "/auth/step-up?return=/",
        # size
        "/" + "a" * RETURN_PATH_MAX,
        "/" + "%2e" * 200,
        # not text at all
        5,
        b"/sets",
        ["/sets"],
    ],
)
def test_return_path_rejects_open_redirect_attempts(value: object) -> None:
    assert safe_return_path(value) == "/"  # type: ignore[arg-type]


@pytest.mark.parametrize("rounds", range(1, 9))
def test_return_path_rejects_a_slash_hidden_under_any_depth_of_encoding(rounds: int) -> None:
    hidden = "%2f"  # an encoded slash right after the leading one: `//evil.example.com` once decoded
    for _ in range(rounds - 1):
        hidden = hidden.replace("%", "%25")
    assert safe_return_path("/" + hidden + "evil.example.com") == "/"
    backslash = "%5c"
    for _ in range(rounds - 1):
        backslash = backslash.replace("%", "%25")
    assert safe_return_path("/" + backslash + "evil.example.com") == "/"


def _encoded_again(value: str, times: int) -> str:
    for _ in range(times):
        value = value.replace("%", "%25")
    return value


def test_a_benign_double_encoded_query_is_kept_as_sent() -> None:
    assert safe_return_path("/sets?q=a%2520b") == "/sets?q=a%2520b"  # an encoded space, encoded once more by a proxy


@pytest.mark.parametrize("times", [0, 1, 2, 3])
def test_a_benign_value_that_needs_up_to_four_decodings_is_kept_as_sent(times: int) -> None:
    value = "/sets?q=a" + _encoded_again("%20", times) + "b"  # `times` + 1 rounds of decoding until nothing changes
    assert safe_return_path(value) == value


@pytest.mark.parametrize("times", [4, 5, 9])
def test_a_value_that_is_still_changing_after_four_decodings_is_refused(times: int) -> None:
    assert safe_return_path("/sets?q=a" + _encoded_again("%20", times) + "b") == "/"


@pytest.mark.parametrize("value", ["/%25252fevil.example.com", "/%25255cevil.example.com", "/%25252f%25252fevil.example.com"])
def test_a_triple_encoded_slash_or_backslash_is_refused(value: str) -> None:
    assert safe_return_path(value) == "/"


def test_return_path_length_limit_counts_the_whole_value() -> None:
    assert RETURN_PATH_MAX == 512
    assert safe_return_path("/" + "a" * 511) == "/" + "a" * 511  # 512 characters
    assert safe_return_path("/" + "a" * 512) == "/"  # 513
    assert safe_return_path("/?" + "a" * 600) == "/"  # query strings count


def test_return_path_never_leads_a_browser_off_the_origin_or_into_the_api() -> None:
    """Independent oracle: resolve what the guard lets through the way a browser (and a decoding client) would."""
    base = "https://console.example.com"
    tokens_ = ["/", "\\", "%2f", "%5c", "%2e", ".", "api", "?", "\n", "\u00e9"]
    checked = accepted = 0
    for length in range(6):
        for combo in itertools.product(tokens_, repeat=length):
            value = "".join(combo)
            checked += 1
            result = safe_return_path(value)
            if result == "/":
                continue
            assert result == value
            accepted += 1
            layers = [result]
            for _ in range(2):  # one and two rounds of percent-decoding
                layers.append(unquote(layers[-1]))
            for layer in layers:
                target = urlsplit(urljoin(base, layer.replace("\\", "/")))  # a browser reads `\` as `/`
                assert (target.scheme, target.netloc) == ("https", "console.example.com"), value
                path = unquote(target.path).lower()
                assert path != "/api" and not path.startswith("/api/"), value
    assert checked > 100_000 and accepted > 100  # the oracle really looked at accepted values


def test_a_new_session_is_stepped_up_at_sign_in(clock: FakeClock) -> None:
    session = store(clock).create(IDENTITY, tokens(clock), stepped_up=True)
    assert session.stepped_up_at == session.authenticated_at == clock()


def test_step_up_fresh_counts_the_window_inclusively(clock: FakeClock) -> None:
    session = store(clock).create(IDENTITY, tokens(clock), stepped_up=True)
    assert session.step_up_fresh(clock() + 600, 600) is True
    assert session.step_up_fresh(clock() + 601, 600) is False


def test_step_up_fresh_fails_closed_when_the_clock_stepped_back_far(clock: FakeClock) -> None:
    session = store(clock).create(IDENTITY, tokens(clock), stepped_up=True)
    skew = STEP_UP_BACKWARD_SKEW_SECONDS
    assert session.step_up_fresh(clock() - skew, 600) is True  # a little skew between hosts is tolerated
    assert session.step_up_fresh(clock() - skew - 1, 600) is False  # a clock that jumped back is not "fresh"
    assert session.step_up_fresh(clock() - 3600, 600) is False
    assert session.step_up_fresh(clock() + 600, 600) is True
    assert session.step_up_fresh(clock() + 601, 600) is False


def test_a_step_up_login_remembers_the_session_it_belongs_to(clock: FakeClock) -> None:
    logins = LoginStore(clock)
    assert logins.create("/x").step_up_session is None
    pending = logins.create("/x", step_up_session="session-id")
    assert pending.step_up_session == "session-id"
    assert "session-id" not in repr(pending)  # a credential: never in a log line
    assert logins.take(pending.state) == pending


def test_a_session_created_without_a_step_up_is_never_fresh(clock: FakeClock) -> None:
    session = store(clock).create(IDENTITY, tokens(clock), stepped_up=False)
    assert session.stepped_up_at == 0.0 and session.authenticated_at == clock()
    assert session.step_up_fresh(clock(), 3600) is False
