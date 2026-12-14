"""Drafts (spec §5.2, §7, §8): canonical bytes, If-Match, body rules and auditing."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID

import pytest
from conftest import create_set, example_document, execute, insert_set, put_draft, rows, run_app
from fastapi import Request
from fastapi.testclient import TestClient

from gateway_control.problems import Problem, if_match_of, parse_if_match
from gateway_control.store import validations as validations_store
from gateway_control.store.drafts import canonical_bytes
from gateway_control.store.pool import Database


@pytest.fixture
def setup(client: TestClient, token_for: Callable[..., dict[str, str]]) -> tuple[TestClient, str, dict[str, str]]:
    set_id = create_set(client, token_for("root", "gc-admins"))
    return client, set_id, token_for("ed", "gc-editors")


def test_canonical_bytes_are_compact_sorted_and_unescaped() -> None:
    assert canonical_bytes({"b": 1, "a": {"y": [1.5, None], "x": "café ☃"}}) == '{"a":{"x":"café ☃","y":[1.5,null]},"b":1}'.encode()
    with pytest.raises(ValueError):
        canonical_bytes({"x": float("nan")})


def test_a_new_set_has_an_empty_draft(setup: tuple[TestClient, str, dict[str, str]]) -> None:
    client, set_id, editor = setup
    response = client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=editor)
    assert response.headers["ETag"] == '"0"'
    body = response.json()
    assert {k: body[k] for k in ("set_id", "version", "document", "content_sha256", "updated_by", "validation")} == {
        "set_id": set_id, "version": 0, "document": None, "content_sha256": None, "updated_by": None, "validation": None,
    }


def test_put_stores_the_canonical_bytes(setup: tuple[TestClient, str, dict[str, str]], database: str) -> None:
    client, set_id, editor = setup
    document = example_document()
    response = put_draft(client, editor, set_id, document, 0)
    assert response.status_code == 200
    data = canonical_bytes(document)
    assert response.headers["ETag"] == '"1"'
    assert {k: response.json()[k] for k in ("version", "content_sha256", "updated_by")} == {
        "version": 1, "content_sha256": hashlib.sha256(data).hexdigest(), "updated_by": "ed",
    }
    assert rows(database, "SELECT document FROM drafts WHERE set_id = %s", (set_id,)) == [(data,)]
    got = client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=editor).json()
    assert got["document"] == document and got["version"] == 1 and got["validation"] is None


@pytest.mark.parametrize(
    ("if_match", "status", "code"),
    [
        (None, 428, "precondition_required"),
        ('W/"0"', 400, "if_match_invalid"),
        ("*", 400, "if_match_invalid"),
        ('"0", "1"', 400, "if_match_invalid"),
        ('"abc"', 400, "if_match_invalid"),
        ("0", 400, "if_match_invalid"),
        ('"01"', 400, "if_match_invalid"),
        ('"7"', 412, "version_conflict"),
    ],
)
def test_put_preconditions(setup: tuple[TestClient, str, dict[str, str]], database: str, if_match: str | None, status: int, code: str) -> None:
    client, set_id, editor = setup
    headers = dict(editor) if if_match is None else {**editor, "If-Match": if_match}
    response = client.put(f"/api/v1/deployment-sets/{set_id}/draft", json={"document": {}}, headers=headers)
    assert (response.status_code, response.json()["code"]) == (status, code)
    if status == 412:
        assert response.headers["ETag"] == '"0"'
    audited = rows(database, "SELECT result, details->>'problem_code' FROM audit_log WHERE action = 'draft.update'")
    assert audited == ([] if status == 400 else [("conflict", code)])


def test_a_stale_version_loses(setup: tuple[TestClient, str, dict[str, str]]) -> None:
    client, set_id, editor = setup
    assert put_draft(client, editor, set_id, {"a": 1}, 0).status_code == 200
    stale = put_draft(client, editor, set_id, {"a": 2}, 0)
    assert (stale.status_code, stale.json()["code"], stale.headers["ETag"]) == (412, "version_conflict", '"1"')
    assert put_draft(client, editor, set_id, {"a": 2}, 1).json()["version"] == 2


def test_body_rules(setup: tuple[TestClient, str, dict[str, str]]) -> None:
    client, set_id, editor = setup
    url = f"/api/v1/deployment-sets/{set_id}/draft"
    headers = {**editor, "If-Match": '"0"'}
    plain = client.put(url, content=b'{"document": {}}', headers={**headers, "Content-Type": "text/plain"})
    assert (plain.status_code, plain.json()["code"]) == (415, "unsupported_media_type")
    extra = client.put(url, json={"document": {}, "comment": "x"}, headers=headers)
    assert (extra.status_code, extra.json()["code"], extra.json()["errors"][0]["pointer"]) == (422, "request_invalid", "/comment")
    not_object = client.put(url, json={"document": [1, 2]}, headers=headers)
    assert (not_object.status_code, not_object.json()["errors"][0]["pointer"]) == (422, "/document")
    broken = client.put(url, content=b'{"document": ', headers={**headers, "Content-Type": "application/json"})
    assert broken.status_code == 422
    infinite = client.put(url, content=b'{"document": {"x": 1e400}}', headers={**headers, "Content-Type": "application/json"})
    assert infinite.status_code == 422


def test_a_streamed_body_is_cut_at_4_mib(setup: tuple[TestClient, str, dict[str, str]]) -> None:
    client, set_id, editor = setup

    def chunks() -> Iterator[bytes]:
        yield b'{"document": {"pad": "'
        for _ in range(5):
            yield b"x" * (1024 * 1024)
        yield b'"}}'

    response = client.put(f"/api/v1/deployment-sets/{set_id}/draft", content=chunks(),
                          headers={**editor, "If-Match": '"0"', "Content-Type": "application/json"})
    assert (response.status_code, response.json()["code"]) == (413, "payload_too_large")


def test_a_document_whose_canonical_form_passes_4_mib_is_413(setup: tuple[TestClient, str, dict[str, str]]) -> None:
    client, set_id, editor = setup
    # "1e5" (3 bytes) is stored as "100000.0" (8 bytes): a body under 4 MiB grows past it.
    body = b'{"document": {"n": [' + b",".join([b"1e5"] * 1_000_000) + b"]}}"
    assert len(body) < 4_194_304
    response = client.put(f"/api/v1/deployment-sets/{set_id}/draft", content=body,
                          headers={**editor, "If-Match": '"0"', "Content-Type": "application/json"})
    assert (response.status_code, response.json()["code"]) == (413, "document_too_large")


def test_editing_needs_the_editor_role(client: TestClient, database: str, token_for: Callable[..., dict[str, str]]) -> None:
    set_id = create_set(client, token_for("root", "gc-admins"))
    viewer = token_for("vic", "pay-viewers")
    assert client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=viewer).status_code == 403
    denied = put_draft(client, viewer, set_id, {"a": 1}, 0)
    assert (denied.status_code, denied.json()["required_role"]) == (403, "editor")
    assert put_draft(client, token_for("ed", "pay-editors"), set_id, {"a": 1}, 0).status_code == 200
    audited = rows(database, "SELECT actor, role, result FROM audit_log WHERE action = 'draft.update' ORDER BY id")
    assert audited == [("vic", "viewer", "denied"), ("ed", "editor", "ok")]


def test_the_update_audit_row_has_no_document(setup: tuple[TestClient, str, dict[str, str]], database: str) -> None:
    client, set_id, editor = setup
    document: dict[str, Any] = {"marker": "draft-body-marker"}
    put_draft(client, editor, set_id, document, 0)
    [(details,)] = rows(database, "SELECT details FROM audit_log WHERE action = 'draft.update'")
    assert details == {"draft_version": 1, "content_sha256": hashlib.sha256(canonical_bytes(document)).hexdigest()}
    assert "draft-body-marker" not in json.dumps(details)


# --- beyond the brief ------------------------------------------------------------------------------

JSON = {"Content-Type": "application/json"}


@pytest.mark.parametrize(
    "body",
    [
        b'{"document": {"x": NaN}}',
        b'{"document": {"x": Infinity}}',
        b'{"document": {"x": -1e999}}',
        b'{"document": {"x": "a\\ud800b"}}',
        b'{"document": {"\\udfff": 1}}',
        b'{"document": {"x": ' + b"9" * 5000 + b"}}",
    ],
    ids=["nan", "infinity", "overflow", "lone-surrogate", "surrogate-key", "huge-int"],
)
def test_documents_that_cannot_be_stored_are_422(setup: tuple[TestClient, str, dict[str, str]], database: str, body: bytes) -> None:
    client, set_id, editor = setup
    response = client.put(f"/api/v1/deployment-sets/{set_id}/draft", content=body, headers={**editor, **JSON, "If-Match": '"0"'})
    assert (response.status_code, response.json()["code"]) == (422, "request_invalid")
    assert rows(database, "SELECT version, document FROM drafts WHERE set_id = %s", (set_id,)) == [(0, None)]
    assert rows(database, "SELECT count(*) FROM audit_log WHERE action = 'draft.update'") == [(0,)]


def test_nul_and_unicode_in_a_document_round_trip(setup: tuple[TestClient, str, dict[str, str]]) -> None:
    client, set_id, editor = setup
    document = {"k\x00": "a\x00b\x1f\x7f", "emoji": "\U0001f600", "n": [1, 1.0, 1e5, 10**30, -0.0, True, None], "e": {}}
    assert put_draft(client, editor, set_id, document, 0).status_code == 200
    got = client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=editor).json()
    assert got["document"] == document


def test_the_same_document_always_has_the_same_hash(setup: tuple[TestClient, str, dict[str, str]]) -> None:
    client, set_id, editor = setup
    first = put_draft(client, editor, set_id, {"b": 1, "a": [1, 2]}, 0).json()["content_sha256"]
    reordered = client.put(
        f"/api/v1/deployment-sets/{set_id}/draft", content=b'{ "document" : {"a" : [1,\n2], "b":1 } }',
        headers={**editor, **JSON, "If-Match": '"1"'},
    ).json()["content_sha256"]
    assert first == reordered


def test_repeated_if_match_headers_are_a_list(setup: tuple[TestClient, str, dict[str, str]]) -> None:
    client, set_id, editor = setup
    headers = [*editor.items(), ("If-Match", '"0"'), ("If-Match", '"0"')]
    response = client.put(f"/api/v1/deployment-sets/{set_id}/draft", json={"document": {}}, headers=headers)
    assert (response.status_code, response.json()["code"]) == (400, "if_match_invalid")


@pytest.mark.parametrize("value", ['"1' + "0" * 18 + '"', '""', '" 1"', '"+1"', '"-1"', '"1.0"', '"1"x', "'1'"])
def test_other_malformed_if_match_values(setup: tuple[TestClient, str, dict[str, str]], value: str) -> None:
    client, set_id, editor = setup
    response = client.put(f"/api/v1/deployment-sets/{set_id}/draft", json={"document": {}}, headers={**editor, "If-Match": value})
    assert (response.status_code, response.json()["code"]) == (400, "if_match_invalid")


def test_the_precondition_is_checked_before_the_body(setup: tuple[TestClient, str, dict[str, str]]) -> None:
    client, set_id, editor = setup
    response = client.put(f"/api/v1/deployment-sets/{set_id}/draft", content=b"not json", headers={**editor, **JSON})
    assert (response.status_code, response.json()["code"]) == (428, "precondition_required")


def test_a_denied_update_without_a_precondition_is_403_and_audited(client: TestClient, database: str, token_for: Callable[..., dict[str, str]]) -> None:
    set_id = create_set(client, token_for("root", "gc-admins"))
    response = client.put(f"/api/v1/deployment-sets/{set_id}/draft", content=b"x", headers={**token_for("vic", "gc-viewers"), **JSON})
    assert response.status_code == 403
    assert rows(database, "SELECT actor, result FROM audit_log WHERE action = 'draft.update'") == [("vic", "denied")]


def test_unknown_sets_and_anonymous_callers(client: TestClient, token_for: Callable[..., dict[str, str]]) -> None:
    missing = "00000000-0000-4000-8000-000000000000"
    for method in ("get", "put"):
        unknown = client.request(method, f"/api/v1/deployment-sets/{missing}/draft", headers=token_for("ed", "gc-editors"))
        assert (unknown.status_code, unknown.json()["code"]) == (404, "deployment_set_not_found")
    set_id = create_set(client, token_for("root", "gc-admins"))
    assert client.get(f"/api/v1/deployment-sets/{set_id}/draft").status_code == 401
    assert client.put(f"/api/v1/deployment-sets/{set_id}/draft", json={"document": {}}, headers={"If-Match": '"0"'}).status_code == 401


def test_the_draft_shows_the_validation_of_its_current_bytes_only(
    setup: tuple[TestClient, str, dict[str, str]], database: str
) -> None:
    client, set_id, editor = setup
    version = client.app.state.services.gatewayd_version  # type: ignore[attr-defined]
    document = {"a": 1}
    sha = hashlib.sha256(canonical_bytes(document))
    put_draft(client, editor, set_id, document, 0)
    insert = "INSERT INTO validations (set_id, content_sha256, gatewayd_version, valid, errors) VALUES (%s, %s, %s, %s, %s::jsonb)"
    execute(database, insert, (set_id, sha.digest(), "gatewayd other", True, "[]"))
    assert client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=editor).json()["validation"] is None
    execute(database, insert, (set_id, sha.digest(), version, False, '[{"code": "x"}]'))
    shown = client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=editor).json()["validation"]
    assert {k: shown[k] for k in ("valid", "validation_scope", "errors")} == {"valid": False, "validation_scope": "static", "errors": [{"code": "x"}]}
    put_draft(client, editor, set_id, {"a": 2}, 1)
    assert client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=editor).json()["validation"] is None


def test_validations_store_upsert_and_get(database: str) -> None:
    set_id = insert_set(database, "payments")

    async def scenario() -> None:
        db = Database(database)
        await db.open()
        try:
            sha = hashlib.sha256(b"x").digest()
            async with db.connection() as conn, conn.transaction():
                assert await validations_store.get(conn, UUID(set_id), sha, "gatewayd 1") is None
                first = await validations_store.upsert(conn, UUID(set_id), sha, "gatewayd 1", False, [{"code": "a"}])
                second = await validations_store.upsert(conn, UUID(set_id), sha, "gatewayd 1", True, [])
                assert (first.valid, second.valid, second.errors) == (False, True, [])
                assert await validations_store.get(conn, UUID(set_id), sha, "gatewayd 1") == second
                assert await validations_store.get(conn, UUID(set_id), sha, "gatewayd 2") is None
        finally:
            await db.close()

    asyncio.run(scenario())


def test_concurrent_updates_with_one_version_have_one_winner(make_app: Callable[..., Any], token_for: Callable[..., dict[str, str]]) -> None:
    admin, editor = token_for("root", "gc-admins"), token_for("ed", "gc-editors")

    async def scenario(http: Any) -> list[int]:
        created = await http.post("/api/v1/deployment-sets", json={"name": "payments"}, headers=admin)
        url = f"/api/v1/deployment-sets/{created.json()['id']}/draft"
        calls = [http.put(url, json={"document": {"n": n}}, headers={**editor, "If-Match": '"0"'}) for n in range(10)]
        return sorted(r.status_code for r in await asyncio.gather(*calls))

    assert asyncio.run(run_app(make_app(), scenario)) == [200] + [412] * 9


def test_the_draft_has_no_cache_headers_to_trust(setup: tuple[TestClient, str, dict[str, str]]) -> None:
    client, set_id, editor = setup
    response = put_draft(client, editor, set_id, {"a": 1}, 0)
    assert response.headers["Cache-Control"] == "no-store" and response.headers["Content-Type"] == "application/json"


def test_parse_if_match_unit() -> None:
    assert parse_if_match('"0"') == 0 and parse_if_match(' "123" ') == 123 and parse_if_match('"' + "9" * 18 + '"') == 10**18 - 1
    for bad in ('"١"', '"1"\n"2"', "W/\"1\""):
        with pytest.raises(Problem) as raised:
            parse_if_match(bad)
        assert (raised.value.status, raised.value.code) == (400, "if_match_invalid")
    with pytest.raises(Problem) as missing:
        parse_if_match(None)
    assert (missing.value.status, missing.value.code) == (428, "precondition_required")


@pytest.mark.parametrize("body", [b'{"document": {"x": NaN}}', b'{"document": {"x": -Infinity}}', b'{"document": {"x": 1e400}}'])
def test_a_number_json_cannot_write_names_only_numeric_causes(setup: tuple[TestClient, str, dict[str, str]], body: bytes) -> None:
    client, set_id, editor = setup
    response = client.put(f"/api/v1/deployment-sets/{set_id}/draft", content=body, headers={**editor, **JSON, "If-Match": '"0"'})
    assert response.json()["errors"] == [
        {"code": "number_invalid", "pointer": "/document", "message": "the document must not contain NaN, infinity or a number too large to write"}
    ]


def test_if_match_of_joins_repeated_headers() -> None:
    def request(*values: str) -> Request:
        return Request({"type": "http", "headers": [(b"if-match", v.encode()) for v in values]})

    assert if_match_of(request()) is None
    assert if_match_of(request('"1"')) == '"1"'
    assert if_match_of(request('"1"', '"2"')) == '"1", "2"'
