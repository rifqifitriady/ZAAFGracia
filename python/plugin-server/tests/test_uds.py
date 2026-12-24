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
        with pytest.raises(uds.SocketError, match="another process is listening") as live:
            uds.prepare_socket_path(path)
        assert not isinstance(live.value, uds.SocketDirectoryError)  # a retry can succeed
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
        with pytest.raises(uds.SocketDirectoryError, match="writable"):
            uds.prepare_socket_path(os.path.join(directory, "a.sock"))
    os.chmod(directory, 0o750)
    uds.prepare_socket_path(os.path.join(directory, "a.sock"))


def test_a_directory_that_is_a_link_or_missing_is_refused(directory: str) -> None:
    os.chmod(directory, 0o700)
    link = directory + "-link"
    os.symlink(directory, link)
    try:
        with pytest.raises(uds.SocketDirectoryError, match="not a directory"):
            uds.prepare_socket_path(os.path.join(link, "a.sock"))
    finally:
        os.unlink(link)
    with pytest.raises(uds.SocketDirectoryError, match="cannot be read"):
        uds.prepare_socket_path(os.path.join(directory, "missing", "a.sock"))


def test_a_directory_that_is_a_file_is_refused(directory: str) -> None:
    not_a_directory = os.path.join(directory, "file")
    Path(not_a_directory).write_text("x")
    with pytest.raises(uds.SocketDirectoryError, match="not a directory"):
        uds.prepare_socket_path(os.path.join(not_a_directory, "a.sock"))


def test_a_directory_owned_by_another_user_is_refused(
    directory: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(directory).st_uid + 1)
    with pytest.raises(uds.SocketDirectoryError, match="owned by another user"):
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
    layout = "iII"  # struct ucred: pid_t, uid_t, gid_t

    async def run() -> tuple[tuple[int, int, int], int]:
        server = grpc.aio.server()
        uds.bind(server, path)
        await server.start()
        try:
            # Taken while the server runs: on Linux grpc removes the socket file when it stops.
            mode = stat.S_IMODE(os.lstat(path).st_mode)
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                client.connect(path)
                raw = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize(layout))
            finally:
                client.close()
        finally:
            await server.stop(None)
        return struct.unpack(layout, raw), mode

    (_pid, uid, gid), mode = asyncio.run(run())
    assert uid == os.geteuid()
    assert gid == os.getegid()
    assert mode == 0o660


def real_bind(path: str) -> list[str]:
    """Binds a real server at `path`, stops it again and returns what the directory held while it was bound."""

    async def run() -> list[str]:
        server = grpc.aio.server()
        uds.bind(server, path)
        names = os.listdir(os.path.dirname(path))
        await server.start()
        await server.stop(None)
        return names

    return asyncio.run(run())


@pytest.mark.parametrize("name", ["p%41.sock", "p%.sock", "p%2541.sock", "a b.sock", "a#b.sock", "a?b.sock", "%%.sock"])
def test_bind_creates_the_exact_path_even_with_characters_a_uri_treats_specially(directory: str, name: str) -> None:
    path = os.path.join(directory, name)
    assert real_bind(path) == [name]  # only the exact name may exist


def test_a_live_server_behind_a_path_with_a_percent_is_not_taken_over(directory: str) -> None:
    path = os.path.join(directory, "p%41.sock")
    sock = listen(path)
    try:
        with pytest.raises(uds.SocketError, match="another process is listening"):
            uds.prepare_socket_path(path)
        assert os.listdir(directory) == ["p%41.sock"]
    finally:
        sock.close()


def test_a_failed_bind_does_not_carry_the_path_in_its_cause(directory: str) -> None:
    path = os.path.join(directory, "secret-name.sock")
    Path(path).write_text("data")

    async def run() -> None:
        server = grpc.aio.server()
        with pytest.raises(uds.SocketError) as caught:
            uds.bind(server, path)
        assert caught.value.__cause__ is None
        assert caught.value.__suppress_context__

    asyncio.run(run())


def test_a_path_over_the_platform_limit_is_a_socket_error_and_creates_nothing(directory: str) -> None:
    path = os.path.join(directory, "a" * 120 + ".sock")  # past 104 (macOS) and 108 (Linux)
    uds.prepare_socket_path(path)  # nothing exists, so there is nothing to probe

    async def run() -> None:
        server = grpc.aio.server()
        with pytest.raises(uds.SocketError, match="cannot be bound"):
            uds.bind(server, path)

    asyncio.run(run())
    assert os.listdir(directory) == []


def test_a_path_of_the_configured_maximum_of_100_bytes_binds(directory: str) -> None:
    name = "a" * (100 - len(directory) - 1)
    path = os.path.join(directory, name)
    assert len(path.encode()) == 100
    assert real_bind(path) == [name]


def test_a_failed_check_after_a_bind_removes_the_socket_that_was_just_created(
    directory: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = os.path.join(directory, "a.sock")

    def refuse(_path: str) -> None:
        assert os.path.exists(path)
        raise uds.SocketError("the socket mode is 0666, not 0660")

    monkeypatch.setattr(uds, "verify_socket", refuse)

    async def run() -> None:
        server = grpc.aio.server()
        with pytest.raises(uds.SocketError, match="mode is 0666"):
            uds.bind(server, path)

    asyncio.run(run())
    assert os.listdir(directory) == []


def test_a_failed_check_after_a_bind_leaves_a_file_that_is_no_longer_ours(
    directory: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = os.path.join(directory, "a.sock")
    keep: list[socket.socket] = []

    def swap_then_refuse(_path: str) -> None:
        os.unlink(path)
        keep.append(listen(path))  # another server took the name after our bind
        raise uds.SocketError("the socket mode is 0666, not 0660")

    monkeypatch.setattr(uds, "verify_socket", swap_then_refuse)

    async def run() -> None:
        server = grpc.aio.server()
        with pytest.raises(uds.SocketError):
            uds.bind(server, path)

    try:
        asyncio.run(run())
        assert os.listdir(directory) == ["a.sock"]
    finally:
        for sock in keep:
            sock.close()


class ProbeHook(socket.socket):
    """A client socket whose connect first runs `before_connect` and may then fail."""

    before_connect = None
    after_connect = None
    error: BaseException | None = None

    def connect(self, address) -> None:  # type: ignore[no-untyped-def,override]
        if ProbeHook.before_connect is not None:
            ProbeHook.before_connect(address)
        if ProbeHook.error is not None:
            raise ProbeHook.error
        try:
            super().connect(address)
        finally:
            if ProbeHook.after_connect is not None:
                ProbeHook.after_connect(address)


@pytest.fixture
def probe_hook(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[ProbeHook]]:
    ProbeHook.before_connect = ProbeHook.after_connect = None
    ProbeHook.error = None
    monkeypatch.setattr(uds.socket, "socket", ProbeHook)
    yield ProbeHook
    ProbeHook.before_connect = ProbeHook.after_connect = None
    ProbeHook.error = None


def test_a_socket_swapped_for_another_between_the_probe_and_the_removal_is_left_alone(
    directory: str, probe_hook: type[ProbeHook]
) -> None:
    path = os.path.join(directory, "a.sock")
    stale_socket(path)

    def swap(_address) -> None:  # type: ignore[no-untyped-def]
        # A new socket under the same name, possibly a live server's. It is made under another
        # name first and renamed over the old one, so both inodes exist at once: unlinking the
        # old file first lets Linux hand its inode number straight to the new file.
        stale_socket(path + ".new")
        os.rename(path + ".new", path)

    probe_hook.after_connect = swap
    with pytest.raises(uds.SocketError, match="changed while it was checked"):
        uds.prepare_socket_path(path)
    assert os.path.exists(path)


def test_a_socket_replaced_by_a_file_between_the_probe_and_the_removal_is_left_alone(
    directory: str, probe_hook: type[ProbeHook]
) -> None:
    path = os.path.join(directory, "a.sock")
    stale_socket(path)

    def replace(_address) -> None:  # type: ignore[no-untyped-def]
        os.unlink(path)
        Path(path).write_text("data")

    probe_hook.after_connect = replace
    with pytest.raises(uds.SocketError, match="changed while it was checked"):
        uds.prepare_socket_path(path)
    assert Path(path).read_text() == "data"


def test_a_socket_that_vanishes_before_the_probe_or_before_the_removal_needs_no_cleanup(
    directory: str, probe_hook: type[ProbeHook]
) -> None:
    path = os.path.join(directory, "a.sock")
    stale_socket(path)
    probe_hook.before_connect = lambda _address: os.unlink(path)
    uds.prepare_socket_path(path)
    assert os.listdir(directory) == []

    stale_socket(path)
    probe_hook.before_connect = None
    probe_hook.after_connect = lambda _address: os.unlink(path)
    uds.prepare_socket_path(path)
    assert os.listdir(directory) == []


@pytest.mark.parametrize(
    "error",
    [TimeoutError("timed out"), PermissionError(13, "Permission denied"), BlockingIOError(11, "try again")],
)
def test_a_probe_that_cannot_tell_stale_from_live_refuses_and_keeps_the_socket(
    directory: str, probe_hook: type[ProbeHook], error: BaseException
) -> None:
    path = os.path.join(directory, "a.sock")
    stale_socket(path)
    probe_hook.error = error
    with pytest.raises(uds.SocketError, match="cannot be probed"):
        uds.prepare_socket_path(path)
    assert os.path.exists(path)


def test_no_error_carries_the_path_in_its_cause(directory: str) -> None:
    missing = os.path.join(directory, "missing", "secret-name.sock")
    with pytest.raises(uds.SocketError) as caught:
        uds.prepare_socket_path(missing)
    assert caught.value.__cause__ is None
    with pytest.raises(uds.SocketError) as caught:
        uds.verify_socket(os.path.join(directory, "secret-name.sock"))
    assert caught.value.__cause__ is None
