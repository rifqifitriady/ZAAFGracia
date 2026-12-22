"""Loads the plugins under `plugin_dir` once, at start (C4 spec section 14).

Each plugin is a directory `<plugin_dir>/<id>/` holding `manifest.json` and
`plugin.py`. The code is trusted administrator code and runs in this process
without a sandbox; what the loader refuses is a layout an attacker could use to
swap it: a symbolic link, a file that is not a plain file, a path another user
can write. A plugin that cannot be loaded stops the server (nothing is served
half-loaded), and a plugin is never reloaded while the server runs.
"""

from __future__ import annotations

import inspect
import logging
import os
import re
import stat
import types
from dataclasses import dataclass

from gateway_plugin_sdk.hook import BEFORE_UPSTREAM, Handler, hook_of

from .manifest import MAX_MANIFEST_BYTES, Manifest, ManifestError, parse_manifest

log = logging.getLogger("gateway_plugin_server.loader")

MAX_PLUGIN_BYTES = 1048576
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9-]{0,62}$")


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


def _check_entry(path: str, label: str, plugin: str, want_dir: bool) -> os.stat_result:
    try:
        info = os.lstat(path)
    except OSError as error:
        raise PluginLoadError(plugin, f"{label} cannot be read ({error.strerror})") from error
    if stat.S_ISLNK(info.st_mode):
        raise PluginLoadError(plugin, f"{label} is a symbolic link")
    if not (stat.S_ISDIR(info.st_mode) if want_dir else stat.S_ISREG(info.st_mode)):
        raise PluginLoadError(plugin, f"{label} is not a {'directory' if want_dir else 'regular file'}")
    if info.st_mode & 0o022:
        raise PluginLoadError(plugin, f"{label} is writable by its group or by others")
    return info


def _read(path: str, label: str, plugin: str, limit: int) -> bytes:
    info = _check_entry(path, label, plugin, want_dir=False)
    if info.st_size > limit:
        raise PluginLoadError(plugin, f"{label} is larger than {limit} bytes")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        return handle.read(limit + 1)


def _handler_of(module: types.ModuleType, plugin: str) -> Handler:
    found: list[Handler] = []
    for value in vars(module).values():
        if callable(value) and hook_of(value) == BEFORE_UPSTREAM and not any(value is seen for seen in found):
            found.append(value)
    if len(found) != 1:
        raise PluginLoadError(plugin, f"plugin.py must define exactly one @before_upstream handler (found {len(found)})")
    if not inspect.iscoroutinefunction(found[0]):
        raise PluginLoadError(plugin, "the before_upstream handler must be an `async def`")
    return found[0]


def load_plugin(directory: str, name: str) -> LoadedPlugin:
    """Loads `<directory>/<name>`; `name` is the plugin's id."""
    root = os.path.join(directory, name)
    _check_entry(root, "the plugin directory", name, want_dir=True)
    try:
        manifest = parse_manifest(_read(os.path.join(root, "manifest.json"), "manifest.json", name, MAX_MANIFEST_BYTES))
    except ManifestError as error:
        raise PluginLoadError(name, str(error)) from error
    if manifest.id != name:
        raise PluginLoadError(name, "the directory name must equal the manifest id")
    path = os.path.join(root, "plugin.py")
    source = _read(path, "plugin.py", name, MAX_PLUGIN_BYTES)
    module = types.ModuleType("gateway_plugin_" + name.replace("-", "_"))
    module.__file__ = path
    try:
        exec(compile(source, path, "exec"), module.__dict__)  # trusted administrator code
    except (Exception, SystemExit) as error:
        raise PluginLoadError(name, f"plugin.py failed to load ({type(error).__name__}: {error})") from error
    return LoadedPlugin(manifest, _handler_of(module, name))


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
    if info.st_mode & 0o022:
        raise PluginLoadError("-", "plugin_dir is writable by its group or by others")
    loaded: dict[str, LoadedPlugin] = {}
    for name in sorted(os.listdir(root)):
        if name.startswith("."):
            continue
        if not _IDENTIFIER.match(name):
            raise PluginLoadError(name, "a plugin directory name is a lowercase identifier")
        loaded[name] = load_plugin(root, name)
        log.info("plugin_loaded name=%s version=%s", name, loaded[name].manifest.version)
    if not loaded:
        log.warning("plugin_dir holds no plugin")
    return loaded
