from __future__ import annotations

from conftest import FakeClock

from zaaf_console.sessions import SessionStore


def test_session_ids_are_random_256_bit_tokens(clock: FakeClock) -> None:
    store = SessionStore(clock)
    first, second = store.create("admin"), store.create("admin")
    assert first.id != second.id
    assert len(first.id) >= 43  # 32 random bytes, base64url


def test_idle_timeout_is_30_minutes(clock: FakeClock) -> None:
    store = SessionStore(clock)
    session = store.create("admin")
    clock.advance(29 * 60)
    assert store.get(session.id) is not None  # use resets the idle timer
    clock.advance(29 * 60)
    assert store.get(session.id) is not None
    clock.advance(30 * 60)
    assert store.get(session.id) is None


def test_absolute_lifetime_is_8_hours_even_when_active(clock: FakeClock) -> None:
    store = SessionStore(clock)
    session = store.create("admin")
    for _ in range(31):  # 31 x 15 min = 7 h 45 min
        clock.advance(15 * 60)
        assert store.get(session.id) is not None
    clock.advance(15 * 60)
    assert store.get(session.id) is None


def test_delete_and_delete_all(clock: FakeClock) -> None:
    store = SessionStore(clock)
    a, b = store.create("admin"), store.create("admin")
    store.delete(a.id)
    assert store.get(a.id) is None
    assert store.get(b.id) is not None
    store.delete_all()
    assert store.get(b.id) is None


def test_get_unknown_id_returns_none_and_delete_unknown_id_is_a_noop(clock: FakeClock) -> None:
    store = SessionStore(clock)
    assert store.get("no-such-session") is None
    store.delete("no-such-session")  # must not raise


def test_create_sweeps_abandoned_sessions(clock: FakeClock) -> None:
    store = SessionStore(clock)
    abandoned = store.create("admin")
    clock.advance(31 * 60)  # idle past 30 min, never looked up again
    fresh = store.create("admin")
    assert abandoned.id not in store._sessions
    assert fresh.id in store._sessions


def test_create_sweeps_sessions_past_absolute_lifetime(clock: FakeClock) -> None:
    store = SessionStore(clock)
    old = store.create("admin")
    for _ in range(31):  # active every 15 min up to 7 h 45 min, so never idle
        clock.advance(15 * 60)
        assert store.get(old.id) is not None
    clock.advance(15 * 60)  # now exactly 8 h old but only 15 min idle
    store.create("admin")
    assert old.id not in store._sessions


def test_default_clock_is_wall_clock() -> None:
    import time

    assert SessionStore()._clock is time.time


def test_reauth_is_due_ten_minutes_after_the_last_check(clock) -> None:
    store = SessionStore(clock)
    session = store.create("admin")
    clock.advance(599)
    assert not store.reauth_due(session)
    clock.advance(1)
    assert store.reauth_due(session)
    store.mark_reauth(session.id)
    assert not store.reauth_due(store.get(session.id))
    clock.advance(600)
    assert store.reauth_due(store.get(session.id))


def test_mark_reauth_on_an_unknown_session_is_a_no_op(clock) -> None:
    store = SessionStore(clock)
    store.mark_reauth("no-such-session")
    assert store.get("no-such-session") is None
