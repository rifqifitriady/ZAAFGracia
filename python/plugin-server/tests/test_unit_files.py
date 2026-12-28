"""The systemd files match C4 spec sections 5.1 to 5.4 (static; the behaviour is checked on a Linux host)."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

VM = Path(__file__).resolve().parents[3] / "deploy" / "vm"


def parse(path: Path) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = {}
    current = ""
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            current = line.strip("[]")
            sections[current] = defaultdict(list)
        else:
            key, _, value = line.partition("=")
            sections[current][key].append(value)
    return sections


def test_the_plugin_unit_has_the_hardening_of_the_spec() -> None:
    service = parse(VM / "gateway-plugin.service")["Service"]
    single = {
        "Type": "notify",
        "User": "gateway-plugin",
        "Group": "gateway-plugin",
        "NoNewPrivileges": "yes",
        "CapabilityBoundingSet": "",
        "AmbientCapabilities": "",
        "ProtectSystem": "strict",
        "ProtectHome": "yes",
        "PrivateTmp": "yes",
        "PrivateDevices": "yes",
        "ProtectKernelTunables": "yes",
        "ProtectKernelModules": "yes",
        "ProtectControlGroups": "yes",
        "ProtectProc": "invisible",
        "ProcSubset": "pid",
        "RestrictSUIDSGID": "yes",
        "LockPersonality": "yes",
        "RestrictNamespaces": "yes",
        # The "-" makes a missing path no error: /run/gateway only exists once gatewayd runs.
        "InaccessiblePaths": "-/etc/gateway -/var/lib/gateway -/run/gateway",
        "RestrictAddressFamilies": "AF_UNIX",
        "IPAddressDeny": "any",
        "MemoryMax": "512M",
        "TasksMax": "64",
        "CPUQuota": "200%",
        "LimitNOFILE": "4096",
        "RuntimeDirectory": "gateway-plugin",
        "RuntimeDirectoryMode": "0750",
        "RuntimeDirectoryPreserve": "yes",
        "ConfigurationDirectory": "gateway-plugin",
        "ConfigurationDirectoryMode": "0750",
        "WatchdogSec": "10",
        "Restart": "on-failure",
        "RestartSec": "1",
    }
    for key, value in single.items():
        assert service[key] == [value], key
    assert service["SystemCallFilter"] == ["@system-service", "~@privileged @resources"]


def test_the_plugin_unit_does_not_do_what_the_spec_rules_out() -> None:
    sections = parse(VM / "gateway-plugin.service")
    service = sections["Service"]
    assert "MemoryDenyWriteExecute" not in service  # a lab-VM trial decides this later
    assert "SupplementaryGroups" not in service  # never join group gateway
    assert "ReadWritePaths" not in service and "ReadOnlyPaths" not in service
    assert "After" not in sections["Unit"] or "network.target" not in sections["Unit"]["After"][0]


def test_a_crash_loop_stops_after_ten_starts_in_a_minute() -> None:
    unit = parse(VM / "gateway-plugin.service")["Unit"]
    assert unit["StartLimitIntervalSec"] == ["60"] and unit["StartLimitBurst"] == ["10"]


def test_the_unit_runs_the_installed_server_and_checks_it_first() -> None:
    service = parse(VM / "gateway-plugin.service")["Service"]
    start = "/opt/zaaf-gracia/current/python/venv/bin/python -I -m gateway_plugin_server.main"
    assert service["ExecStart"] == [f"{start} --config /etc/gateway-plugin/server.json"]
    assert service["ExecStartPre"] == [f"{start} --check --config /etc/gateway-plugin/server.json"]
    assert service["RestartPreventExitStatus"] == ["78"]


def test_the_gateway_drop_in_orders_and_joins_the_group_without_requiring_the_plugin() -> None:
    sections = parse(VM / "gatewayd.service.d" / "python-plugins.conf")
    assert sections["Unit"]["After"] == ["gateway-plugin.service"]
    assert sections["Unit"]["Wants"] == ["gateway-plugin.service"]
    assert "Requires" not in sections["Unit"]
    assert sections["Service"]["SupplementaryGroups"] == ["gateway-plugin"]


def test_the_managed_drop_in_is_the_standalone_one_for_the_managed_unit() -> None:
    managed = parse(VM / "gatewayd-managed.service.d" / "python-plugins.conf")
    standalone = parse(VM / "gatewayd.service.d" / "python-plugins.conf")
    assert managed == standalone
    assert "Requires" not in managed["Unit"]


def test_the_managed_unit_itself_never_names_the_plugin_unit() -> None:
    # The coupling lives in the drop-in only, so a node installed without the plugin server is unchanged.
    text = (VM / "gatewayd-managed.service").read_text()
    assert "gateway-plugin" not in text
