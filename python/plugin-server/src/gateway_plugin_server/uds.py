"""The plugin server's Unix socket: created private, verified, never stolen (C4 spec section 5.2)."""

from __future__ import annotations

import errno
import os
import socket
import stat
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import grpc

SOCKET_MODE = 0o660
SOCKET_UMASK = 0o117

_PROBE_TIMEOUT_SECONDS = 1.0


class SocketError(Exception):
    """The socket cannot be made safely. The message names the problem, never a path."""


def _split(path: str) -> tuple[str, str]:
    parent, name = os.path.split(path)
    if not path.startswith("/") or not name or "\0" in path:
        raise SocketError("socket_path must be an absolute path to a file")
    return parent, name


def _open_parent(parent: str) -> int:
    """Opens the socket directory without following a link and checks it through the descriptor."""
    try:
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise SocketError("the socket directory is not a directory (or is a symbolic link)") from error
        raise SocketError(f"the socket directory cannot be read ({error.strerror})") from error
    try:
        info = os.fstat(directory)
        if not stat.S_ISDIR(info.st_mode):
            raise SocketError("the socket directory is not a directory (or is a symbolic link)")
        if info.st_uid != os.geteuid():
            raise SocketError("the socket directory is owned by another user")
        if info.st_mode & 0o022:
            raise SocketError("the socket directory is writable by its group or by others")
    except BaseException:
        os.close(directory)
        raise
    return directory


def prepare_socket_path(path: str) -> None:
    """Checks the parent directory and removes a stale socket.

    The parent must be a real directory owned by this user that neither its group nor
    others can write. An existing file must be a socket nobody listens on (a failed
    connect proves it); anything else, including a live server, stops the start and is
    left untouched. A link at `path` is never followed.
    """
    parent, name = _split(path)
    directory = _open_parent(parent)
    try:
        try:
            before = os.lstat(name, dir_fd=directory)
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(before.st_mode):
            raise SocketError("socket_path exists and is not a socket")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(_PROBE_TIMEOUT_SECONDS)
            probe.connect(path)
        except FileNotFoundError:
            return  # it vanished after the check: nothing left to remove
        except ConnectionRefusedError:
            pass  # nobody is listening: a stale socket left by a crash
        except OSError as error:
            raise SocketError(f"socket_path cannot be probed ({error.strerror})") from error
        else:
            raise SocketError("another process is listening on socket_path")
        finally:
            probe.close()
        try:
            after = os.lstat(name, dir_fd=directory)
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(after.st_mode) or (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
            raise SocketError("socket_path changed while it was checked")
        os.unlink(name, dir_fd=directory)
    finally:
        os.close(directory)
