"""Socket preparation and verification (C4 spec section 5.2)."""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import stat
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import grpc
import pytest

from gateway_plugin_server import uds


@pytest.fixture
def directory() -> Iterator[str]:
    """A short private directory: Unix socket paths are limited to about 100 bytes."""
    path = tempfile.mkdtemp(prefix="zp-", dir="/tmp")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def listen(path: str) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(path)
    sock.listen()
    return sock


def stale_socket(path: str) -> None:
    """Leaves a socket file behind that nobody listens on, as a crashed server does."""
    listen(path).close()
    assert os.path.exists(path)


def test_a_missing_socket_needs_no_cleanup(directory: str) -> None:
    uds.prepare_socket_path(os.path.join(directory, "a.sock"))


def test_a_stale_socket_is_removed_after_a_failed_connect(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    stale_socket(path)
    uds.prepare_socket_path(path)
    assert not os.path.exists(path)


def test_a_socket_somebody_listens_on_is_never_removed(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    sock = listen(path)
    try:
        with pytest.raises(uds.SocketError, match="another process is listening"):
            uds.prepare_socket_path(path)
        assert os.path.exists(path)
    finally:
        sock.close()


def test_a_file_that_is_not_a_socket_is_never_removed(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    Path(path).write_text("data")
    with pytest.raises(uds.SocketError, match="not a socket"):
        uds.prepare_socket_path(path)
    assert Path(path).read_text() == "data"


def test_a_directory_at_the_socket_path_is_never_removed(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    os.mkdir(path)
    with pytest.raises(uds.SocketError, match="not a socket"):
        uds.prepare_socket_path(path)
    assert os.path.isdir(path)


def test_a_symbolic_link_at_the_socket_path_is_never_followed_or_removed(directory: str) -> None:
    target = os.path.join(directory, "target.sock")
    stale_socket(target)
    path = os.path.join(directory, "a.sock")
    os.symlink(target, path)
    with pytest.raises(uds.SocketError, match="not a socket"):
        uds.prepare_socket_path(path)
    assert os.path.islink(path)
    assert os.path.exists(target)


def test_a_directory_others_or_the_group_can_write_is_refused(directory: str) -> None:
    for mode in (0o770, 0o707, 0o777):
        os.chmod(directory, mode)
        with pytest.raises(uds.SocketError, match="writable"):
            uds.prepare_socket_path(os.path.join(directory, "a.sock"))
    os.chmod(directory, 0o750)
    uds.prepare_socket_path(os.path.join(directory, "a.sock"))


def test_a_directory_that_is_a_link_or_missing_is_refused(directory: str) -> None:
    os.chmod(directory, 0o700)
    link = directory + "-link"
    os.symlink(directory, link)
    try:
        with pytest.raises(uds.SocketError, match="not a directory"):
            uds.prepare_socket_path(os.path.join(link, "a.sock"))
    finally:
        os.unlink(link)
    with pytest.raises(uds.SocketError, match="cannot be read"):
        uds.prepare_socket_path(os.path.join(directory, "missing", "a.sock"))


def test_a_directory_that_is_a_file_is_refused(directory: str) -> None:
    not_a_directory = os.path.join(directory, "file")
    Path(not_a_directory).write_text("x")
    with pytest.raises(uds.SocketError, match="not a directory"):
        uds.prepare_socket_path(os.path.join(not_a_directory, "a.sock"))


def test_a_directory_owned_by_another_user_is_refused(
    directory: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(directory).st_uid + 1)
    with pytest.raises(uds.SocketError, match="owned by another user"):
        uds.prepare_socket_path(os.path.join(directory, "a.sock"))


@pytest.mark.parametrize("path", ["a.sock", "rel/a.sock", "", "/", "/tmp/"])
def test_a_path_that_is_not_an_absolute_file_path_is_refused(path: str) -> None:
    with pytest.raises(uds.SocketError, match="absolute"):
        uds.prepare_socket_path(path)


def test_verify_accepts_a_private_socket_of_this_user(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    sock = listen(path)
    try:
        os.chmod(path, 0o660)
        uds.verify_socket(path)
    finally:
        sock.close()


@pytest.mark.parametrize("mode", [0o666, 0o664, 0o661, 0o600, 0o640, 0o770])
def test_verify_refuses_any_mode_but_0660(directory: str, mode: int) -> None:
    path = os.path.join(directory, "a.sock")
    sock = listen(path)
    try:
        os.chmod(path, mode)
        with pytest.raises(uds.SocketError, match=f"mode is {mode:04o}"):
            uds.verify_socket(path)
    finally:
        sock.close()


def test_verify_refuses_a_file_that_is_not_a_socket(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    Path(path).write_text("x")
    os.chmod(path, 0o660)
    with pytest.raises(uds.SocketError, match="not a socket"):
        uds.verify_socket(path)


def test_verify_does_not_follow_a_link_to_a_socket(directory: str) -> None:
    target = os.path.join(directory, "target.sock")
    sock = listen(target)
    try:
        os.chmod(target, 0o660)
        path = os.path.join(directory, "a.sock")
        os.symlink(target, path)
        with pytest.raises(uds.SocketError, match="not a socket"):
            uds.verify_socket(path)
    finally:
        sock.close()


def test_verify_refuses_a_socket_of_another_user(directory: str, monkeypatch: pytest.MonkeyPatch) -> None:
    path = os.path.join(directory, "a.sock")
    sock = listen(path)
    try:
        os.chmod(path, 0o660)
        monkeypatch.setattr(os, "geteuid", lambda: os.lstat(path).st_uid + 1)
        with pytest.raises(uds.SocketError, match="not owned"):
            uds.verify_socket(path)
    finally:
        sock.close()


def test_verify_reports_a_missing_socket_as_a_socket_error(directory: str) -> None:
    with pytest.raises(uds.SocketError, match="cannot be checked"):
        uds.verify_socket(os.path.join(directory, "a.sock"))


def test_remove_socket_removes_a_socket_and_ignores_a_missing_one(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    uds.remove_socket(path)  # missing: fine
    stale_socket(path)
    uds.remove_socket(path)
    assert not os.path.exists(path)


def test_remove_socket_leaves_anything_that_is_not_a_socket(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    Path(path).write_text("x")
    uds.remove_socket(path)
    assert Path(path).read_text() == "x"
    os.unlink(path)
    os.mkdir(path)
    uds.remove_socket(path)
    assert os.path.isdir(path)


def test_remove_socket_leaves_a_link_and_its_target(directory: str) -> None:
    target = os.path.join(directory, "target.sock")
    stale_socket(target)
    path = os.path.join(directory, "a.sock")
    os.symlink(target, path)
    uds.remove_socket(path)
    assert os.path.islink(path)
    assert os.path.exists(target)


def test_remove_socket_leaves_a_socket_of_another_user(directory: str, monkeypatch: pytest.MonkeyPatch) -> None:
    path = os.path.join(directory, "a.sock")
    stale_socket(path)
    monkeypatch.setattr(os, "geteuid", lambda: os.lstat(path).st_uid + 1)
    uds.remove_socket(path)
    assert os.path.exists(path)


class RecordingServer:
    """Stands in for a gRPC server and records the umask in force while it binds."""

    def __init__(self, port: int = 1) -> None:
        self.port = port
        self.umask_during_bind: int | None = None
        self.address: str | None = None

    def add_insecure_port(self, address: str) -> int:
        current = os.umask(0o077)
        os.umask(current)
        self.umask_during_bind = current
        self.address = address
        return self.port


def test_bind_runs_under_umask_0117_and_restores_the_umask(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    server = RecordingServer()
    before = os.umask(0o022)
    try:
        with pytest.raises(uds.SocketError, match="cannot be checked"):
            uds.bind(server, path)  # nothing was created, so the check fails
        assert server.umask_during_bind == 0o117
        assert server.address == "unix:" + path
        assert os.umask(0o022) == 0o022  # restored
    finally:
        os.umask(before)


def test_bind_restores_the_umask_when_the_server_fails(directory: str) -> None:
    class Failing:
        def add_insecure_port(self, address: str) -> int:
            raise RuntimeError("Failed to bind to address " + address)

    before = os.umask(0o022)
    try:
        with pytest.raises(uds.SocketError, match="cannot be bound"):
            uds.bind(Failing(), os.path.join(directory, "a.sock"))
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(before)


def test_bind_refuses_a_server_that_binds_nothing(directory: str) -> None:
    with pytest.raises(uds.SocketError, match="cannot be bound"):
        uds.bind(RecordingServer(port=0), os.path.join(directory, "a.sock"))


def test_bind_creates_a_private_socket_with_a_real_server(directory: str) -> None:
    path = os.path.join(directory, "a.sock")

    async def run() -> None:
        server = grpc.aio.server()
        uds.prepare_socket_path(path)
        uds.bind(server, path)
        info = os.lstat(path)
        assert stat.S_ISSOCK(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o660
        await server.start()
        await server.stop(None)

    before = os.umask(0o022)
    try:
        asyncio.run(run())
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(before)
    uds.remove_socket(path)
    assert not os.path.exists(path)


def test_bind_over_a_file_that_is_not_a_socket_leaves_it_alone(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    Path(path).write_text("data")

    async def run() -> None:
        server = grpc.aio.server()
        with pytest.raises(uds.SocketError, match="cannot be bound"):
            uds.bind(server, path)

    asyncio.run(run())
    assert Path(path).read_text() == "data"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="SO_PEERCRED exists on Linux only")
def test_the_bound_socket_answers_with_this_users_credentials(directory: str) -> None:
    import struct

    path = os.path.join(directory, "a.sock")

    async def run() -> tuple[int, int, int]:
        server = grpc.aio.server()
        uds.bind(server, path)
        await server.start()
        try:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                client.connect(path)
                raw = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            finally:
                client.close()
        finally:
            await server.stop(None)
        return struct.unpack("3i", raw)

    _pid, uid, _gid = asyncio.run(run())
    assert uid == os.geteuid()
