"""The plugin loader (C4 spec section 14)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from gateway_plugin_server import loader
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
    os.chmod(real, 0o755)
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


def test_an_ownership_refusal_states_the_rule_the_installer_must_meet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = make(tmp_path)
    os.chmod(directory / "plugin.py", 0o664)
    with pytest.raises(PluginLoadError) as writable:
        load_plugin(str(tmp_path), "demo")
    rule = "must be owned by root or by the server user and must not be writable by its group or by others"
    assert rule in str(writable.value)
    os.chmod(directory / "plugin.py", 0o644)
    monkeypatch.setattr(loader.os, "geteuid", lambda: os.stat(tmp_path).st_uid + 1)
    if os.stat(tmp_path).st_uid != 0:
        with pytest.raises(PluginLoadError) as owned:
            load_plugins(str(tmp_path))
        assert rule in str(owned.value)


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
        ("raise RuntimeError('boom')\n", r"failed to load \(RuntimeError at line 1\)"),
        ("def broken(:\n", r"failed to load \(SyntaxError: .+ at line 1\)"),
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


def test_a_name_that_is_not_an_identifier_never_reaches_the_file_system(tmp_path: Path) -> None:
    make(tmp_path)
    for name in ("../demo", "demo/../demo", "/demo", "Demo", "", ".demo", "demo\n"):
        with pytest.raises(PluginLoadError, match="lowercase identifier"):
            load_plugin(str(tmp_path), name)


def test_a_hostile_directory_name_is_shown_short_and_on_one_line(tmp_path: Path) -> None:
    make(tmp_path)
    (tmp_path / ("A\nsecond line " + "z" * 200)).mkdir()
    with pytest.raises(PluginLoadError, match="lowercase identifier") as error:
        load_plugins(str(tmp_path))
    assert len(str(error.value)) < 300
    assert "\n" not in str(error.value)


def test_a_file_in_plugin_dir_under_a_valid_name_is_not_a_plugin(tmp_path: Path) -> None:
    (tmp_path / "demo").write_text("x")
    with pytest.raises(PluginLoadError, match="not a directory"):
        load_plugins(str(tmp_path))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_pipe_in_place_of_the_plugin_is_refused_without_opening_it(tmp_path: Path) -> None:
    directory = make(tmp_path)
    (directory / "plugin.py").unlink()
    os.mkfifo(directory / "plugin.py", 0o644)
    with pytest.raises(PluginLoadError, match="not a regular file"):
        load_plugin(str(tmp_path), "demo")


@pytest.mark.skipif(os.geteuid() == 0, reason="root owns everything the loader accepts")
def test_a_file_owned_by_another_user_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make(tmp_path)
    monkeypatch.setattr(loader.os, "geteuid", lambda: os.stat(tmp_path).st_uid + 1)
    with pytest.raises(PluginLoadError, match="owned by another user"):
        load_plugins(str(tmp_path))


def test_a_file_swapped_for_a_link_after_the_check_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = make(tmp_path)
    elsewhere = tmp_path / "elsewhere.py"
    elsewhere.write_text("raise SystemExit(9)\n")
    real_open = os.open

    def swapping_open(path, flags, *args):  # noqa: ANN001, ANN002, ANN202
        if str(path).endswith("plugin.py"):
            (directory / "plugin.py").unlink()
            (directory / "plugin.py").symlink_to(elsewhere)
        return real_open(path, flags, *args)

    monkeypatch.setattr(loader.os, "open", swapping_open)
    with pytest.raises(PluginLoadError, match="symbolic link"):
        load_plugin(str(tmp_path), "demo")


def test_a_file_that_grows_past_the_limit_while_it_is_read_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = make(tmp_path)
    monkeypatch.setattr(loader, "MAX_PLUGIN_BYTES", len(CODE) - 1)
    real_fstat = os.fstat

    def small_fstat(fd):  # noqa: ANN001, ANN202
        info = real_fstat(fd)
        return os.stat_result((info.st_mode, info.st_ino, info.st_dev, info.st_nlink, info.st_uid, info.st_gid, 0, 0, 0, 0))

    monkeypatch.setattr(loader.os, "fstat", small_fstat)
    with pytest.raises(PluginLoadError, match="larger than"):
        load_plugin(str(tmp_path), "demo")
    assert (directory / "plugin.py").stat().st_size >= len(CODE)


def test_a_manifest_that_is_too_large_is_refused(tmp_path: Path) -> None:
    directory = make(tmp_path)
    (directory / "manifest.json").write_text(" " * 70000)
    with pytest.raises(PluginLoadError, match="manifest.json is larger than"):
        load_plugin(str(tmp_path), "demo")


MARKER = "SECRET-MARKER-9f3a"


@pytest.mark.parametrize(
    "code",
    [
        f"raise RuntimeError('{MARKER}' * 100 + '\\nsecond line')\n",
        f"raise KeyError('{MARKER}')\n",
        f"value = '{MARKER}'\nint(value)\n",
        f"class Leaky(Exception):\n    pass\nraise Leaky('{MARKER}')\n",
        f"raise SystemExit('{MARKER}')\n",
        f"raise ImportError('{MARKER}')\n",
    ],
)
def test_the_text_a_plugin_puts_in_its_exception_never_reaches_the_load_error(tmp_path: Path, code: str) -> None:
    make(tmp_path, code="\n" + code)
    with pytest.raises(PluginLoadError, match=r"failed to load \(\w+( at line \d+)?\)|failed to load \(ImportError") as error:
        load_plugin(str(tmp_path), "demo")
    assert MARKER not in str(error.value) and MARKER not in error.value.reason
    assert len(str(error.value)) < 400 and "\n" not in str(error.value)


def test_a_failure_names_the_exception_class_and_the_line_in_plugin_py(tmp_path: Path) -> None:
    make(tmp_path, code="import os\n\n\nraise ValueError('x')\n")
    with pytest.raises(PluginLoadError, match=r"failed to load \(ValueError at line 4\)"):
        load_plugin(str(tmp_path), "demo")


def test_a_missing_module_is_named_because_the_interpreter_wrote_that_text(tmp_path: Path) -> None:
    make(tmp_path, code="import os\nimport not_installed_anywhere_xyz\n")
    with pytest.raises(PluginLoadError, match=r"failed to load \(ModuleNotFoundError: not_installed_anywhere_xyz at line 2\)"):
        load_plugin(str(tmp_path), "demo")


def test_a_syntax_error_keeps_the_interpreters_message_and_line_but_no_source(tmp_path: Path) -> None:
    make(tmp_path, code="x = 1\nvalue = 'TOPSECRETTEXT' $\n")
    with pytest.raises(PluginLoadError, match=r"failed to load \(SyntaxError: .+ at line 2\)") as error:
        load_plugin(str(tmp_path), "demo")
    assert "TOPSECRETTEXT" not in str(error.value)


def test_the_source_is_not_part_of_a_syntax_error(tmp_path: Path) -> None:
    make(tmp_path, code="value = 'TOPSECRETTEXT' $\n")
    with pytest.raises(PluginLoadError, match="SyntaxError") as error:
        load_plugin(str(tmp_path), "demo")
    assert "TOPSECRETTEXT" not in str(error.value)


def test_a_nul_byte_in_the_source_is_a_load_error(tmp_path: Path) -> None:
    make(tmp_path, code=CODE + "\x00\n")
    with pytest.raises(PluginLoadError, match="failed to load"):
        load_plugin(str(tmp_path), "demo")


def test_a_plugin_runs_under_its_own_module_name_that_cannot_clash_with_the_sdk(tmp_path: Path) -> None:
    before = sys.modules["gateway_plugin_sdk"]
    make(tmp_path, "sdk")
    make(tmp_path, "server")
    loaded = load_plugins(str(tmp_path))
    assert sys.modules["gateway_plugin_sdk"] is before
    assert loaded["sdk"].handler.__module__ == "_gateway_plugin__sdk"
    assert loaded["server"].handler.__module__ == "_gateway_plugin__server"
    assert sys.modules["_gateway_plugin__sdk"].__file__.endswith("plugin.py")


def test_a_plugin_that_fails_to_load_leaves_no_module_behind(tmp_path: Path) -> None:
    make(tmp_path, code="raise RuntimeError('boom')\n")
    with pytest.raises(PluginLoadError):
        load_plugin(str(tmp_path), "demo")
    assert "_gateway_plugin__demo" not in sys.modules


def test_a_dataclass_in_a_plugin_works_with_deferred_annotations(tmp_path: Path) -> None:
    code = "from __future__ import annotations\nfrom dataclasses import dataclass\n@dataclass\nclass Box:\n    size: int = 1\n" + CODE
    make(tmp_path, code=code)
    assert load_plugin(str(tmp_path), "demo").handler.__name__ == "handle"


def test_a_callable_object_with_an_async_call_is_a_handler(tmp_path: Path) -> None:
    code = (
        "from gateway_plugin_sdk import Continue, before_upstream\n"
        "class Hook:\n"
        "    async def __call__(self, request):\n"
        "        return Continue()\n"
        "handle = before_upstream(Hook())\n"
    )
    make(tmp_path, code=code)
    assert type(load_plugin(str(tmp_path), "demo").handler).__name__ == "Hook"


def test_a_bound_method_under_two_names_counts_once(tmp_path: Path) -> None:
    code = (
        "from gateway_plugin_sdk import Continue, before_upstream\n"
        "class Hook:\n"
        "    @before_upstream\n"
        "    async def handle(self, request):\n"
        "        return Continue()\n"
        "one = Hook().handle\n"
        "two = one\n"
        "three = one.__self__.handle\n"
    )
    make(tmp_path, code=code)
    assert load_plugin(str(tmp_path), "demo").handler.__name__ == "handle"


def test_a_handler_marked_by_hand_that_is_synchronous_is_refused(tmp_path: Path) -> None:
    code = "def handle(request):\n    return None\nhandle.__gateway_hook__ = 'before_upstream'\n"
    make(tmp_path, code=code)
    with pytest.raises(PluginLoadError, match="must be an `async def`"):
        load_plugin(str(tmp_path), "demo")


def test_plugins_are_returned_sorted_by_name(tmp_path: Path) -> None:
    for name in ("zeta", "alpha", "mid-1"):
        make(tmp_path, name)
    assert list(load_plugins(str(tmp_path))) == ["alpha", "mid-1", "zeta"]


def test_the_error_carries_the_plugin_and_the_reason(tmp_path: Path) -> None:
    with pytest.raises(PluginLoadError) as error:
        load_plugins(str(tmp_path / "missing"))
    assert error.value.plugin == "-"
    assert error.value.reason.startswith("plugin_dir cannot be read")


def test_a_plugin_without_the_future_import_sees_real_annotations(tmp_path: Path) -> None:
    code = CODE + "def typed(x: int) -> str:\n    return ''\nANNOTATIONS = typed.__annotations__\n"
    make(tmp_path, code=code)
    handler = load_plugin(str(tmp_path), "demo").handler
    assert handler.__globals__["ANNOTATIONS"] == {"x": int, "return": str}  # type: ignore[attr-defined]


def test_an_exception_that_cannot_be_printed_is_still_a_load_error(tmp_path: Path) -> None:
    code = "class Odd(Exception):\n    def __str__(self):\n        raise ValueError('no')\nraise Odd()\n"
    make(tmp_path, code=code)
    with pytest.raises(PluginLoadError, match=r"failed to load \(Odd") as error:
        load_plugin(str(tmp_path), "demo")
    assert len(str(error.value)) < 400
    assert "_gateway_plugin__demo" not in sys.modules


def test_a_cancellation_at_import_is_a_load_error(tmp_path: Path) -> None:
    make(tmp_path, code="import asyncio\nraise asyncio.CancelledError()\n")
    with pytest.raises(PluginLoadError, match=r"failed to load \(CancelledError"):
        load_plugin(str(tmp_path), "demo")
    assert "_gateway_plugin__demo" not in sys.modules


def test_an_interrupt_at_import_passes_but_leaves_no_module_behind(tmp_path: Path) -> None:
    make(tmp_path, code="raise KeyboardInterrupt()\n")
    with pytest.raises(KeyboardInterrupt):
        load_plugin(str(tmp_path), "demo")
    assert "_gateway_plugin__demo" not in sys.modules


def test_a_module_value_that_fails_when_inspected_is_a_load_error(tmp_path: Path) -> None:
    code = (
        "class Hostile:\n"
        "    def __call__(self):\n"
        "        return None\n"
        "    def __getattr__(self, name):\n"
        "        raise RuntimeError('hostile ' + 'x' * 1000)\n"
        "hostile = Hostile()\n"
    ) + CODE
    make(tmp_path, code=code)
    with pytest.raises(PluginLoadError, match=r"cannot be inspected \(RuntimeError\)") as error:
        load_plugin(str(tmp_path), "demo")
    assert len(str(error.value)) < 400
    assert "_gateway_plugin__demo" not in sys.modules


def test_the_load_error_does_not_carry_the_plugins_own_exception(tmp_path: Path) -> None:
    make(tmp_path, code="raise RuntimeError('x' * 1000)\n")
    with pytest.raises(PluginLoadError) as error:
        load_plugin(str(tmp_path), "demo")
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__


def test_a_different_file_opened_than_the_one_checked_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make(tmp_path)
    real_fstat = os.fstat

    def other_inode(fd):  # noqa: ANN001, ANN202
        info = real_fstat(fd)
        return os.stat_result((info.st_mode, info.st_ino + 1, info.st_dev, info.st_nlink, info.st_uid, info.st_gid, info.st_size, 0, 0, 0))

    monkeypatch.setattr(loader.os, "fstat", other_inode)
    with pytest.raises(PluginLoadError, match="changed while it was checked"):
        load_plugin(str(tmp_path), "demo")


def test_a_file_owned_by_another_user_is_refused_even_in_a_good_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make(tmp_path)
    real_fstat = os.fstat
    stranger = os.geteuid() + 1

    def foreign_owner(fd):  # noqa: ANN001, ANN202
        info = real_fstat(fd)
        return os.stat_result((info.st_mode, info.st_ino, info.st_dev, info.st_nlink, stranger, info.st_gid, info.st_size, 0, 0, 0))

    monkeypatch.setattr(loader.os, "fstat", foreign_owner)
    with pytest.raises(PluginLoadError, match="manifest.json is owned by another user"):
        load_plugin(str(tmp_path), "demo")


def test_the_code_that_runs_is_the_code_that_was_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = make(tmp_path)
    real_read = loader._read

    def read_then_change(path, label, plugin, limit):  # noqa: ANN001, ANN202
        data = real_read(path, label, plugin, limit)
        if label == "plugin.py":
            (directory / "plugin.py").write_text(CODE.replace("handle", "replaced"))
        return data

    monkeypatch.setattr(loader, "_read", read_then_change)
    assert load_plugin(str(tmp_path), "demo").handler.__name__ == "handle"
