"""Loads the plugins under `plugin_dir` once, at start (C4 spec section 14).

Each plugin is a directory `<plugin_dir>/<id>/` holding `manifest.json` and
`plugin.py`. The code is trusted administrator code and runs in this process
without a sandbox; what the loader refuses is a layout an attacker could use to
swap it: a symbolic link, a file that is not a plain file, a path another user
can write. A plugin that cannot be loaded stops the server (nothing is served
half-loaded), and a plugin is never reloaded while the server runs.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import stat
import sys
import types
from dataclasses import dataclass

from gateway_plugin_sdk.hook import BEFORE_UPSTREAM, Handler, _is_async, hook_of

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
    text = str(value)
    shown = "".join(c if " " <= c <= "~" else "?" for c in text[:limit])
    return shown + "..." if len(text) > limit else shown


def _check_mode(info: os.stat_result, label: str, plugin: str) -> None:
    """The owner is root or the user running the server, and nobody else can write."""
    if info.st_uid not in (0, os.geteuid()):
        raise PluginLoadError(plugin, f"{label} is owned by another user")
    if info.st_mode & 0o022:
        raise PluginLoadError(plugin, f"{label} is writable by its group or by others")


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


def _handler_of(module: types.ModuleType, plugin: str) -> Handler:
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
    if len(found) != 1:
        raise PluginLoadError(plugin, f"plugin.py must define exactly one @before_upstream handler (found {len(found)})")
    if not _is_async(found[0]):
        raise PluginLoadError(plugin, "the before_upstream handler must be an `async def`")
    return found[0]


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
    # Registered while the code runs (dataclasses and typing look a class's module up),
    # dropped again if it fails.
    sys.modules[module_name] = module
    try:
        exec(compile(source, path, "exec"), module.__dict__)  # trusted administrator code
    except (Exception, SystemExit) as error:
        sys.modules.pop(module_name, None)
        raise PluginLoadError(name, f"plugin.py failed to load ({type(error).__name__}: {_text(error)})") from error
    try:
        return LoadedPlugin(manifest, _handler_of(module, name))
    except PluginLoadError:
        sys.modules.pop(module_name, None)
        raise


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
