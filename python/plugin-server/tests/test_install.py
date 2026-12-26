"""The installer, uninstaller and packager for the plugin server (C4 spec section 5.4), driven without root.

The shell dry-run test runs the real install.sh against stubs in a scratch directory; the uninstaller is run the
same way here, and package.sh is run with a stub `tar` that keeps the staged tree so its contents can be listed.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from gateway_plugin_server.config import parse_config

REPO = Path(__file__).resolve().parents[3]
DEPLOY = REPO / "deploy"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def run(cmd: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, env=env, check=False, timeout=120)


def test_the_install_dry_run_passes() -> None:
    result = run(["bash", str(DEPLOY / "tests" / "install-managed-dryrun.sh")])
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert lines[-1] == "install.sh dry-run: all checks passed"
    for scenario in (
        "== --with-python-plugins: venv, seeded server.json, check before the switch, units, plugin server restarted first",
        "== a failed plugin check stops the upgrade: current stays on the old release, which is untouched, and nothing restarts",
        "== an upgrade to a NEW version leaves the old release as it was and moves current",
        "== the release that is current is never rebuilt: a changed lock, a changed server source or another interpreter is refused (exit 4)",
        "== a failed plugin server restart does not skip the gatewayd restart; both are reported and the exit is non-zero",
        "== an existing gateway-plugin user that is in group gateway is refused (exit 3) before anything moves",
        "== python3 older than 3.12 stops the install before anything moves (exit 3)",
        "== --managed --with-python-plugins: plugin unit, plugin check and the drop-in of the managed unit; no standalone unit",
        "== a bootstrap file that lists the plugin socket directory is checked after the installer created it; no hint then",
        "== managed upgrade with the plugin server: the plugin server is restarted before the managed unit",
        "== a failed plugin server restart does not skip the managed restart; both are reported and the exit is non-zero",
        "== --managed --with-python-plugins --no-start: units and drop-in installed, nothing restarted",
        "== a managed tarball without the managed drop-in stops the install (exit 3)",
    ):
        assert scenario in lines


def test_the_scripts_parse_and_are_executable() -> None:
    for name in ("vm/install.sh", "vm/uninstall.sh", "package.sh", "tests/install-managed-dryrun.sh", "tests/plugin-managed-smoke.sh"):
        path = DEPLOY / name
        assert run(["bash", "-n", str(path)]).returncode == 0, name
        assert path.stat().st_mode & stat.S_IXUSR, name


def test_the_seed_configuration_is_valid_and_matches_the_gateway_example() -> None:
    seed = json.loads((DEPLOY / "vm" / "plugin-server.json").read_text())
    config = parse_config(seed)
    example = json.loads((REPO / "examples" / "standalone" / "gateway-python.json").read_text())
    server = example["spec"]["plugin_servers"][0]
    assert config.socket_path == server["socket_path"]
    # The seed points into the release, so an operator keeps their own plugins elsewhere.
    assert config.plugin_dir == "/opt/zaaf-gracia/current/plugins/python"
    assert config.max_in_flight == server["max_in_flight"]


def test_the_seed_does_not_leave_the_defaults_to_chance() -> None:
    seed = json.loads((DEPLOY / "vm" / "plugin-server.json").read_text())
    assert set(seed) == {"socket_path", "plugin_dir", "max_in_flight", "max_request_bytes", "max_response_bytes"}


def test_the_installer_never_adds_the_plugin_user_to_the_gateway_group() -> None:
    text = (DEPLOY / "vm" / "install.sh").read_text()
    assert "usermod" not in text
    assert "--groups" not in text
    assert "--gid \"$PLUGIN_USER\"" in text


def test_the_installer_installs_only_hash_checked_requirements() -> None:
    text = (DEPLOY / "vm" / "install.sh").read_text()
    assert "--require-hashes --only-binary=:all:" in text
    assert "--no-deps --no-build-isolation" in text
    assert "curl" not in text


def _stubbed_env(sandbox: Path, names: list[str], body: str) -> dict[str, str]:
    stubs = sandbox / "stubs"
    stubs.mkdir(exist_ok=True)
    for name in names:
        path = stubs / name
        path.write_text(body.replace("@NAME@", name))
        path.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{stubs}:{env['PATH']}"
    env["CALLS"] = str(sandbox / "calls.log")
    return env


def _uninstall(tmp_path: Path, args: list[str], extra_dropin: bool = False) -> list[str]:
    script = (DEPLOY / "vm" / "uninstall.sh").read_text()
    script = (
        script.replace("/opt/zaaf-gracia", f"{tmp_path}/opt")
        .replace("/etc/systemd/system", f"{tmp_path}/units")
        .replace("/run/gateway-plugin", f"{tmp_path}/run-plugin")
        .replace("/etc/gateway", f"{tmp_path}/etc")
        .replace("/var/lib/gateway", f"{tmp_path}/state")
        .replace("$EUID -ne 0", "0 -ne 0")
    )
    assert "/run/gateway-plugin" not in script and "/etc/gateway" not in script and "/opt/zaaf-gracia" not in script
    (tmp_path / "units" / "gatewayd.service.d").mkdir(parents=True)
    (tmp_path / "units" / "gatewayd-managed.service.d").mkdir()
    for unit in (
        "gatewayd.service",
        "gateway-plugin.service",
        "gatewayd.service.d/python-plugins.conf",
        "gatewayd-managed.service",
        "gatewayd-managed.service.d/python-plugins.conf",
    ):
        (tmp_path / "units" / unit).write_text("x\n")
    (tmp_path / "units" / "gateway-plugin.service.d").mkdir()
    (tmp_path / "units" / "gateway-plugin.service.d" / "network.conf").write_text("x\n")
    if extra_dropin:
        (tmp_path / "units" / "gatewayd.service.d" / "operator.conf").write_text("x\n")
        (tmp_path / "units" / "gatewayd-managed.service.d" / "operator.conf").write_text("x\n")
    (tmp_path / "opt").mkdir()
    (tmp_path / "run-plugin").mkdir()
    (tmp_path / "etc-plugin").mkdir()
    (tmp_path / "etc").mkdir()
    runner = tmp_path / "uninstall.sh"
    runner.write_text(script)
    env = _stubbed_env(tmp_path, ["systemctl", "getent", "userdel", "groupdel"], '#!/bin/sh\necho "@NAME@ $*" >>"$CALLS"\nexit 0\n')
    result = run(["bash", str(runner), *args], env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    return (tmp_path / "calls.log").read_text().splitlines()


def test_uninstall_removes_the_units_and_keeps_configuration_and_users(tmp_path: Path) -> None:
    calls = _uninstall(tmp_path, [])
    units = tmp_path / "units"
    assert not (units / "gatewayd.service").exists()
    assert not (units / "gateway-plugin.service").exists()
    assert not (units / "gatewayd.service.d").exists()
    assert not (units / "gatewayd-managed.service").exists()
    assert not (units / "gatewayd-managed.service.d").exists()
    assert "systemctl disable --now gatewayd-managed.service" in calls
    assert not (tmp_path / "run-plugin").exists()
    assert not (tmp_path / "opt").exists()
    assert (tmp_path / "etc").exists() and (tmp_path / "etc-plugin").exists()
    assert "systemctl disable --now gateway-plugin.service" in calls
    assert not any(call.startswith(("userdel", "groupdel")) for call in calls)
    # The operator's own network drop-in is configuration: it stays unless --purge.
    assert (units / "gateway-plugin.service.d" / "network.conf").exists()


def test_uninstall_purge_removes_configuration_and_both_users_and_groups(tmp_path: Path) -> None:
    calls = _uninstall(tmp_path, ["--purge"])
    assert not (tmp_path / "etc").exists()
    assert not (tmp_path / "etc-plugin").exists()
    assert not (tmp_path / "units" / "gateway-plugin.service.d").exists()
    for expected in ("userdel gateway", "groupdel gateway", "userdel gateway-plugin", "groupdel gateway-plugin"):
        assert expected in calls


def test_package_stages_the_plugin_server_files(tmp_path: Path) -> None:
    # A stub tar keeps the staged tree (the real one needs GNU tar); package.sh only needs gzip after it.
    keep = tmp_path / "staged"
    env = _stubbed_env(
        tmp_path,
        ["tar"],
        '#!/bin/sh\nwhile [ "$1" != -C ]; do shift; done\ncp -R "$2/$5" "$KEEP"\n',
    )
    env["KEEP"] = str(keep)
    binary = tmp_path / "gatewayd"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    result = run(["bash", str(DEPLOY / "package.sh"), "0.2.0", "amd64", str(binary), str(tmp_path / "out")], env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    files = {str(p.relative_to(keep)) for p in keep.rglob("*") if p.is_file()}
    for expected in (
        "deploy/vm/gateway-plugin.service",
        "deploy/vm/plugin-server.json",
        "deploy/vm/gatewayd.service.d/python-plugins.conf",
        "deploy/vm/gatewayd-managed.service.d/python-plugins.conf",
        "python/plugin-server/pyproject.toml",
        "python/plugin-server/README.md",
        "python/plugin-server/requirements.lock",
        "python/plugin-server/src/gateway_plugin_server/server.py",
        "python/plugin-server/src/gateway_plugin_sdk/hook.py",
        "plugins/python/add-header/plugin.py",
        "plugins/python/tier/manifest.json",
        "deploy/vm/install.sh",
    ):
        assert expected in files, expected
    assert not any("__pycache__" in f or ".egg-info" in f for f in files)
    # Tests, the dev lock and the build-only inputs stay out of the tarball.
    assert not any(f.startswith("python/plugin-server/tests") for f in files)
    assert "python/plugin-server/requirements-dev.lock" not in files


def test_uninstall_purge_keeps_a_drop_in_it_did_not_install(tmp_path: Path) -> None:
    _uninstall(tmp_path, ["--purge"], extra_dropin=True)
    dropins = tmp_path / "units" / "gatewayd.service.d"
    assert not (dropins / "python-plugins.conf").exists()
    assert (dropins / "operator.conf").exists()
    managed = tmp_path / "units" / "gatewayd-managed.service.d"
    assert not (managed / "python-plugins.conf").exists()
    assert (managed / "operator.conf").exists()


def test_package_leaves_no_partial_tarball_when_tar_fails(tmp_path: Path) -> None:
    env = _stubbed_env(
        tmp_path,
        ["tar"],
        '#!/bin/sh\necho "tar: Option --sort=name is not supported" >&2\nexit 1\n',
    )
    binary = tmp_path / "gatewayd"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    out = tmp_path / "out"
    result = run(["bash", str(DEPLOY / "package.sh"), "0.2.0", "amd64", str(binary), str(out)], env=env)
    assert result.returncode != 0
    assert "--sort=name is not supported" in result.stderr
    assert not list(out.glob("*"))


def test_the_plugin_server_workflow_runs_on_deploy_changes() -> None:
    text = (REPO / ".github" / "workflows" / "plugin-server.yml").read_text()
    head = text.split("concurrency:")[0]
    assert head.count('- "deploy/**"') == 2  # push and pull_request
