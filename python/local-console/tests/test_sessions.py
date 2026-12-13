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
