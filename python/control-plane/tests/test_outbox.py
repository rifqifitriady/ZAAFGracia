"""The outbox contract for C2 (spec §10): claim with SKIP LOCKED, mark_delivered, NOTIFY on commit."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from typing import Any
from uuid import UUID

import psycopg
import pytest
from conftest import create_set, example_document, insert_set, publish, put_draft, validate
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from gateway_control import publish as publish_module
from gateway_control.store import outbox


def seed(dsn: str, set_name: str, generations: int) -> UUID:
    """A set with revisions 1..n and one undelivered outbox row each."""
    set_id = UUID(insert_set(dsn, set_name))
    with psycopg.connect(dsn, autocommit=True) as conn:
        for generation in range(1, generations + 1):
            document = f'{{"generation":{generation}}}'.encode()
            conn.execute(
                """INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version)
                   VALUES (%s, %s, %s, %s, 'test', %s)""",
                (set_id, generation, hashlib.sha256(document).digest(), document, generation),
            )
            conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, %s)", (set_id, generation))
    return set_id


async def aconnect(dsn: str) -> psycopg.AsyncConnection[dict[str, Any]]:
    # A consumer that waited for another's row (a claim without SKIP LOCKED) fails instead of hanging.
    return await psycopg.AsyncConnection.connect(dsn, autocommit=True, row_factory=dict_row, options="-c lock_timeout=2s")


def test_two_consumers_never_claim_the_same_row(database: str) -> None:
    seed(database, "payments", 3)
    seed(database, "orders", 3)

    async def scenario() -> tuple[list[int], list[int], list[int]]:
        first, second = await aconnect(database), await aconnect(database)
        try:
            async with first.transaction(), second.transaction():
                a = [item.id for item in await outbox.claim(first, 4)]
                b = [item.id for item in await outbox.claim(second, 4)]
            async with first.transaction():
                after = [item.id for item in await outbox.claim(first, 10)]
            return a, b, after
        finally:
            await first.close()
            await second.close()

    a, b, after = asyncio.run(scenario())
    assert len(a) == 4 and len(b) == 2
    assert not set(a) & set(b)
    assert sorted(a + b) == sorted(after)  # nothing was delivered, so every row is claimable again


def test_mark_delivered_covers_older_generations(database: str) -> None:
    payments = seed(database, "payments", 3)
    orders = seed(database, "orders", 2)

    async def scenario() -> tuple[int, list[tuple[UUID, int]]]:
        conn = await aconnect(database)
        try:
            async with conn.transaction():
                items = await outbox.claim(conn, 10)
                newest = max(i.generation for i in items if i.set_id == payments)
                marked = await outbox.mark_delivered(conn, payments, newest)
            async with conn.transaction():
                left = [(i.set_id, i.generation) for i in await outbox.claim(conn, 10)]
            return marked, left
        finally:
            await conn.close()

    marked, left = asyncio.run(scenario())
    assert marked == 3
    assert left == [(orders, 1), (orders, 2)]


def test_mark_delivered_stops_at_the_generation_and_stamps_once(database: str) -> None:
    payments = seed(database, "payments", 3)

    async def scenario() -> tuple[int, int, list[int]]:
        conn = await aconnect(database)
        try:
            async with conn.transaction():
                first = await outbox.mark_delivered(conn, payments, 2)
            async with conn.transaction():
                again = await outbox.mark_delivered(conn, payments, 2)
            async with conn.transaction():
                left = [i.generation for i in await outbox.claim(conn, 10)]
            return first, again, left
        finally:
            await conn.close()

    assert asyncio.run(scenario()) == (2, 0, [3])
    stamped = psycopg.connect(database, autocommit=True)
    try:
        delivered = stamped.execute("SELECT generation, delivered_at IS NOT NULL FROM outbox ORDER BY generation").fetchall()
    finally:
        stamped.close()
    assert delivered == [(1, True), (2, True), (3, False)]


def test_claim_returns_outbox_items(database: str) -> None:
    payments = seed(database, "payments", 1)

    async def scenario() -> list[outbox.OutboxItem]:
        conn = await aconnect(database)
        try:
            async with conn.transaction():
                return await outbox.claim(conn, 1)
        finally:
            await conn.close()

    [item] = asyncio.run(scenario())
    assert (item.set_id, item.generation) == (payments, 1) and item.id > 0 and item.created_at is not None


def test_notify_arrives_only_after_commit(
    client: TestClient, token_for: Callable[..., dict[str, str]], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin, editor, publisher = token_for("root", "gc-admins"), token_for("ed", "gc-editors"), token_for("pub", "gc-publishers")
    set_id = create_set(client, admin)
    version = put_draft(client, editor, set_id, example_document(), 0).json()["version"]
    validate(client, editor, set_id)
    listener = psycopg.connect(database, autocommit=True)
    listener.execute("LISTEN gateway_control_outbox")
    before: list[str] = []

    async def peek(conn: Any, set_id: Any, generation: int) -> None:
        before.extend(n.payload for n in listener.notifies(timeout=0.5))

    monkeypatch.setattr(publish_module, "before_commit", peek)
    try:
        assert publish(client, publisher, set_id, 0, version).status_code == 201
        after = [n.payload for n in listener.notifies(timeout=5, stop_after=1)]
    finally:
        listener.close()
    assert before == []
    assert after == [set_id]
