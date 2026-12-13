from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from fake_admin import FakeAdmin, FakeGateway, Reply, cleanup, problem, short_socket_dir

from zaaf_console import admin_client
from zaaf_console.admin_client import AdminClient, AdminError


@pytest.fixture
def sockdir():
    directory = short_socket_dir()
    yield directory
    cleanup(directory)


def run(coro):
    return asyncio.run(coro)


def test_status_and_reload_round_trip(sockdir: Path) -> None:
    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            fake.routes[("GET", "/v1/status")] = Reply(200, {"generation": 3, "config_sha256": "ab"})
            fake.routes[("POST", "/v1/reload")] = Reply(200, {"generation": 4, "previous": 3, "changed": True, "warnings": []})
            client = AdminClient(fake.path)
            status = await client.status()
            reload = await client.reload()
            return status, reload, fake.requests

    status, reload, requests = run(scenario())
    assert status.status == 200 and status.body["generation"] == 3
    assert reload.body["generation"] == 4
    assert b"Content-Length: 0" in requests[1][2] and b"Connection: close" in requests[1][2]


def test_ready_round_trip(sockdir: Path) -> None:
    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            fake.routes[("GET", "/health/ready")] = Reply(200, {"ready": True})
            return await AdminClient(fake.path).ready()

    response = run(scenario())
    assert response.status == 200 and response.body == {"ready": True}


def test_problem_answers_are_returned_not_raised(sockdir: Path) -> None:
    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            fake.routes[("POST", "/v1/reload")] = Reply(422, {"code": "CONFIG_INVALID", "errors": [{"code": "X", "pointer": "/spec", "message": "m"}]})
            return await AdminClient(fake.path).reload()

    response = run(scenario())
    assert response.status == 422 and response.body["code"] == "CONFIG_INVALID"


def test_real_problem_shape_and_unprocessable_phrase(sockdir: Path) -> None:
    """V6's problem body: type, title, status, code, request_id, errors; reason phrase 'Unprocessable Content'."""

    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            fake.routes[("POST", "/v1/reload")] = problem(
                422, "CONFIG_INVALID", "the configuration was not applied", [{"code": "X", "pointer": "/spec", "message": "m"}]
            )
            return await AdminClient(fake.path).reload()

    response = run(scenario())
    assert response.status == 422
    assert set(response.body) == {"type", "title", "status", "code", "request_id", "errors"}
    assert response.body["request_id"].startswith("admin-")


def test_ready_503_is_plain_json_not_a_problem(sockdir: Path) -> None:
    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            gateway = FakeGateway(fake, _live(sockdir))
            gateway.ready = False
            return await AdminClient(fake.path).ready(), fake.requests

    response, _ = run(scenario())
    assert response.status == 503 and response.body == {"ready": False, "reasons": ["listeners_not_accepting"]}


def _live(directory: Path) -> Path:
    live = directory / "gateway.json"
    live.write_bytes(b'{"a": 1}\n')
    return live


def test_unknown_path_is_404_and_wrong_method_is_405(sockdir: Path) -> None:
    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            fake.routes[("POST", "/v1/reload")] = Reply(200, {})
            client = AdminClient(fake.path)
            wrong = await client._request("GET", "/v1/reload", 5.0)
            absent = await client._request("GET", "/nope", 5.0)
            return wrong, absent

    wrong, absent = run(scenario())
    assert wrong.status == 405 and wrong.body["code"] == "method_not_allowed"
    assert absent.status == 404 and absent.body["code"] == "not_found"


def test_the_admin_server_refuses_a_request_body(sockdir: Path) -> None:
    """The fake mirrors V6: any content-length other than 0 (or transfer-encoding) is 400 body_not_allowed."""

    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            fake.routes[("POST", "/v1/reload")] = Reply(200, {})
            reader, writer = await asyncio.open_unix_connection(str(fake.path))
            writer.write(b"POST /v1/reload HTTP/1.1\r\nContent-Length: 3\r\n\r\nabc")
            await writer.drain()
            raw = await reader.read()
            writer.close()
            return raw

    raw = run(scenario())
    assert raw.startswith(b"HTTP/1.1 400 Bad Request") and b"body_not_allowed" in raw


def test_connection_limit_answers_busy_and_the_client_returns_it(sockdir: Path) -> None:
    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock", max_connections=1) as fake:
            fake.routes[("GET", "/v1/status")] = Reply(200, {}, delay=0.5)
            slow = asyncio.create_task(AdminClient(fake.path).status())
            await asyncio.sleep(0.1)
            busy = await AdminClient(fake.path).status()
            return busy, await slow

    busy, slow = run(scenario())
    assert busy.status == 503 and busy.body["code"] == "busy"
    assert slow.status == 200


def test_reload_that_changes_nothing_still_bumps_the_generation(sockdir: Path) -> None:
    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            FakeGateway(fake, _live(sockdir))
            return await AdminClient(fake.path).reload()

    response = run(scenario())
    assert response.body["generation"] == 2 and response.body["previous"] == 1 and response.body["changed"] is False


def test_defaults_match_the_gateway_deadlines() -> None:
    assert admin_client.RELOAD_TIMEOUT == 45.0
    assert (admin_client.CONNECT_TIMEOUT, admin_client.READ_TIMEOUT, admin_client.RESPONSE_CAP) == (2.0, 5.0, 1048576)


def test_missing_socket_is_unreachable_and_not_sent(sockdir: Path) -> None:
    with pytest.raises(AdminError) as error:
        run(AdminClient(sockdir / "absent.sock").status())
    assert error.value.kind == "unreachable" and error.value.sent is False


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores socket permissions")
def test_permission_denied_is_distinct(sockdir: Path) -> None:
    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            os.chmod(fake.path, 0)
            try:
                await AdminClient(fake.path).status()
            finally:
                os.chmod(fake.path, 0o600)

    with pytest.raises(AdminError) as error:
        run(scenario())
    assert error.value.kind == "permission_denied" and error.value.sent is False


def test_timeout_after_send_is_unknown(sockdir: Path) -> None:
    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            fake.routes[("POST", "/v1/reload")] = Reply(200, {}, delay=5.0)
            await AdminClient(fake.path, reload_timeout=0.2).reload()

    with pytest.raises(AdminError) as error:
        run(scenario())
    assert error.value.kind == "timeout" and error.value.sent is True


def test_dropped_connection_is_protocol_and_sent(sockdir: Path) -> None:
    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            fake.routes[("POST", "/v1/reload")] = Reply(close_without_answer=True)
            await AdminClient(fake.path).reload()

    with pytest.raises(AdminError) as error:
        run(scenario())
    assert error.value.kind == "protocol" and error.value.sent is True


def test_oversized_and_non_json_answers_are_refused(sockdir: Path) -> None:
    async def scenario(reply: Reply, cap: int):
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            fake.routes[("GET", "/v1/status")] = reply
            await AdminClient(fake.path, cap=cap).status()

    with pytest.raises(AdminError) as error:
        run(scenario(Reply(200, {"x": "y" * 4096}), cap=1024))
    assert error.value.kind == "protocol"
    with pytest.raises(AdminError):
        run(scenario(Reply(200, b"<html>"), cap=1024))
    with pytest.raises(AdminError):
        run(scenario(Reply(200, b"[1,2]"), cap=1024))
