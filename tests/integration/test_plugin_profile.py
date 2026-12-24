"""The pure helpers of `tests/performance/plugin_profile.py`: percentiles, histogram bounds, verdicts, the recovery and
growth rules of scenario E, and metric parsing.

The script itself needs a release build and the load tool `oha` and is run by hand (spec section 16); these tests keep
the arithmetic that its verdicts rest on from changing unnoticed, and they show that a bad run does fail: a gateway
that never recovers, a gateway that grows, an overload that never happened, a run too short to tell. They run with the
rest of tests/integration."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "performance"))

import plugin_profile as profile  # noqa: E402

METRICS = """\
gatewayd_plugin_call_seconds_bucket{plugin="noop",le="0.0005"} 3
gatewayd_plugin_call_seconds_bucket{plugin="noop",le="0.001"} 10
gatewayd_plugin_call_seconds_bucket{plugin="noop",le="+Inf"} 12
gatewayd_plugin_call_seconds_bucket{plugin="other",le="0.0005"} 99
gatewayd_plugin_server_up{server="enrich"} 1
gatewayd_requests_total{route="noop",status_class="2xx",error="none"} 40
gatewayd_requests_total{route="noop",status_class="5xx",error="plugin_timeout"} 2
gatewayd_requests_total{route="plain",status_class="2xx",error="none"} 7
"""


def test_percentile_takes_the_value_at_the_rank_and_never_invents_one() -> None:
    assert profile.percentile([], 0.99) is None
    assert profile.percentile([5.0], 0.99) == 5.0
    assert profile.percentile([float(n) for n in range(1, 101)], 0.5) == 51.0
    assert profile.percentile([float(n) for n in range(1, 101)], 0.99) == 100.0
    assert profile.percentile([3.0, 1.0, 2.0], 0.95) == 3.0


def test_a_verdict_is_pass_at_the_limit_fail_above_it_and_not_measured_without_a_value() -> None:
    assert profile.judge(None, 1.5) == "not measured"
    assert profile.judge(1.5, 1.5) == "pass"
    assert profile.judge(1.6, 1.5) == "fail"
    assert profile.judge(0.9, 1.0, below=False) == "fail"
    assert profile.judge(1.0, 1.0, below=False) == "pass"


def test_buckets_are_read_for_one_plugin_only() -> None:
    cumulative = profile.buckets(METRICS, "gatewayd_plugin_call_seconds", 'plugin="noop"')
    assert cumulative == [(0.0005, 3.0), (0.001, 10.0), (float("inf"), 12.0)]


def test_the_upper_bound_is_the_first_bucket_that_holds_the_fraction_and_none_above_the_last_bound() -> None:
    cumulative = [(0.0005, 3.0), (0.001, 10.0), (float("inf"), 12.0)]
    assert profile.upper_bound(cumulative, 0.2) == 0.0005
    assert profile.upper_bound(cumulative, 0.5) == 0.001
    assert profile.upper_bound(cumulative, 0.99) is None  # 12 observations, 11.88 needed: only +Inf holds them
    assert profile.upper_bound([], 0.5) is None
    assert profile.upper_bound([(0.001, 0.0), (float("inf"), 0.0)], 0.5) is None


def test_a_histogram_difference_counts_only_what_happened_between_two_scrapes() -> None:
    before = [(0.0005, 1.0), (0.001, 4.0), (float("inf"), 4.0)]
    after = [(0.0005, 3.0), (0.001, 10.0), (float("inf"), 12.0)]
    assert profile.delta(before, after) == [(0.0005, 2.0), (0.001, 6.0), (float("inf"), 8.0)]


def test_counters_and_samples_are_summed_by_label() -> None:
    assert profile.counter(METRICS, "requests_total", route="noop") == 42.0
    assert profile.counter(METRICS, "requests_total", route="noop", status_class="5xx") == 2.0
    assert profile.counter(METRICS, "requests_total", route="missing") == 0.0
    assert profile.sample(METRICS, 'gatewayd_plugin_server_up{server="enrich"}') == 1.0
    assert profile.sample(METRICS, "gatewayd_nothing") is None


def test_milliseconds_and_the_load_tool_percentiles() -> None:
    assert profile.ms(None) is None
    assert profile.ms(0.0015) == 1.5
    assert profile.latency_ms({"latencyPercentiles": {"p99": 0.004}}, "p99") == 4.0
    assert profile.latency_ms({}, "p99") is None


RECOVERY_LIMIT_S = 13.0


def test_a_gateway_that_never_answers_again_fails_the_recovery_verdicts() -> None:
    assert profile.judge_recovery(True, None, RECOVERY_LIMIT_S) == {
        "E_recovered": "fail", "E_recovery_within_open_ms_plus_restart_time": "fail",
    }


def test_recovery_is_not_measured_only_when_nothing_was_probed_after_the_kill() -> None:
    assert set(profile.judge_recovery(False, None, RECOVERY_LIMIT_S).values()) == {"not measured"}


def test_recovery_passes_inside_the_limit_and_fails_after_it() -> None:
    assert profile.judge_recovery(True, 12.9, RECOVERY_LIMIT_S) == {
        "E_recovered": "pass", "E_recovery_within_open_ms_plus_restart_time": "pass",
    }
    late = profile.judge_recovery(True, 13.1, RECOVERY_LIMIT_S)
    assert late["E_recovered"] == "pass" and late["E_recovery_within_open_ms_plus_restart_time"] == "fail"


def row(rss: float, fds: float, plugin_rss: float = 1.0, plugin_fds: float = 1.0) -> dict:
    return {"gateway_rss_bytes": rss, "gateway_open_fds": fds, "plugin_rss_bytes": plugin_rss, "plugin_open_fds": plugin_fds}


def test_a_steady_gateway_passes_and_a_growing_one_fails_on_memory_and_on_descriptors() -> None:
    before = [row(100e6, 40), row(100e6, 40), row(101e6, 41)]
    steady = profile.gateway_growth(before, [row(103e6, 44), row(104e6, 45)])
    assert steady == {"E_no_gateway_rss_growth": "pass", "E_no_gateway_fd_growth": "pass"}
    grown = profile.gateway_growth(before, [row(125e6, 52), row(126e6, 53)])
    assert grown == {"E_no_gateway_rss_growth": "fail", "E_no_gateway_fd_growth": "fail"}
    only_fds = profile.gateway_growth(before, [row(100e6, 50)])
    assert only_fds == {"E_no_gateway_rss_growth": "pass", "E_no_gateway_fd_growth": "fail"}


def test_the_growth_verdicts_read_the_gateway_and_not_the_restarted_plugin_server() -> None:
    before = [row(100e6, 40, plugin_rss=80e6, plugin_fds=30)]
    after = [row(100e6, 40, plugin_rss=20e6, plugin_fds=9)]  # a fresh server is small: that must not hide anything
    assert set(profile.gateway_growth(before, after).values()) == {"pass"}
    grown = [row(150e6, 70, plugin_rss=20e6, plugin_fds=9)]  # the gateway grew while the new server is small
    assert set(profile.gateway_growth(before, grown).values()) == {"fail"}


def test_growth_fails_without_samples_after_the_recovery_and_is_not_measured_without_samples_before() -> None:
    assert set(profile.gateway_growth([row(100e6, 40)], []).values()) == {"fail"}
    assert set(profile.gateway_growth([], [row(100e6, 40)]).values()) == {"not measured"}
    assert set(profile.gateway_growth([{"gateway_rss_bytes": None, "gateway_open_fds": None}], [row(1, 1)]).values()) == {"not measured"}


def test_an_overload_that_refused_nothing_fails_and_a_slow_refusal_fails() -> None:
    assert profile.judge_overload([], 10.0) == "fail"
    assert profile.judge_overload([5.1, 5.2, 5.3], 10.0) == "pass"
    assert profile.judge_overload([5.1] * 98 + [20.0, 21.0], 10.0) == "fail"


def test_scenario_e_needs_time_for_the_circuit_the_restart_and_a_window_to_compare() -> None:
    # (open 10 s + restart 1 s + margin 2 s + settle 5 s + window 10 s) is 28 s after the kill, which is at 30 % of the run.
    assert profile.e_min_duration(1.0) == 41
    assert profile.e_min_duration(5.0) > profile.e_min_duration(1.0)
    assert 0.7 * profile.e_min_duration(1.0) >= 28


def test_overloaded_answers_are_read_from_the_access_log_after_the_offset_for_one_route(tmp_path: Path) -> None:
    lines = [
        {"route_id": "work", "plugin_error": "overloaded", "duration_ms": 5.5},
        {"route_id": "work", "plugin_error": "overloaded", "duration_ms": 6.5},
        {"route_id": "work", "duration_ms": 25.0},
        {"route_id": "plain", "plugin_error": "overloaded", "duration_ms": 1.0},
        {"route_id": "work", "plugin_error": "timeout", "duration_ms": 200.0},
    ]
    log = tmp_path / "access.log"
    log.write_text(json.dumps({"route_id": "work", "plugin_error": "overloaded", "duration_ms": 99.0}) + "\n")
    offset = log.stat().st_size
    with open(log, "a") as handle:
        handle.write("not json\n")
        handle.writelines(json.dumps(line) + "\n" for line in lines)
    gw = SimpleNamespace(log_path=log)
    assert profile.overloaded_durations(gw, offset, "work") == [5.5, 6.5]
    assert profile.overloaded_durations(gw, offset, "plain") == [1.0]


def run_main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *extra: str) -> int:
    monkeypatch.setattr(sys, "argv", ["plugin_profile.py", "--output", str(tmp_path / "out.json"), "--oha", sys.executable, *extra])
    return profile.main()


def test_the_script_exits_with_one_when_a_scenario_e_verdict_fails_and_with_zero_when_all_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    never = {"verdicts": profile.judge_recovery(True, None, RECOVERY_LIMIT_S)}
    monkeypatch.setattr(profile, "scenario_e", lambda args: never)
    assert run_main(monkeypatch, tmp_path, "--scenarios", "E", "--duration", "60") == 1
    assert json.loads((tmp_path / "out.json").read_text())["verdicts"]["E_recovered"] == "fail"
    fine = {"verdicts": profile.judge_recovery(True, 12.0, RECOVERY_LIMIT_S)}
    monkeypatch.setattr(profile, "scenario_e", lambda args: fine)
    assert run_main(monkeypatch, tmp_path, "--scenarios", "E", "--duration", "60") == 0


def test_the_script_refuses_scenario_e_in_a_run_too_short_to_tell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(profile, "scenario_e", lambda args: pytest.fail("the scenario must not start"))
    assert run_main(monkeypatch, tmp_path, "--scenarios", "E", "--duration", "10") == 2
    assert "scenario E needs --duration of at least" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()


def test_every_binding_owns_the_header_the_profile_plugin_sets() -> None:
    # The gateway rejects a plugin that sets a header its binding does not own (plugin_error not_owned), which would
    # turn every request of scenarios B to E into a 500.
    doc = profile.gateway_config(1, "127.0.0.1:2", "/tmp/x.sock")
    assert 'Mutation.set("x-profile"' in profile.SOURCE
    assert [binding["owned_headers"] for binding in doc["spec"]["plugins"]] == [["x-profile"], ["x-profile"]]


def test_the_echo_child_starts_without_the_options_of_a_run(monkeypatch: pytest.MonkeyPatch) -> None:
    # The script starts itself with only --serve-echo for the upstream; it must not ask for --output.
    monkeypatch.setattr(profile, "serve_echo", lambda: 0)
    monkeypatch.setattr(sys, "argv", ["plugin_profile.py", "--serve-echo"])
    assert profile.main() == 0
