"""Socket preparation and verification (C4 spec section 5.2)."""

from __future__ import annotations

import os
import shutil
import socket
import tempfile
from collections.abc import Iterator
from pathlib import Path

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
