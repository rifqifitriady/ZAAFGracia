from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest
from fake_admin import FakeAdmin, FakeGateway, Reply, cleanup, problem, short_socket_dir

from zaaf_console import admin_client
from zaaf_console.admin_client import AdminClient, AdminError, AdminResponse, _parse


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
    """The admin server's problem body: type, title, status, code, request_id, errors; reason phrase 'Unprocessable Content'."""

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
    """The fake mirrors the admin server: any content-length other than 0 (or transfer-encoding) is 400 body_not_allowed."""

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


# --- _parse hardening ---------------------------------------------------------


def answer(body: bytes, *headers: bytes, status: bytes = b"200 OK", length: int | None = None) -> bytes:
    """A raw HTTP answer with a correct Content-Length unless told otherwise."""
    lines = [b"HTTP/1.1 " + status] + list(headers)
    if length is not False:  # type: ignore[comparison-overlap]
        lines.append(b"content-length: " + str(len(body) if length is None else length).encode())
    return b"\r\n".join(lines) + b"\r\n\r\n" + body


def test_parse_accepts_a_well_formed_answer() -> None:
    assert _parse(answer(b'{"a": 1}', b"content-type: application/json")) == AdminResponse(200, {"a": 1})
    assert _parse(answer(b"{}", b"Content-Encoding: identity", b"Content-Length: 2", length=2)).body == {}  # equal duplicate
    assert _parse(answer(b'{"e": "\xc3\xa9"}')).body == {"e": "é"}
    assert _parse(answer(b"{}", status=b"503")).status == 503  # no reason phrase


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n", id="no-blank-line"),
        pytest.param(b"SSH-2.0-OpenSSH\r\n\r\n{}", id="not-http"),
        pytest.param(b"HTTP/2 200\r\ncontent-length: 2\r\n\r\n{}", id="http2"),
        pytest.param(answer(b"{}", status=b"100 Continue"), id="1xx"),
        pytest.param(answer(b"{}", status=b"199 X"), id="199"),
        pytest.param(answer(b"{}", status=b"600 X"), id="600"),
        pytest.param(answer(b"{}", status=b"099 X"), id="099"),
        pytest.param(answer(b"{}", length=5), id="cut-short"),
        pytest.param(answer(b"{}   ", length=2), id="trailing-bytes"),
        pytest.param(b"HTTP/1.1 200 OK\r\ncontent-length: x2\r\n\r\n{}", id="non-digit-length"),
        pytest.param(b"HTTP/1.1 200 OK\r\ncontent-length: -2\r\n\r\n{}", id="negative-length"),
        pytest.param(b"HTTP/1.1 200 OK\r\ncontent-length:\r\n\r\n{}", id="empty-length"),
        pytest.param(answer(b"{}", b"content-length: 5"), id="conflicting-duplicate-length"),
        pytest.param(answer(b"{}", b"Content-Length: 99"), id="conflicting-duplicate-length-case"),
        pytest.param(answer(b"{}", b"content-length : 2"), id="space-before-colon"),
        pytest.param(answer(b"{}", b"no colon here"), id="header-without-colon"),
        pytest.param(answer(b"{}", length=False), id="missing-length"),
        pytest.param(b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n{}", id="chunked-no-length"),
        pytest.param(answer(b"{}", b"Transfer-Encoding: chunked"), id="chunked-with-length"),
        pytest.param(answer(b"{}", b"transfer-encoding: identity"), id="any-transfer-encoding"),
        pytest.param(answer(b"{}", b"content-encoding: gzip"), id="gzip"),
        pytest.param(answer(b"{}", b"content-encoding: identity, gzip"), id="stacked-encoding"),
        pytest.param(answer(b"<html>"), id="not-json"),
        pytest.param(answer(b"[1,2]"), id="array"),
        pytest.param(answer(b"null"), id="null"),
        pytest.param(answer(b'{"a": NaN}'), id="nan"),
        pytest.param(answer(b'{"a": Infinity}'), id="infinity"),
        pytest.param(answer(b'{"a": -Infinity}'), id="minus-infinity"),
        pytest.param(answer('{"a": 1}'.encode("utf-16")), id="utf-16"),
        pytest.param(answer(b'{"a": "\xff"}'), id="invalid-utf-8"),
        pytest.param(answer(b'\xef\xbb\xbf{"a": 1}'), id="bom"),
        pytest.param(answer(b'{"a":' + b"[" * 200_000 + b"]" * 200_000 + b"}"), id="deeply-nested"),
        pytest.param(answer(b'{"a": ' + b"9" * 20_000 + b"}"), id="huge-integer"),
        pytest.param(b"HTTP/1.1 200 OK\r\ncontent-length: " + b"9" * 5000 + b"\r\n\r\n{}", id="huge-content-length"),
    ],
)
def test_parse_refuses_malformed_answers_as_protocol_errors(raw: bytes) -> None:
    with pytest.raises(AdminError) as error:
        _parse(raw)
    assert error.value.kind == "protocol" and error.value.sent is True
    assert "/" not in str(error.value)


def test_a_deeply_nested_answer_through_the_socket_is_a_protocol_error(sockdir: Path) -> None:
    nested = b'{"a":' + b"[" * 200_000 + b"]" * 200_000 + b"}"  # 400 KB: under the 1 MiB cap, deeper than the parser allows

    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            fake.routes[("GET", "/v1/status")] = Reply(200, nested)
            await AdminClient(fake.path).status()

    with pytest.raises(AdminError) as error:
        run(scenario())
    assert error.value.kind == "protocol" and error.value.sent is True


def test_malformed_answers_through_the_socket(sockdir: Path) -> None:
    async def scenario(reply: Reply):
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            fake.routes[("GET", "/v1/status")] = reply
            return await AdminClient(fake.path).status()

    for raw in (answer(b"{}", length=False), answer(b"{}", b"transfer-encoding: chunked"), answer(b"{}", status=b"100 Continue")):
        with pytest.raises(AdminError) as error:
            run(scenario(Reply(raw=raw)))
        assert error.value.kind == "protocol" and error.value.sent is True
    assert run(scenario(Reply(raw=answer(b'{"ok": true}')))).body == {"ok": True}


def test_the_cap_is_enforced_while_reading_not_after(sockdir: Path) -> None:
    """A server that would send 64 MiB is cut off after about the cap: the client stops reading and drops it."""
    chunk = b"x" * 65536
    sent = {"bytes": 0, "stopped_early": False}

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        try:
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 67108864\r\n\r\n")
            for _ in range(1024):
                writer.write(chunk)
                await writer.drain()
                sent["bytes"] += len(chunk)
        except (ConnectionError, OSError):
            sent["stopped_early"] = True
        finally:
            writer.close()

    async def scenario():
        server = await asyncio.start_unix_server(handle, path=str(sockdir / "big.sock"))
        try:
            start = time.monotonic()
            with pytest.raises(AdminError) as error:
                await AdminClient(sockdir / "big.sock", cap=256 * 1024).status()
            return error.value, time.monotonic() - start
        finally:
            server.close()
            await server.wait_closed()

    error, elapsed = run(scenario())
    assert error.kind == "protocol" and error.sent is True and "too large" in str(error)
    assert sent["stopped_early"] and sent["bytes"] < 8 * 1024 * 1024 and elapsed < 4.0


def test_an_answer_of_exactly_the_cap_is_accepted_and_one_more_is_not(sockdir: Path) -> None:
    prefix = b'{"x":"'
    suffix = b'"}'

    def reply_of(size: int) -> Reply:
        body = prefix + b"y" * (size - len(prefix) - len(suffix)) + suffix
        return Reply(raw=answer(body))

    async def scenario(size: int):
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            reply = reply_of(size)
            fake.routes[("GET", "/v1/status")] = reply
            return await AdminClient(fake.path, cap=len(reply.raw)).status(), len(reply.raw)

    response, total = run(scenario(2048))
    assert response.status == 200 and total > 2000

    async def over():
        async with FakeAdmin(sockdir / "admin2.sock") as fake:
            reply = reply_of(2048)
            fake.routes[("GET", "/v1/status")] = reply
            await AdminClient(fake.path, cap=len(reply.raw) - 1).status()

    with pytest.raises(AdminError) as error:
        run(over())
    assert error.value.kind == "protocol"


def test_status_read_timeout_is_timeout_and_sent(sockdir: Path) -> None:
    async def scenario():
        async with FakeAdmin(sockdir / "admin.sock") as fake:
            fake.routes[("GET", "/v1/status")] = Reply(200, {}, delay=5.0)
            await AdminClient(fake.path, read_timeout=0.2).status()

    with pytest.raises(AdminError) as error:
        run(scenario())
    assert error.value.kind == "timeout" and error.value.sent is True


class _BrokenWriter:
    def __init__(self, drain_error: Exception) -> None:
        self._error = drain_error
        self.closed = False

    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        raise self._error

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass


@pytest.mark.parametrize("failure", [BrokenPipeError(32, "Broken pipe"), ConnectionResetError(104, "reset")])
def test_a_write_failure_is_unreachable_and_not_sent(monkeypatch, failure: Exception) -> None:
    writer = _BrokenWriter(failure)

    async def connect(path):
        return asyncio.StreamReader(), writer

    monkeypatch.setattr(asyncio, "open_unix_connection", connect)
    with pytest.raises(AdminError) as error:
        run(AdminClient(Path("/nowhere/admin.sock")).status())
    assert error.value.kind == "unreachable" and error.value.sent is False
    assert writer.closed and "nowhere" not in str(error.value)


def test_permission_denied_on_connect_is_distinct_even_as_root(monkeypatch) -> None:
    async def connect(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(asyncio, "open_unix_connection", connect)
    with pytest.raises(AdminError) as error:
        run(AdminClient(Path("/nowhere/admin.sock")).status())
    assert error.value.kind == "permission_denied" and error.value.sent is False and "nowhere" not in str(error.value)


def test_a_connect_timeout_is_unreachable_and_not_sent(monkeypatch) -> None:
    async def connect(path):
        await asyncio.sleep(5)

    monkeypatch.setattr(asyncio, "open_unix_connection", connect)
    with pytest.raises(AdminError) as error:
        run(AdminClient(Path("/nowhere/admin.sock"), connect_timeout=0.1).status())
    assert error.value.kind == "unreachable" and error.value.sent is False


def test_parse_accepts_a_zero_padded_length_of_any_size() -> None:
    """The length is compared as digits, so leading zeros (valid HTTP) never reach the int limit."""
    assert _parse(b"HTTP/1.1 200 OK\r\ncontent-length: " + b"0" * 5000 + b"2\r\n\r\n{}").body == {}
