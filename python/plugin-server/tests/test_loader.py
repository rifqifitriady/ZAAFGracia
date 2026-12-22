"""The plugin loader (C4 spec section 14)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from gateway_plugin_server.loader import PluginLoadError, load_plugin, load_plugins

MANIFEST = {
    "id": "demo",
    "version": "1.2.3",
    "sdk_version": "gateway.python/v1",
    "entrypoint": "plugin.py",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "config_schema": {"type": "object"},
}
CODE = """
from gateway_plugin_sdk import Continue, before_upstream

@before_upstream
async def handle(request):
    return Continue()
"""


def make(root: Path, name: str = "demo", code: str = CODE, manifest: dict | None = None) -> Path:
    directory = root / name
    directory.mkdir()
    (directory / "manifest.json").write_text(json.dumps(manifest or {**MANIFEST, "id": name}))
    (directory / "plugin.py").write_text(code)
    # The test must not depend on the umask of whoever runs it.
    os.chmod(directory, 0o755)
    os.chmod(directory / "manifest.json", 0o644)
    os.chmod(directory / "plugin.py", 0o644)
    return directory


def test_a_plugin_is_loaded_with_its_manifest_and_handler(tmp_path: Path) -> None:
    make(tmp_path)
    loaded = load_plugins(str(tmp_path))
    assert list(loaded) == ["demo"]
    assert loaded["demo"].manifest.version == "1.2.3"
    assert loaded["demo"].handler.__name__ == "handle"


def test_the_plugin_dir_may_be_reached_through_a_link_but_nothing_below_it(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    make(real)
    link = tmp_path / "current"
    link.symlink_to(real)
    assert list(load_plugins(str(link))) == ["demo"]
    (real / "other").symlink_to(real / "demo")
    with pytest.raises(PluginLoadError, match="symbolic link"):
        load_plugins(str(link))


def test_hidden_entries_are_ignored_and_other_names_are_refused(tmp_path: Path) -> None:
    make(tmp_path)
    (tmp_path / ".git").mkdir()
    assert list(load_plugins(str(tmp_path))) == ["demo"]
    (tmp_path / "Bad_Name").mkdir()
    with pytest.raises(PluginLoadError, match="lowercase identifier"):
        load_plugins(str(tmp_path))


def test_an_empty_plugin_dir_starts_with_a_warning_and_a_missing_one_does_not(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert load_plugins(str(tmp_path)) == {}
    assert "holds no plugin" in caplog.text
    with pytest.raises(PluginLoadError, match="cannot be read"):
        load_plugins(str(tmp_path / "missing"))
    (tmp_path / "file").write_text("x")
    with pytest.raises(PluginLoadError, match="not a directory"):
        load_plugins(str(tmp_path / "file"))


@pytest.mark.parametrize("target", ["plugin.py", "manifest.json"])
def test_a_symlinked_file_is_refused(tmp_path: Path, target: str) -> None:
    directory = make(tmp_path)
    real = tmp_path / "elsewhere"
    real.write_text((directory / target).read_text())
    (directory / target).unlink()
    (directory / target).symlink_to(real)
    with pytest.raises(PluginLoadError, match="symbolic link"):
        load_plugin(str(tmp_path), "demo")


def test_a_file_or_directory_others_can_write_is_refused(tmp_path: Path) -> None:
    directory = make(tmp_path)
    os.chmod(directory / "plugin.py", 0o664)
    with pytest.raises(PluginLoadError, match="writable"):
        load_plugin(str(tmp_path), "demo")
    os.chmod(directory / "plugin.py", 0o644)
    os.chmod(directory, 0o775)
    with pytest.raises(PluginLoadError, match="writable"):
        load_plugin(str(tmp_path), "demo")
    os.chmod(directory, 0o755)
    os.chmod(tmp_path, 0o777)
    with pytest.raises(PluginLoadError, match="plugin_dir is writable"):
        load_plugins(str(tmp_path))
    os.chmod(tmp_path, 0o755)


def test_a_missing_file_or_a_directory_name_that_differs_from_the_id_is_refused(tmp_path: Path) -> None:
    directory = make(tmp_path)
    (directory / "plugin.py").unlink()
    with pytest.raises(PluginLoadError, match="cannot be read"):
        load_plugin(str(tmp_path), "demo")
    make(tmp_path, "other", manifest={**MANIFEST, "id": "demo"})
    with pytest.raises(PluginLoadError, match="must equal the manifest id"):
        load_plugin(str(tmp_path), "other")


def test_a_manifest_problem_is_reported_with_the_plugin_name(tmp_path: Path) -> None:
    make(tmp_path, manifest={**MANIFEST, "sdk_version": "gateway.lua/v1"})
    with pytest.raises(PluginLoadError, match=r"plugin 'demo'.*sdk_version"):
        load_plugin(str(tmp_path), "demo")


def test_a_synchronous_handler_is_refused_at_load(tmp_path: Path) -> None:
    code = "from gateway_plugin_sdk import Continue, before_upstream\n@before_upstream\ndef handle(request):\n    return Continue()\n"
    make(tmp_path, code=code)
    with pytest.raises(PluginLoadError, match="must be an `async def`"):
        load_plugin(str(tmp_path), "demo")


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("x = 1\n", "exactly one"),
        (CODE + CODE.replace("handle", "handle2"), "exactly one"),
        ("raise RuntimeError('boom')\n", r"failed to load \(RuntimeError: boom\)"),
        ("def broken(:\n", r"failed to load \(SyntaxError"),
        ("import sys\nsys.exit(3)\n", r"failed to load \(SystemExit"),
    ],
)
def test_a_plugin_that_does_not_define_one_handler_or_fails_on_import_is_refused(tmp_path: Path, code: str, message: str) -> None:
    make(tmp_path, code=code)
    with pytest.raises(PluginLoadError, match=message):
        load_plugin(str(tmp_path), "demo")


def test_one_handler_under_two_names_counts_once(tmp_path: Path) -> None:
    make(tmp_path, code=CODE + "alias = handle\n")
    assert load_plugin(str(tmp_path), "demo").handler.__name__ == "handle"


def test_a_plugin_that_is_too_large_is_refused(tmp_path: Path) -> None:
    make(tmp_path, code=CODE + "#" + "x" * 1048576)
    with pytest.raises(PluginLoadError, match="larger than"):
        load_plugin(str(tmp_path), "demo")
