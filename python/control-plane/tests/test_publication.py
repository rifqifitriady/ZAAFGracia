"""Publish (spec §7): roles, preconditions, validation binding, the gatewayd version tie, no_changes,
monotonic generations and the revision read API."""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import stat
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import psycopg
import psycopg.sql
import pytest
from conftest import create_set, example_document, execute, publish, put_draft, register_node, rows, run_app, validate
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway_control import publish as publish_module
from gateway_control.problems import BIGINT_MAX
from gateway_control.store import pool as pool_module
from gateway_control.store.drafts import canonical_bytes, sha256_hex
from gateway_control.store.pool import Database
from gateway_control.validate import GatewaydRunner


@pytest.fixture
def roles(token_for: Callable[..., dict[str, str]]) -> dict[str, dict[str, str]]:
    return {
        "admin": token_for("root", "gc-admins"),
        "editor": token_for("ed", "gc-editors"),
        "publisher": token_for("pub", "gc-publishers"),
    }


def variant(n: int) -> dict[str, Any]:
    """A valid document that differs per n."""
    document = example_document()
    document["metadata"]["name"] = f"variant-{n}"
    return document


def ready_draft(client: TestClient, roles: dict[str, dict[str, str]], set_id: str, document: dict[str, Any], version: int) -> int:
    """Writes and validates `document`; returns the new draft version."""
    response = put_draft(client, roles["editor"], set_id, document, version)
    assert response.status_code == 200, response.text
    assert validate(client, roles["editor"], set_id).json()["valid"] is True
    return response.json()["version"]


def test_an_editor_cannot_publish(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    response = publish(client, roles["editor"], set_id, 0, version)
    assert (response.status_code, response.json()["code"], response.json()["required_role"]) == (403, "forbidden", "publisher")
    assert rows(database, "SELECT actor, role, result FROM audit_log WHERE action = 'revision.publish'") == [("ed", "editor", "denied")]
    assert rows(database, "SELECT count(*) FROM revisions") == [(0,)]


def test_publish_creates_generation_1(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    response = publish(client, roles["publisher"], set_id, 0, version)
    assert response.status_code == 201
    assert response.headers["Location"] == f"/api/v1/deployment-sets/{set_id}/revisions/1"
    assert response.headers["ETag"] == '"1"'
    body = response.json()
    sha = sha256_hex(canonical_bytes(variant(1)))
    assert {k: body[k] for k in ("set_id", "generation", "content_sha256", "draft_version", "published_by")} == {
        "set_id": set_id, "generation": 1, "content_sha256": sha, "draft_version": version, "published_by": "pub",
    }
    revision = client.get(response.headers["Location"], headers=roles["editor"]).json()
    assert revision["document"] == variant(1) and revision["generation"] == 1
    assert rows(database, "SELECT document FROM revisions") == [(canonical_bytes(variant(1)),)]
    assert rows(database, "SELECT set_id::text, generation, delivered_at FROM outbox") == [(set_id, 1, None)]
    [(rollout_id,)] = rows(database, "SELECT id::text FROM rollouts")
    assert rows(database, "SELECT result, details FROM audit_log WHERE action = 'revision.publish'") == [
        ("ok", {"draft_version": version, "content_sha256": sha, "generation": 1, "rollout_id": rollout_id, "rollout_mode": "immediate"})
    ]
    assert client.get(f"/api/v1/deployment-sets/{set_id}", headers=roles["editor"]).json()["generation"] == 1


@pytest.mark.parametrize(
    ("if_match", "status", "code"),
    [(None, 428, "precondition_required"), ('W/"0"', 400, "if_match_invalid"), ('"3"', 412, "generation_conflict")],
)
def test_publish_preconditions(client: TestClient, roles: dict[str, dict[str, str]], if_match: str | None, status: int, code: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    headers = dict(roles["publisher"]) if if_match is None else {**roles["publisher"], "If-Match": if_match}
    response = client.post(f"/api/v1/deployment-sets/{set_id}/publish", json={"draft_version": version}, headers=headers)
    assert (response.status_code, response.json()["code"]) == (status, code)
    if status == 412:
        assert response.headers["ETag"] == '"0"'


def test_the_reviewed_draft_version_must_be_current(client: TestClient, roles: dict[str, dict[str, str]]) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    response = publish(client, roles["publisher"], set_id, 0, version - 1)
    assert (response.status_code, response.json()["code"]) == (412, "version_conflict")
    bad_body = client.post(f"/api/v1/deployment-sets/{set_id}/publish", json={}, headers={**roles["publisher"], "If-Match": '"0"'})
    assert (bad_body.status_code, bad_body.json()["errors"][0]["pointer"]) == (422, "/draft_version")


def test_an_empty_draft_cannot_be_published(client: TestClient, roles: dict[str, dict[str, str]]) -> None:
    set_id = create_set(client, roles["admin"])
    response = publish(client, roles["publisher"], set_id, 0, 0)
    assert (response.status_code, response.json()["code"]) == (409, "draft_empty")


def test_an_edit_after_validation_needs_a_new_validation(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    edited = put_draft(client, roles["editor"], set_id, variant(2), version).json()["version"]
    response = publish(client, roles["publisher"], set_id, 0, edited)
    assert (response.status_code, response.json()["code"]) == (409, "not_validated")
    restored = put_draft(client, roles["editor"], set_id, variant(1), edited).json()["version"]
    assert publish(client, roles["publisher"], set_id, 0, restored).status_code == 201  # no new validation needed
    assert rows(database, "SELECT result FROM audit_log WHERE action = 'revision.publish' ORDER BY id") == [("conflict",), ("ok",)]


def test_an_invalid_draft_cannot_be_published(client: TestClient, roles: dict[str, dict[str, str]]) -> None:
    set_id = create_set(client, roles["admin"])
    broken = variant(1)
    broken["spec"]["routes"][0]["matches"][0]["path"]["value"] = "/api?x"
    version = put_draft(client, roles["editor"], set_id, broken, 0).json()["version"]
    assert validate(client, roles["editor"], set_id).json()["valid"] is False
    response = publish(client, roles["publisher"], set_id, 0, version)
    assert (response.status_code, response.json()["code"]) == (409, "not_validated")


def version_wrapper(tmp_path: Path, gatewayd_bin: Path, version: str) -> Path:
    """A gatewayd that reports another version but checks with the real binary."""
    script = tmp_path / "gatewayd-other-version"
    script.write_text(f'#!/bin/sh\nif [ "$1" = "--version" ]; then echo "{version}"; exit 0; fi\nexec "{gatewayd_bin}" "$@"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_a_validation_counts_only_for_the_gatewayd_version_that_ran_it(
    make_client: Callable[..., TestClient], make_settings: Callable[..., Any], roles: dict[str, dict[str, str]],
    gatewayd_bin: Path, tmp_path: Path, database: str,
) -> None:
    old = make_client()
    set_id = create_set(old, roles["admin"])
    version = ready_draft(old, roles, set_id, variant(1), 0)
    upgraded = make_client(settings=make_settings(gatewayd=version_wrapper(tmp_path, gatewayd_bin, "gatewayd 9.9.9-test")))
    assert upgraded.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=roles["editor"]).json()["validation"] is None
    response = publish(upgraded, roles["publisher"], set_id, 0, version)
    assert (response.status_code, response.json()["code"]) == (409, "not_validated")
    assert validate(upgraded, roles["editor"], set_id).json()["valid"] is True
    assert publish(upgraded, roles["publisher"], set_id, 0, version).status_code == 201
    versions = sorted(r[0] for r in rows(database, "SELECT gatewayd_version FROM validations"))
    assert versions[1] == "gatewayd 9.9.9-test" and versions[0].startswith("gatewayd ")


def test_publishing_identical_content_again_is_no_changes(client: TestClient, roles: dict[str, dict[str, str]]) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    assert publish(client, roles["publisher"], set_id, 0, version).status_code == 201
    again = publish(client, roles["publisher"], set_id, 1, version)
    assert (again.status_code, again.json()["code"]) == (409, "no_changes")


def test_generations_rise_by_one_and_revisions_page(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = 0
    for n in range(1, 6):
        version = ready_draft(client, roles, set_id, variant(n), version)
        response = publish(client, roles["publisher"], set_id, n - 1, version)
        assert response.json()["generation"] == n
    assert rows(database, "SELECT generation FROM revisions ORDER BY generation") == [(n,) for n in range(1, 6)]
    assert rows(database, "SELECT count(*) FROM outbox") == [(5,)]
    viewer = roles["editor"]
    url = f"/api/v1/deployment-sets/{set_id}/revisions"
    first = client.get(url, params={"limit": 2}, headers=viewer)
    assert first.headers["ETag"] == '"5"'
    assert [r["generation"] for r in first.json()["items"]] == [5, 4] and first.json()["next_before"] == 4
    assert "document" not in first.json()["items"][0]
    second = client.get(url, params={"limit": 2, "before": 4}, headers=viewer).json()
    assert [r["generation"] for r in second["items"]] == [3, 2]
    last = client.get(url, params={"limit": 2, "before": 2}, headers=viewer).json()
    assert [r["generation"] for r in last["items"]] == [1] and last["next_before"] is None
    missing = client.get(f"{url}/9", headers=viewer)
    assert (missing.status_code, missing.json()["code"]) == (404, "revision_not_found")
    assert client.get(url, params={"limit": 201}, headers=viewer).status_code == 422


def test_a_draft_write_neither_validates_nor_invalidates(client: TestClient, roles: dict[str, dict[str, str]]) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    document = copy.deepcopy(variant(1))
    same = put_draft(client, roles["editor"], set_id, document, version).json()["version"]
    assert publish(client, roles["publisher"], set_id, 0, same).status_code == 201


# --- beyond the brief: request rules -------------------------------------------------------------


def test_publish_body_and_header_rules(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    url = f"/api/v1/deployment-sets/{set_id}/publish"
    twice = client.post(url, json={"draft_version": version}, headers=[*roles["publisher"].items(), ("If-Match", '"0"'), ("If-Match", '"0"')])
    assert (twice.status_code, twice.json()["code"]) == (400, "if_match_invalid")
    for body in ({"draft_version": -1}, {"draft_version": version, "extra": 1}, {"draft_version": str(version)},
                 {"draft_version": float(version)}, {"draft_version": True}, {"draft_version": None}):
        response = client.post(url, json=body, headers={**roles["publisher"], "If-Match": '"0"'})
        assert (response.status_code, response.json()["code"]) == (422, "request_invalid"), body
    form = client.post(url, content=b"draft_version=1", headers={**roles["publisher"], "If-Match": '"0"', "Content-Type": "text/plain"})
    assert form.status_code == 415
    # 400, 415 and 422 are not audited; the precondition is read before the body.
    no_header = client.post(url, content=b"not json", headers={**roles["publisher"], "Content-Type": "application/json"})
    assert (no_header.status_code, no_header.json()["code"]) == (428, "precondition_required")
    assert rows(database, "SELECT result, details FROM audit_log WHERE action = 'revision.publish'") == [
        ("conflict", {"problem_code": "precondition_required"})
    ]
    assert rows(database, "SELECT count(*) FROM revisions") == [(0,)]


def test_refusals_are_audited_with_their_code(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    sha = sha256_hex(canonical_bytes(variant(1)))
    assert publish(client, roles["publisher"], set_id, 3, version).status_code == 412
    assert publish(client, roles["publisher"], set_id, 0, version + 1).status_code == 412
    assert publish(client, roles["publisher"], set_id, 0, version).status_code == 201
    assert publish(client, roles["publisher"], set_id, 1, version).status_code == 409
    [(rollout_id,)] = rows(database, "SELECT id::text FROM rollouts")
    assert rows(database, "SELECT result, details FROM audit_log WHERE action = 'revision.publish' ORDER BY id") == [
        ("conflict", {"draft_version": version, "problem_code": "generation_conflict"}),
        ("conflict", {"draft_version": version + 1, "problem_code": "version_conflict"}),
        ("ok", {"draft_version": version, "content_sha256": sha, "generation": 1, "rollout_id": rollout_id, "rollout_mode": "immediate"}),
        ("conflict", {"draft_version": version, "content_sha256": sha, "problem_code": "no_changes"}),
    ]


def test_revision_numbers_past_bigint_are_422_not_500(client: TestClient, roles: dict[str, dict[str, str]]) -> None:
    set_id = create_set(client, roles["admin"])
    url = f"/api/v1/deployment-sets/{set_id}/revisions"
    viewer = roles["editor"]
    assert client.get(f"{url}/{BIGINT_MAX}", headers=viewer).json()["code"] == "revision_not_found"
    for path, params in ((f"{url}/{BIGINT_MAX + 1}", {}), (f"{url}/0", {}), (url, {"before": BIGINT_MAX + 1}), (url, {"before": 0}), (url, {"limit": 0})):
        response = client.get(path, params=params, headers=viewer)
        assert (response.status_code, response.json()["code"]) == (422, "request_invalid"), (path, params)
    empty = client.get(url, headers=viewer)
    assert (empty.json(), empty.headers["ETag"]) == ({"items": [], "next_before": None}, '"0"')


def test_a_revision_is_the_exact_published_bytes(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    body = publish(client, roles["publisher"], set_id, 0, version).json()
    assert set(body) == {"set_id", "generation", "content_sha256", "draft_version", "published_by", "published_at", "kind", "rollback_of",
                         "max_stale_seconds", "rollout"}
    assert body["published_at"].endswith("Z")
    [(document, sha)] = rows(database, "SELECT document, content_sha256 FROM revisions")
    assert sha.hex() == body["content_sha256"] == sha256_hex(document)
    assert document == rows(database, "SELECT document FROM drafts")[0][0]


# --- beyond the brief: concurrency ---------------------------------------------------------------


def racing_publishes(app: FastAPI, headers: dict[str, str], set_id: str, generation: int, version: int, count: int) -> list[httpx2.Response]:
    async def scenario(http: httpx2.AsyncClient) -> list[httpx2.Response]:
        url = f"/api/v1/deployment-sets/{set_id}/publish"
        return list(await asyncio.gather(*(
            http.post(url, json={"draft_version": version}, headers={**headers, "If-Match": f'"{generation}"'}) for _ in range(count)
        )))

    return asyncio.run(run_app(app, scenario))


def test_racing_publishes_have_one_winner_and_no_gap(
    client: TestClient, make_app: Callable[..., FastAPI], roles: dict[str, dict[str, str]], database: str
) -> None:
    set_id = create_set(client, roles["admin"])
    version = 0
    for n in range(1, 5):
        version = ready_draft(client, roles, set_id, variant(n), version)
        responses = racing_publishes(make_app(), roles["publisher"], set_id, n - 1, version, 8)
        assert sorted(r.status_code for r in responses) == [201] + [412] * 7
        assert {r.json()["code"] for r in responses if r.status_code == 412} == {"generation_conflict"}
        assert {r.headers["ETag"] for r in responses} == {f'"{n}"'}
    assert rows(database, "SELECT generation FROM revisions ORDER BY generation") == [(n,) for n in range(1, 5)]
    assert rows(database, "SELECT generation FROM outbox ORDER BY id") == [(n,) for n in range(1, 5)]
    assert rows(database, "SELECT result, count(*) FROM audit_log WHERE action = 'revision.publish' GROUP BY result ORDER BY result") == [
        ("conflict", 28), ("ok", 4)
    ]


@pytest.mark.parametrize("isolation", ["repeatable read", "serializable"])
def test_racing_publishes_hold_when_the_server_default_is_stricter(
    client: TestClient, make_app: Callable[..., FastAPI], roles: dict[str, dict[str, str]], database: str, isolation: str
) -> None:
    """Publish sets READ COMMITTED itself: under a snapshot taken before the lock was granted, the
    losers would read generation 0 and fail on the primary key (500) instead of 412."""
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    with psycopg.connect(database, autocommit=True) as conn:
        name = conn.execute("SELECT current_database()").fetchone()
        assert name is not None
        conn.execute(psycopg.sql.SQL("ALTER DATABASE {} SET default_transaction_isolation = {}").format(
            psycopg.sql.Identifier(name[0]), psycopg.sql.Literal(isolation)))
    responses = racing_publishes(make_app(), roles["publisher"], set_id, 0, version, 6)
    assert sorted(r.status_code for r in responses) == [201] + [412] * 5
    assert rows(database, "SELECT generation FROM revisions") == [(1,)]


@pytest.mark.parametrize("publishers", [2, 20])
def test_simultaneous_publishes_give_one_201(
    client: TestClient, make_app: Callable[..., FastAPI], roles: dict[str, dict[str, str]], database: str, publishers: int
) -> None:
    """Spec §11: two, and twenty (twice the pool size), publishers with the same If-Match."""
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    responses = racing_publishes(make_app(), roles["publisher"], set_id, 0, version, publishers)
    assert sorted(r.status_code for r in responses) == [201] + [412] * (publishers - 1)
    assert {r.json()["code"] for r in responses if r.status_code == 412} <= {"generation_conflict"}
    assert rows(database, "SELECT (SELECT count(*) FROM revisions), (SELECT count(*) FROM outbox)") == [(1, 1)]
    assert rows(database, "SELECT result, count(*) FROM audit_log WHERE action = 'revision.publish' GROUP BY result ORDER BY result") == [
        ("conflict", publishers - 1), ("ok", 1)
    ]


def test_counts_stay_equal_after_a_stress_run_with_crashes(
    client: TestClient, make_app: Callable[..., FastAPI], roles: dict[str, dict[str, str]], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sets, rounds of 10 racing publishers per set, and every third publish that reaches the
    end of its transaction crashing before COMMIT. Whatever wins or crashes, every committed
    revision has exactly one outbox row and one `ok` audit row, and nothing else has either."""
    sets = [create_set(client, roles["admin"], name) for name in ("payments", "orders")]
    calls = itertools.count(1)

    async def every_third_crashes(conn: Any, set_id: Any, generation: int) -> None:
        if next(calls) % 3 == 0:
            raise RuntimeError("injected-stress-crash")

    monkeypatch.setattr(publish_module, "before_commit", every_third_crashes)
    versions, generations = dict.fromkeys(sets, 0), dict.fromkeys(sets, 0)
    statuses: list[int] = []
    for round_ in range(1, 16):
        pending = [s for s in sets if generations[s] < 5]
        if not pending:
            break
        for index, set_id in enumerate(pending):
            versions[set_id] = ready_draft(client, roles, set_id, variant(round_ * 10 + index), versions[set_id])

        async def scenario(http: httpx2.AsyncClient) -> list[tuple[str, httpx2.Response]]:
            requests = [
                (s, http.post(f"/api/v1/deployment-sets/{s}/publish", json={"draft_version": versions[s]},
                              headers={**roles["publisher"], "If-Match": f'"{generations[s]}"'}))
                for s in pending for _ in range(10)
            ]
            responses = await asyncio.gather(*(request for _, request in requests))
            return [(s, r) for (s, _), r in zip(requests, responses, strict=True)]

        results = asyncio.run(run_app(make_app(), scenario))
        for set_id in pending:
            mine = [r for s, r in results if s == set_id]
            assert {r.status_code for r in mine} <= {201, 412, 500}
            assert {r.json()["code"] for r in mine if r.status_code != 201} <= {"generation_conflict", "internal"}
            won = [r for r in mine if r.status_code == 201]
            assert len(won) <= 1
            if won:
                assert won[0].json()["generation"] == generations[set_id] + 1
                generations[set_id] += 1
        statuses += [r.status_code for _, r in results]
    assert generations == dict.fromkeys(sets, 5)
    assert statuses.count(201) == 10 and statuses.count(500) >= 1

    committed = sorted((str(s), g) for s in sets for g in range(1, 6))
    assert sorted(rows(database, "SELECT set_id::text, generation FROM revisions")) == committed
    assert sorted(rows(database, "SELECT set_id::text, generation FROM outbox WHERE delivered_at IS NULL")) == committed
    assert sorted(rows(database, """SELECT set_id::text, (details->>'generation')::bigint FROM audit_log
                                    WHERE action = 'revision.publish' AND result = 'ok'""")) == committed
    assert rows(database, """SELECT count(*) FROM audit_log WHERE action = 'revision.publish' AND result = 'error'
                             AND details->>'problem_code' = 'internal' AND NOT details ? 'generation'""") == [(statuses.count(500),)]


def paused_publish(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Makes the next publish wait inside its transaction (after the inserts, before COMMIT)."""
    inside, release = asyncio.Event(), asyncio.Event()

    async def pause(conn: Any, set_id: Any, generation: int) -> None:
        inside.set()
        await asyncio.wait_for(release.wait(), 10)

    monkeypatch.setattr(publish_module, "before_commit", pause)
    return inside, release


def test_a_draft_write_during_a_publish_does_not_change_what_is_published(
    client: TestClient, make_app: Callable[..., FastAPI], roles: dict[str, dict[str, str]], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)

    async def scenario(http: httpx2.AsyncClient) -> tuple[httpx2.Response, httpx2.Response]:
        inside, release = paused_publish(monkeypatch)
        published = asyncio.ensure_future(http.post(
            f"/api/v1/deployment-sets/{set_id}/publish", json={"draft_version": version}, headers={**roles["publisher"], "If-Match": '"0"'}
        ))
        await asyncio.wait_for(inside.wait(), 10)
        edit = asyncio.ensure_future(http.put(
            f"/api/v1/deployment-sets/{set_id}/draft", json={"document": variant(2)}, headers={**roles["editor"], "If-Match": f'"{version}"'}
        ))
        await asyncio.sleep(0.3)
        release.set()
        return await published, await edit

    published, edit = asyncio.run(run_app(make_app(), scenario))
    assert published.status_code == 201 and edit.status_code == 200
    assert (published.json()["draft_version"], edit.json()["version"]) == (version, version + 1)
    assert rows(database, "SELECT document FROM revisions") == [(canonical_bytes(variant(1)),)]
    # The publisher reviewed version 1; the edit made version 2, which needs its own publish.
    stale = publish(client, roles["publisher"], set_id, 1, version)
    assert (stale.status_code, stale.json()["code"]) == (412, "version_conflict")


def test_a_publish_during_a_validation_counts_only_stored_results(
    make_client: Callable[..., TestClient], make_app: Callable[..., FastAPI], fake_gatewayd: Callable[[str], Path],
    roles: dict[str, dict[str, str]], database: str, tmp_path: Path,
) -> None:
    started, finish = tmp_path / "started", tmp_path / "finish"
    runner = GatewaydRunner(fake_gatewayd(
        f"open({str(started)!r}, 'w').close()\n"
        f"deadline = time.time() + 4\nwhile not os.path.exists({str(finish)!r}) and time.time() < deadline:\n    time.sleep(0.02)\n"
        "print(json.dumps({'valid': True}))"
    ))
    setup = make_client(runner=runner)
    set_id = create_set(setup, roles["admin"])
    version = put_draft(setup, roles["editor"], set_id, variant(1), 0).json()["version"]

    async def scenario(http: httpx2.AsyncClient) -> tuple[httpx2.Response, httpx2.Response, httpx2.Response]:
        checking = asyncio.ensure_future(http.post(f"/api/v1/deployment-sets/{set_id}/draft/validate", headers=roles["editor"]))
        while not started.exists():
            await asyncio.sleep(0.02)
        url = f"/api/v1/deployment-sets/{set_id}/publish"
        headers = {**roles["publisher"], "If-Match": '"0"'}
        early = await http.post(url, json={"draft_version": version}, headers=headers)
        finish.touch()
        checked = await checking
        return early, checked, await http.post(url, json={"draft_version": version}, headers=headers)

    early, checked, late = asyncio.run(run_app(make_app(runner=runner), scenario))
    assert (early.status_code, early.json()["code"]) == (409, "not_validated")
    assert checked.json()["valid"] is True
    assert late.status_code == 201


def hold_the_set_row(dsn: str, set_id: str, strength: str = "NO KEY UPDATE") -> psycopg.Connection:
    """Another transaction holding the set row; by default the lock a publish takes."""
    query = {
        "NO KEY UPDATE": "SELECT id FROM deployment_sets WHERE id = %s FOR NO KEY UPDATE",
        "UPDATE": "SELECT id FROM deployment_sets WHERE id = %s FOR UPDATE",
    }[strength]
    conn = psycopg.connect(dsn)
    conn.execute(query, (set_id,))
    return conn


def nothing_was_published(database: str) -> bool:
    counts = rows(database, """SELECT (SELECT count(*) FROM revisions), (SELECT count(*) FROM outbox),
                                      (SELECT count(*) FROM audit_log WHERE action = 'revision.publish' AND result = 'ok'),
                                      (SELECT count(*) FROM rollouts)""")
    return counts == [(0, 0, 0, 0)]


def test_a_set_locked_for_5_seconds_is_set_busy(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    holder = hold_the_set_row(database, set_id)  # as another publish would
    started = time.monotonic()
    try:
        # The 503's audit row takes FOR KEY SHARE on the set row (foreign key), which the held
        # FOR NO KEY UPDATE does not block, so the refusal is audited while the holder still holds.
        response = publish(client, roles["publisher"], set_id, 0, version)
    finally:
        holder.rollback()
        holder.close()
    assert 4.5 <= time.monotonic() - started < 9
    assert (response.status_code, response.json()["code"], response.headers["Retry-After"]) == (503, "set_busy", "1")
    assert nothing_was_published(database)
    assert rows(database, "SELECT result, details FROM audit_log WHERE action = 'revision.publish'") == [
        ("error", {"draft_version": version, "problem_code": "set_busy"})
    ]


def test_a_publish_whose_backend_dies_publishes_nothing(
    make_client: Callable[..., TestClient], roles: dict[str, dict[str, str]], database: str
) -> None:
    client = make_client(raise_server_exceptions=False)
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    holder = hold_the_set_row(database, set_id)
    result: dict[str, Any] = {}
    worker = threading.Thread(target=lambda: result.update(response=publish(client, roles["publisher"], set_id, 0, version)))
    worker.start()
    try:
        deadline = time.monotonic() + 10
        waiting: list[tuple[Any, ...]] = []
        while time.monotonic() < deadline and not waiting:
            waiting = rows(database, "SELECT pid FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'")
            time.sleep(0.05)
        assert waiting, "no publish waited for the set lock"
        rows(database, "SELECT pg_terminate_backend(%s)", (waiting[0][0],))
    finally:
        holder.rollback()
        holder.close()
    worker.join(30)
    response = result["response"]
    assert (response.status_code, response.json()["code"]) == (503, "database_unavailable")
    assert nothing_was_published(database)
    assert rows(database, "SELECT result, details->>'problem_code' FROM audit_log WHERE action = 'revision.publish'") == [
        ("error", "database_unavailable")
    ]
    assert publish(client, roles["publisher"], set_id, 0, version).status_code == 201


# --- locks and timeouts (spec §7, controller decisions 2026-12-14) ------------------------------


def lock_waiter_appears(dsn: str, query_like: str, timeout: float = 5.0) -> bool:
    """True once a backend of this database waits for a lock while running a matching query."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if rows(dsn, "SELECT 1 FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' AND query LIKE %s",
                (query_like,)):
            return True
        time.sleep(0.02)
    return False


def test_an_open_publish_holds_back_publishes_but_not_draft_writes_validations_or_audit_rows(
    client: TestClient, make_app: Callable[..., FastAPI], roles: dict[str, dict[str, str]], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Publish locks the set row FOR NO KEY UPDATE: a second publish waits for it, but the FOR KEY
    SHARE lock that every foreign-key check to the set takes (audit, validation rows) does not."""
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    base = f"/api/v1/deployment-sets/{set_id}"
    publisher = {**roles["publisher"], "If-Match": '"0"'}

    async def scenario(http: httpx2.AsyncClient) -> dict[str, Any]:
        inside, release = paused_publish(monkeypatch)
        first = asyncio.ensure_future(http.post(f"{base}/publish", json={"draft_version": version}, headers=publisher))
        await asyncio.wait_for(inside.wait(), 10)
        seen: dict[str, Any] = {}
        try:
            # Each of these writes an audit row (and the validation a validations row) on the set
            # while the first publish holds it; none may wait for that publish to commit.
            seen["edit"] = await asyncio.wait_for(http.put(
                f"{base}/draft", json={"document": variant(2)}, headers={**roles["editor"], "If-Match": f'"{version}"'}), 3)
            seen["checked"] = await asyncio.wait_for(http.post(f"{base}/draft/validate", headers=roles["editor"]), 5)
            seen["denied"] = await asyncio.wait_for(http.post(
                f"{base}/publish", json={"draft_version": version}, headers={**roles["editor"], "If-Match": '"0"'}), 3)
            second = asyncio.ensure_future(http.post(f"{base}/publish", json={"draft_version": version}, headers=publisher))
            seen["second_waits"] = await asyncio.to_thread(lock_waiter_appears, database, "%FOR NO KEY UPDATE%")
            seen["both_open"] = not first.done() and not second.done()
        finally:
            release.set()
        seen["first"], seen["second"] = await first, await second
        return seen

    seen = asyncio.run(run_app(make_app(), scenario))
    assert (seen["edit"].status_code, seen["edit"].json()["version"]) == (200, version + 1)
    assert (seen["checked"].status_code, seen["checked"].json()["valid"]) == (200, True)
    assert seen["denied"].status_code == 403
    assert seen["second_waits"] and seen["both_open"]
    assert (seen["first"].status_code, seen["first"].json()["draft_version"]) == (201, version)
    assert (seen["second"].status_code, seen["second"].json()["code"]) == (412, "generation_conflict")
    assert rows(database, "SELECT action, result, count(*) FROM audit_log GROUP BY action, result ORDER BY action, result") == [
        ("deployment_set.create", "ok", 1), ("draft.update", "ok", 2), ("draft.validate", "ok", 2),
        ("revision.publish", "conflict", 1), ("revision.publish", "denied", 1), ("revision.publish", "ok", 1),
    ]


def test_a_statement_timeout_in_a_publish_is_503_database_timeout(
    client: TestClient, roles: dict[str, dict[str, str]], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)

    async def slow(conn: Any, set_id: Any, generation: int) -> None:
        await conn.execute("SET LOCAL statement_timeout = '100ms'")
        await conn.execute("SELECT pg_sleep(5)")

    monkeypatch.setattr(publish_module, "before_commit", slow)
    response = publish(client, roles["publisher"], set_id, 0, version)
    assert (response.status_code, response.json()["code"], response.headers["Retry-After"]) == (503, "database_timeout", "1")
    assert nothing_was_published(database)
    assert rows(database, "SELECT result, details->>'problem_code' FROM audit_log WHERE action = 'revision.publish'") == [
        ("error", "database_timeout")
    ]
    monkeypatch.undo()
    assert publish(client, roles["publisher"], set_id, 0, version).status_code == 201


def test_every_pool_connection_bounds_lock_waits_and_statements(database: str) -> None:
    async def scenario() -> Any:
        db = Database(database)
        await db.open()
        try:
            async with db.connection() as conn:
                cursor = await conn.execute(
                    "SELECT current_setting('lock_timeout') AS lock_timeout, current_setting('statement_timeout') AS statement_timeout"
                )
                return await cursor.fetchone()
        finally:
            await db.close()

    assert asyncio.run(scenario()) == {"lock_timeout": "5s", "statement_timeout": "10s"}


def slow_draft_updates(database: str) -> None:
    execute(database, "CREATE FUNCTION slow_draft() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN PERFORM pg_sleep(3); RETURN NEW; END $$")
    execute(database, "CREATE TRIGGER slow_draft BEFORE UPDATE ON drafts FOR EACH ROW EXECUTE FUNCTION slow_draft()")


def test_a_statement_timeout_in_any_request_is_503_database_timeout(
    make_client: Callable[..., TestClient], roles: dict[str, dict[str, str]], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pool_module, "STATEMENT_TIMEOUT", "200ms")
    client = make_client()
    set_id = create_set(client, roles["admin"])
    slow_draft_updates(database)
    started = time.monotonic()
    response = put_draft(client, roles["editor"], set_id, variant(1), 0)
    assert time.monotonic() - started < 2.5
    assert (response.status_code, response.json()["code"], response.headers["Retry-After"]) == (503, "database_timeout", "1")
    assert rows(database, "SELECT version FROM drafts") == [(0,)]
    assert rows(database, "SELECT result, details->>'problem_code' FROM audit_log WHERE action = 'draft.update'") == [
        ("error", "database_timeout")
    ]


def test_a_draft_write_that_cannot_lock_its_row_in_time_is_database_timeout(
    make_client: Callable[..., TestClient], roles: dict[str, dict[str, str]], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pool_module, "LOCK_TIMEOUT", "300ms")
    client = make_client()
    set_id = create_set(client, roles["admin"])
    holder = psycopg.connect(database)
    holder.execute("SELECT version FROM drafts WHERE set_id = %s FOR UPDATE", (set_id,))
    started = time.monotonic()
    try:
        response = put_draft(client, roles["editor"], set_id, variant(1), 0)
        elapsed = time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()
    assert elapsed < 2.5
    assert (response.status_code, response.json()["code"], response.headers["Retry-After"]) == (503, "database_timeout", "1")
    assert rows(database, "SELECT result, details->>'problem_code' FROM audit_log WHERE action = 'draft.update'") == [
        ("error", "database_timeout")
    ]
    assert put_draft(client, roles["editor"], set_id, variant(1), 0).status_code == 200


def test_a_write_behind_an_outside_lock_on_the_set_row_gives_up_after_the_lock_timeout(
    make_client: Callable[..., TestClient], roles: dict[str, dict[str, str]], database: str,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """C1 never takes FOR UPDATE on a set row, but an operator's session might. The draft's audit
    row (a foreign-key check) waits for it at most the lock timeout instead of forever."""
    monkeypatch.setattr(pool_module, "LOCK_TIMEOUT", "300ms")
    client = make_client()
    set_id = create_set(client, roles["admin"])
    capsys.readouterr()
    holder = hold_the_set_row(database, set_id, "UPDATE")
    started = time.monotonic()
    try:
        response = put_draft(client, roles["editor"], set_id, variant(1), 0)
        elapsed = time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()
    assert elapsed < 2.5
    assert (response.status_code, response.json()["code"], response.headers["Retry-After"]) == (503, "database_timeout", "1")
    assert rows(database, "SELECT version FROM drafts") == [(0,)]
    # The refusal's own audit row needs the same lock: it is given up as well, and that is logged.
    assert rows(database, "SELECT count(*) FROM audit_log WHERE action = 'draft.update'") == [(0,)]
    assert '"event":"audit_write_failed"' in capsys.readouterr().err


def test_lock_timeouts_outside_the_publish_set_lock_are_database_timeout_never_set_busy(
    make_client: Callable[..., TestClient], roles: dict[str, dict[str, str]], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`set_busy` is only the publish set-lock timeout: a lock wait anywhere else is `database_timeout`."""
    monkeypatch.setattr(pool_module, "LOCK_TIMEOUT", "300ms")
    client = make_client()
    admin = roles["admin"]
    # Set creation waits for an open transaction that inserted the same name (unique index).
    holder = psycopg.connect(database)
    holder.execute("INSERT INTO deployment_sets (name) VALUES ('ledger')")
    started = time.monotonic()
    try:
        created = client.post("/api/v1/deployment-sets", json={"name": "ledger"}, headers=admin)
    finally:
        holder.rollback()
        holder.close()
    assert time.monotonic() - started < 2.5
    assert (created.status_code, created.json()["code"], created.headers["Retry-After"]) == (503, "database_timeout", "1")
    assert rows(database, "SELECT count(*) FROM deployment_sets WHERE name = 'ledger'") == [(0,)]
    # A global role write waits for an open write of the same subject and scope (advisory lock).
    holder = psycopg.connect(database)
    holder.execute("SELECT pg_advisory_xact_lock(hashtextextended('bob' || '/' || '', 0))")
    try:
        assigned = client.put("/api/v1/role-assignments", json={"subject": "bob", "set_id": None, "role": "editor"}, headers=admin)
    finally:
        holder.rollback()
        holder.close()
    assert (assigned.status_code, assigned.json()["code"], assigned.headers["Retry-After"]) == (503, "database_timeout", "1")
    assert rows(database, "SELECT count(*) FROM role_assignments") == [(0,)]
    assert client.post("/api/v1/deployment-sets", json={"name": "ledger"}, headers=admin).status_code == 201


# --- beyond the brief: crash safety and NOTIFY ---------------------------------------------------


def test_a_failure_before_commit_leaves_no_revision_outbox_row_or_notification(
    make_client: Callable[..., TestClient], roles: dict[str, dict[str, str]], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(raise_server_exceptions=False)
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    sha = sha256_hex(canonical_bytes(variant(1)))
    seen_inside: list[tuple[Any, ...]] = []

    async def crash(conn: Any, set_id: Any, generation: int) -> None:
        cursor = await conn.execute("SELECT generation FROM outbox")
        seen_inside.extend(tuple(row.values()) for row in await cursor.fetchall())
        raise RuntimeError("injected-before-commit")

    listener = psycopg.connect(database, autocommit=True)
    try:
        listener.execute("LISTEN gateway_control_outbox")
        monkeypatch.setattr(publish_module, "before_commit", crash)
        response = publish(client, roles["publisher"], set_id, 0, version)
        assert (response.status_code, response.json()["code"]) == (500, "internal")
        assert "injected" not in response.text
        assert seen_inside == [(1,)]  # the outbox row was written in the transaction that rolled back
        assert [n.payload for n in listener.notifies(timeout=0.5)] == []
        assert nothing_was_published(database)
        # The error row does not claim a generation that was never committed.
        assert rows(database, "SELECT result, details FROM audit_log WHERE action = 'revision.publish'") == [
            ("error", {"draft_version": version, "content_sha256": sha, "problem_code": "internal"})
        ]
        monkeypatch.undo()
        assert publish(client, roles["publisher"], set_id, 0, version).status_code == 201
        assert [n.payload for n in listener.notifies(timeout=5, stop_after=1)] == [set_id]
    finally:
        listener.close()
    assert rows(database, "SELECT generation, delivered_at FROM outbox") == [(1, None)]


def test_the_outbox_keeps_its_rows(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    assert publish(client, roles["publisher"], set_id, 0, version).status_code == 201
    for statement in ("DELETE FROM outbox", "TRUNCATE outbox", "DELETE FROM revisions", "UPDATE revisions SET published_by = 'x'"):
        with pytest.raises(psycopg.errors.RestrictViolation):
            rows(database, statement)
    assert rows(database, "SELECT count(*) FROM outbox") == [(1,)]


# --- C3: every publish creates a rollout (C3 spec §4.2, §7.2) ------------------------------------


def publish_with(client: TestClient, headers: dict[str, str], set_id: str, generation: int, version: int, mode: str) -> httpx2.Response:
    return client.post(
        f"/api/v1/deployment-sets/{set_id}/publish",
        json={"draft_version": version, "rollout": {"mode": mode}},
        headers={**headers, "If-Match": f'"{generation}"'},
    )


def canaries(database: str, set_id: str, *node_ids: str) -> None:
    for node_id in node_ids:
        register_node(database, node_id, set_id)
    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = ANY(%s)", (list(node_ids),))


def rollout_rows(database: str) -> list[tuple[Any, ...]]:
    return rows(database, """SELECT target_generation, baseline_generation, mode, state, cohort, soak_seconds, created_by, promoted_by,
                                    promoted_at IS NOT NULL, ended_at IS NOT NULL, version FROM rollouts ORDER BY target_generation""")


def test_a_set_with_no_canary_node_rolls_out_at_once(
    client: TestClient, roles: dict[str, dict[str, str]], database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    set_id = create_set(client, roles["admin"])
    register_node(database, "edge-1", set_id)
    version = ready_draft(client, roles, set_id, variant(1), 0)
    response = publish(client, roles["publisher"], set_id, 0, version)
    assert response.status_code == 201, response.text
    body = response.json()
    [(rollout_id,)] = rows(database, "SELECT id::text FROM rollouts")
    assert body["rollout"] == {"id": rollout_id, "mode": "immediate", "state": "promoted", "cohort_size": 0, "soak_seconds": 300}
    assert (body["kind"], body["rollback_of"], body["max_stale_seconds"]) == ("publish", None, None)
    assert rollout_rows(database) == [(1, None, "immediate", "promoted", [], 300, "pub", "pub", True, True, 1)]
    [created] = [json.loads(line) for line in capsys.readouterr().err.splitlines() if '"rollout_created"' in line]
    assert {k: created[k] for k in ("set_id", "rollout_id", "mode", "state", "target_generation", "cohort_size")} == {
        "set_id": set_id, "rollout_id": rollout_id, "mode": "immediate", "state": "promoted", "target_generation": 1, "cohort_size": 0,
    }


def test_canary_nodes_open_a_canary_rollout_with_the_policy_soak_and_limit(
    client: TestClient, roles: dict[str, dict[str, str]], database: str
) -> None:
    set_id = create_set(client, roles["admin"])
    canaries(database, set_id, "edge-c")
    register_node(database, "edge-1", set_id)
    policy = client.put(f"/api/v1/deployment-sets/{set_id}/policy", json={"canary_soak_seconds": 5, "max_stale_seconds": 1800},
                        headers={**roles["admin"], "If-Match": '"0"'})
    assert policy.status_code == 200, policy.text
    version = ready_draft(client, roles, set_id, variant(1), 0)
    body = publish(client, roles["publisher"], set_id, 0, version).json()
    assert {k: body["rollout"][k] for k in ("mode", "state", "cohort_size", "soak_seconds")} == {
        "mode": "canary", "state": "canary", "cohort_size": 1, "soak_seconds": 5,
    }
    assert body["max_stale_seconds"] == 1800
    assert rollout_rows(database) == [(1, None, "canary", "canary", ["edge-c"], 5, "pub", None, False, False, 1)]
    listed = client.get(f"/api/v1/deployment-sets/{set_id}/revisions", headers=roles["editor"]).json()["items"]
    assert [(r["kind"], r["rollback_of"], r["max_stale_seconds"]) for r in listed] == [("publish", None, 1800)]
    one = client.get(f"/api/v1/deployment-sets/{set_id}/revisions/1", headers=roles["editor"]).json()
    assert (one["kind"], one["rollback_of"], one["max_stale_seconds"]) == ("publish", None, 1800)


def test_a_newer_publish_supersedes_the_open_rollout_and_keeps_its_cohort(
    client: TestClient, roles: dict[str, dict[str, str]], database: str
) -> None:
    set_id = create_set(client, roles["admin"])
    canaries(database, set_id, "edge-c")
    register_node(database, "edge-1", set_id)
    version = ready_draft(client, roles, set_id, variant(1), 0)
    first = publish(client, roles["publisher"], set_id, 0, version).json()["rollout"]
    # Unflagged during the open rollout: still in the next cohort, so it is never sent a lower revision.
    execute(database, "UPDATE node_identities SET canary = false WHERE node_id = 'edge-c'")
    version = ready_draft(client, roles, set_id, variant(2), version)
    second = publish(client, roles["publisher"], set_id, 1, version).json()["rollout"]
    assert (second["mode"], second["state"], second["cohort_size"]) == ("canary", "canary", 1)
    version = ready_draft(client, roles, set_id, variant(3), version)
    third = publish_with(client, roles["admin"], set_id, 2, version, "immediate").json()["rollout"]
    assert (third["mode"], third["state"]) == ("immediate", "promoted")
    canaries(database, set_id, "edge-d")
    version = ready_draft(client, roles, set_id, variant(4), version)
    fourth = publish(client, roles["publisher"], set_id, 3, version).json()["rollout"]
    assert (fourth["state"], fourth["cohort_size"]) == ("canary", 1)
    assert rows(database, "SELECT target_generation, baseline_generation, state, cohort, version, ended_at IS NOT NULL FROM rollouts ORDER BY 1") == [
        (1, None, "superseded", ["edge-c"], 2, True),
        (2, None, "superseded", ["edge-c"], 2, True),
        (3, None, "promoted", [], 1, True),
        (4, 3, "canary", ["edge-d"], 1, False),
    ]
    details = [d for (d,) in rows(database, "SELECT details FROM audit_log WHERE action = 'revision.publish' AND result = 'ok' ORDER BY id")]
    assert [d.get("superseded_rollout_id") for d in details] == [None, first["id"], second["id"], None]
    assert [d["rollout_id"] for d in details] == [first["id"], second["id"], third["id"], fourth["id"]]
    assert [d["rollout_mode"] for d in details] == ["canary", "canary", "immediate", "canary"]


def test_immediate_needs_admin(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    canaries(database, set_id, "edge-c")
    version = ready_draft(client, roles, set_id, variant(1), 0)
    denied = publish_with(client, roles["publisher"], set_id, 0, version, "immediate")
    assert (denied.status_code, denied.json()["code"], denied.json()["required_role"]) == (403, "forbidden", "admin")
    assert rows(database, "SELECT actor, role, result, details FROM audit_log WHERE action = 'revision.publish'") == [
        ("pub", "publisher", "denied", {"draft_version": version, "rollout_mode": "immediate", "problem_code": "forbidden"})
    ]
    assert nothing_was_published(database)
    explicit_canary = publish_with(client, roles["publisher"], set_id, 0, version, "canary")
    assert (explicit_canary.status_code, explicit_canary.json()["rollout"]["mode"]) == (201, "canary")
    version = ready_draft(client, roles, set_id, variant(2), version)
    allowed = publish_with(client, roles["admin"], set_id, 1, version, "immediate")
    assert (allowed.status_code, allowed.json()["rollout"]["mode"], allowed.json()["rollout"]["state"]) == (201, "immediate", "promoted")
    assert rows(database, "SELECT target_generation, state FROM rollouts ORDER BY 1") == [(1, "superseded"), (2, "promoted")]


@pytest.mark.parametrize(
    ("rollout", "pointer"),
    [({"mode": "fast"}, "/rollout/mode"), ({"mode": "canary", "percent": 10}, "/rollout/percent"), ("immediate", "/rollout")],
)
def test_the_rollout_option_is_strict(client: TestClient, roles: dict[str, dict[str, str]], rollout: Any, pointer: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = ready_draft(client, roles, set_id, variant(1), 0)
    response = client.post(f"/api/v1/deployment-sets/{set_id}/publish", json={"draft_version": version, "rollout": rollout},
                           headers={**roles["admin"], "If-Match": '"0"'})
    assert (response.status_code, response.json()["code"]) == (422, "request_invalid")
    assert [e["pointer"] for e in response.json()["errors"]] == [pointer]
