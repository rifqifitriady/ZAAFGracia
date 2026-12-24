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


class SocketDirectoryError(SocketError):
    """The directory for the socket is unusable (not a plain directory, unreadable, owned by
    another user or writable by others). Starting again will not change that, so the server
    exits with the configuration code. Every other `SocketError` (a live socket, a probe that
    failed, a bind that failed) can pass on a retry."""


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
            raise SocketDirectoryError("the socket directory is not a directory (or is a symbolic link)") from None
        raise SocketDirectoryError(f"the socket directory cannot be read ({error.strerror})") from None
    try:
        info = os.fstat(directory)
        if not stat.S_ISDIR(info.st_mode):
            raise SocketDirectoryError("the socket directory is not a directory (or is a symbolic link)")
        if info.st_uid != os.geteuid():
            raise SocketDirectoryError("the socket directory is owned by another user")
        if info.st_mode & 0o022:
            raise SocketDirectoryError("the socket directory is writable by its group or by others")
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

    This check is the only guard against taking over a live server: grpc itself unlinks
    an existing socket at the path it binds. Two starters on one path can therefore still
    clobber each other (a server that has bound but not yet listened looks stale); a
    single systemd unit prevents that.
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
            reason = "timed out" if isinstance(error, TimeoutError) else error.strerror
            raise SocketError(f"socket_path cannot be probed ({reason})") from None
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


def verify_socket(path: str) -> None:
    """The socket the server just created is a socket, mode 0660 and owned by this user.

    `lstat` is used so a link swapped in at `path` is reported, not followed.
    """
    try:
        info = os.lstat(path)
    except OSError as error:
        raise SocketError(f"the socket cannot be checked ({error.strerror})") from None
    if not stat.S_ISSOCK(info.st_mode):
        raise SocketError("the created file is not a socket")
    if stat.S_IMODE(info.st_mode) != SOCKET_MODE:
        raise SocketError(f"the socket mode is {stat.S_IMODE(info.st_mode):04o}, not {SOCKET_MODE:04o}")
    if info.st_uid != os.geteuid():
        raise SocketError("the socket is not owned by the server's user")


def bind(server: grpc.aio.Server, path: str) -> None:
    """Binds `server` to `path` under `umask 0117`, so the socket never exists with wider rights.

    The umask belongs to the whole process: call this at start, before other threads
    create files. It is restored before this returns, whatever happens. The created
    file is then verified; if the check fails, the socket just created is removed
    (only while it is still the file that was created) before the error is raised.
    """
    previous = os.umask(SOCKET_UMASK)
    try:
        bound = server.add_insecure_port(_address(path))
    except RuntimeError:  # grpc reports a failed bind this way; its text names the path
        raise SocketError("the socket cannot be bound") from None
    finally:
        os.umask(previous)
    if bound == 0:
        raise SocketError("the socket cannot be bound")
    try:
        created = os.lstat(path)
    except OSError:
        created = None  # verify_socket reports it
    try:
        verify_socket(path)
    except SocketError:
        _remove_if_same(path, created)
        raise


def _address(path: str) -> str:
    """The address grpc is given. grpc reads `unix:` addresses as URIs and percent-decodes
    them, so a literal `%` is escaped to bind the exact configured path."""
    return "unix:" + path.replace("%", "%25")


def _remove_if_same(path: str, created: os.stat_result | None) -> None:
    """Removes the socket at `path` only if it is still the file `created` describes."""
    if created is None:
        return
    try:
        now = os.lstat(path)
        if stat.S_ISSOCK(now.st_mode) and (now.st_dev, now.st_ino) == (created.st_dev, created.st_ino):
            os.unlink(path)
    except OSError:
        pass


def remove_socket(path: str) -> None:
    """Removes the server's own socket on a clean stop; anything else at `path` is left alone."""
    try:
        info = os.lstat(path)
        if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid():
            os.unlink(path)
    except (FileNotFoundError, NotADirectoryError):
        pass
