"""Loads the plugins under `plugin_dir` once, at start (C4 spec section 14).

Each plugin is a directory `<plugin_dir>/<id>/` holding `manifest.json` and
`plugin.py`. The code is trusted administrator code and runs in this process
without a sandbox; what the loader refuses is a layout an attacker could use to
swap it: a symbolic link, a file that is not a plain file, a path another user
can write. A plugin that cannot be loaded stops the server (nothing is served
half-loaded), and a plugin is never reloaded while the server runs.

What the loader requires of the install, and what stops the start:
- the plugin tree (plugin_dir, each plugin directory, `manifest.json`, `plugin.py`) is owned
  by root or by the user the server runs as, and is not writable by its group or by others;
- plugin_dir holds plugin directories only: any entry that is not hidden and is not a
  lowercase-identifier directory (a `README`, `lost+found` on a dedicated mount) stops the
  start, and so does one plugin that fails to load;
- every failure is a `PluginLoadError` whose message is short and holds no file content. The
  plugin's own exception is not chained to it, so the server logs the message, not a traceback.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import re
import stat
import sys
import traceback
import types
from dataclasses import dataclass

from gateway_plugin_sdk.hook import BEFORE_UPSTREAM, Handler, HandlerError, hook_of, is_async_handler

from .manifest import MAX_MANIFEST_BYTES, Manifest, ManifestError, parse_manifest

log = logging.getLogger("gateway_plugin_server.loader")

MAX_PLUGIN_BYTES = 1048576
_IDENTIFIER = re.compile(r"[a-z][a-z0-9-]{0,62}")
_MAX_TEXT = 200


class PluginLoadError(Exception):
    """A plugin cannot be loaded. The message names the plugin and the reason."""

    def __init__(self, plugin: str, reason: str) -> None:
        super().__init__(f"plugin {plugin!r}: {reason}")
        self.plugin = plugin
        self.reason = reason


@dataclass(frozen=True, slots=True)
class LoadedPlugin:
    manifest: Manifest
    handler: Handler


def _text(value: object, limit: int = _MAX_TEXT) -> str:
    """`value` as short, single-line, printable ASCII: names and messages that a plugin
    directory or a plugin chooses never put a long or multi-line text in an error."""
    try:
        text = str(value)
    except Exception:  # noqa: BLE001  an exception that cannot print itself
        text = "<unprintable>"
    shown = "".join(c if " " <= c <= "~" else "?" for c in text[:limit])
    return shown + "..." if len(text) > limit else shown


_OWNERSHIP_RULE = "the plugin tree must be owned by root or by the server user and must not be writable by its group or by others"


def _check_mode(info: os.stat_result, label: str, plugin: str) -> None:
    """The owner is root or the user running the server, and nobody else can write.
    The message states the rule, so `--check` tells an installer what to fix."""
    if info.st_uid not in (0, os.geteuid()):
        raise PluginLoadError(plugin, f"{label} is owned by another user ({_OWNERSHIP_RULE})")
    if info.st_mode & 0o022:
        raise PluginLoadError(plugin, f"{label} is writable by its group or by others ({_OWNERSHIP_RULE})")


def _check_dir(path: str, label: str, plugin: str) -> None:
    try:
        info = os.lstat(path)
    except OSError as error:
        raise PluginLoadError(plugin, f"{label} cannot be read ({error.strerror})") from error
    if stat.S_ISLNK(info.st_mode):
        raise PluginLoadError(plugin, f"{label} is a symbolic link")
    if not stat.S_ISDIR(info.st_mode):
        raise PluginLoadError(plugin, f"{label} is not a directory")
    _check_mode(info, label, plugin)


def _read(path: str, label: str, plugin: str, limit: int) -> bytes:
    """Reads a plain file the plugin directory owns. The path is checked with `lstat`,
    then the file that was opened is checked again through its descriptor: a swap
    in between (a link, another file) is refused instead of read."""
    try:
        before = os.lstat(path)
    except OSError as error:
        raise PluginLoadError(plugin, f"{label} cannot be read ({error.strerror})") from error
    if stat.S_ISLNK(before.st_mode):
        raise PluginLoadError(plugin, f"{label} is a symbolic link")
    if not stat.S_ISREG(before.st_mode):
        raise PluginLoadError(plugin, f"{label} is not a regular file")
    try:
        # O_NONBLOCK so that a pipe swapped in after the check cannot hang the start.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise PluginLoadError(plugin, f"{label} is a symbolic link") from error
        raise PluginLoadError(plugin, f"{label} cannot be read ({error.strerror})") from error
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino):
            raise PluginLoadError(plugin, f"{label} changed while it was checked")
        _check_mode(info, label, plugin)
        if info.st_size > limit:
            raise PluginLoadError(plugin, f"{label} is larger than {limit} bytes")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise PluginLoadError(plugin, f"{label} is larger than {limit} bytes")
    return data


def _handler_of(module: types.ModuleType) -> Handler | int:
    """The module's one handler, or how many were found when that is not one."""
    found: list[Handler] = []
    seen: set[tuple[int, int]] = set()
    for value in list(vars(module).values()):
        if not callable(value) or hook_of(value) != BEFORE_UPSTREAM:
            continue
        # Two names for one function, or two reads of one bound method, are one handler.
        key = (id(getattr(value, "__func__", value)), id(getattr(value, "__self__", None)))
        if key not in seen:
            seen.add(key)
            found.append(value)
    return found[0] if len(found) == 1 else len(found)


def _describe(error: BaseException, path: str) -> str:
    """What the load error says about a plugin's own exception: its class and the line in
    plugin.py, never the message (plugin code may build it from a file it just read, as
    `server.describe_failure` assumes too). The text stays only where the interpreter wrote it:
    the module name of an ImportError, the message and line of a SyntaxError and the fixed
    message of the SDK's own `HandlerError`. Plugin code is trusted: one that raises these with
    its own data would show that data (printable ASCII, cut short)."""
    kind = _text(type(error).__name__, 64)
    if isinstance(error, SyntaxError):
        return f"{kind}: {_text(error.msg)} at line {error.lineno}"
    if isinstance(error, HandlerError):
        return f"{kind}: {_text(error)}"
    line = None
    for frame, number in traceback.walk_tb(error.__traceback__):
        if frame.f_code.co_filename == path:
            line = number  # the innermost frame inside plugin.py
    where = f" at line {line}" if line is not None else ""
    if isinstance(error, ImportError) and isinstance(error.name, str):
        return f"{kind}: {_text(error.name, 100)}{where}"
    return f"{kind}{where}"


def _run(source: bytes, path: str, module: types.ModuleType, plugin: str) -> Handler:
    """Runs the plugin's code and picks its handler. Every ordinary failure, a
    cancellation and `SystemExit` included, is a load error that names the exception class
    and the line, not its message; an interrupt of the process (`KeyboardInterrupt`) passes."""
    try:
        # dont_inherit: this module's `from __future__` flags are not the plugin's.
        exec(compile(source, path, "exec", dont_inherit=True), module.__dict__)  # trusted administrator code
    except (Exception, SystemExit, asyncio.CancelledError) as error:
        raise PluginLoadError(plugin, f"plugin.py failed to load ({_describe(error, path)})") from None
    try:
        handler = _handler_of(module)
    except (Exception, asyncio.CancelledError) as error:
        raise PluginLoadError(plugin, f"plugin.py cannot be inspected ({_text(type(error).__name__, 64)})") from None
    if isinstance(handler, int):
        raise PluginLoadError(plugin, f"plugin.py must define exactly one @before_upstream handler (found {handler})")
    if not is_async_handler(handler):
        raise PluginLoadError(plugin, "the before_upstream handler must be an `async def`")
    return handler


def load_plugin(directory: str, name: str) -> LoadedPlugin:
    """Loads `<directory>/<name>`; `name` is the plugin's id."""
    if not _IDENTIFIER.fullmatch(name):
        raise PluginLoadError(_text(name, 64), "a plugin directory name must be a lowercase identifier")
    root = os.path.join(directory, name)
    _check_dir(root, "the plugin directory", name)
    try:
        manifest = parse_manifest(_read(os.path.join(root, "manifest.json"), "manifest.json", name, MAX_MANIFEST_BYTES))
    except ManifestError as error:
        raise PluginLoadError(name, str(error)) from error
    if manifest.id != name:
        raise PluginLoadError(name, "the directory name must equal the manifest id")
    path = os.path.join(root, "plugin.py")
    source = _read(path, "plugin.py", name, MAX_PLUGIN_BYTES)
    # A name no plugin id can produce for another module: ids hold no underscore, so this
    # never equals `gateway_plugin_sdk` or `gateway_plugin_server`.
    module_name = "_gateway_plugin__" + name.replace("-", "_")
    module = types.ModuleType(module_name)
    module.__file__ = path
    # Registered while the code runs (dataclasses and typing look a class's module up) and
    # kept only when the plugin loaded: whatever ends the load, the half-loaded module goes.
    sys.modules[module_name] = module
    loaded = False
    try:
        handler = _run(source, path, module, name)
        loaded = True
    finally:
        if not loaded:
            sys.modules.pop(module_name, None)
    return LoadedPlugin(manifest, handler)


def load_plugins(plugin_dir: str) -> dict[str, LoadedPlugin]:
    """Loads every plugin directory. The directory path is resolved once (it may sit
    behind the `current` release link); nothing below it may be a link."""
    root = os.path.realpath(plugin_dir)
    try:
        info = os.stat(root)
    except OSError as error:
        raise PluginLoadError("-", f"plugin_dir cannot be read ({error.strerror})") from error
    if not stat.S_ISDIR(info.st_mode):
        raise PluginLoadError("-", "plugin_dir is not a directory")
    _check_mode(info, "plugin_dir", "-")
    try:
        names = sorted(os.listdir(root))
    except OSError as error:
        raise PluginLoadError("-", f"plugin_dir cannot be read ({error.strerror})") from error
    loaded: dict[str, LoadedPlugin] = {}
    for name in names:
        if name.startswith("."):
            continue
        loaded[name] = load_plugin(root, name)
        log.info("plugin_loaded name=%s version=%s", name, loaded[name].manifest.version)
    if not loaded:
        log.warning("plugin_dir holds no plugin")
    return loaded
