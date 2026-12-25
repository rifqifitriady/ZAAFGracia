"""The pure helpers of `tests/performance/plugin_profile.py`: percentiles, histogram bounds, verdicts, the recovery and
growth rules of scenario E, and metric parsing.

The script itself needs a release build and the load tool `oha` and is run by hand (spec section 16); these tests keep
the arithmetic that its verdicts rest on from changing unnoticed, and they show that a bad run does fail: a gateway
that never recovers, a gateway that grows, an overload that never happened, a run too short to tell. They run with the
rest of tests/integration."""

from __future__ import annotations

import http.server
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "performance"))

import conftest  # noqa: E402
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
    never = {"verdicts": {**passed("E"), **profile.judge_recovery(True, None, RECOVERY_LIMIT_S)}}
    monkeypatch.setattr(profile, "scenario_e", lambda args: never)
    assert run_main(monkeypatch, tmp_path, "--scenarios", "E", "--duration", "60") == 1
    assert json.loads((tmp_path / "out.json").read_text())["verdicts"]["E_recovered"] == "fail"
    fine = {"verdicts": {**passed("E"), **profile.judge_recovery(True, 12.0, RECOVERY_LIMIT_S)}}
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


# ---- the sample behind the numbers: a run that is incomplete or uncorrected must not read as a pass ------------------

OHA_OK = {
    "summary": {"successRate": 1.0, "requestsPerSec": 99.0},
    "statusCodeDistribution": {"200": 100},
    "latencyPercentiles": {"p50": 0.001, "p95": 0.002, "p99": 0.003, "p99.9": 0.004},
}


def access_log(tmp_path: Path, route: str, count: int) -> SimpleNamespace:
    log = tmp_path / "access.log"
    log.write_text("".join(json.dumps({"route_id": route, "duration_ms": 1.0}) + "\n" for _ in range(count)))
    return SimpleNamespace(log_path=log)


def metrics(route: str, ok: int, failed: int = 0, dropped: int = 0) -> str:
    return (
        f'gatewayd_requests_total{{route="{route}",status_class="2xx",error="none"}} {ok}\n'
        f'gatewayd_requests_total{{route="{route}",status_class="5xx",error="plugin_failed"}} {failed}\n'
        f"gatewayd_access_log_dropped_total {dropped}\n"
    )


def make_report(tmp_path: Path, raw: dict, *, requests: int = 100, lines: int | None = None, dropped: int = 0, failed: int = 0,
                offered: float = 100) -> dict:
    gw = access_log(tmp_path, "plain", requests + failed if lines is None else lines)
    profile.LOG_WAIT_S = 0.0
    return profile.report(gw, raw, "plain", None, metrics("plain", 0), metrics("plain", requests, failed, dropped), 0, [], offered)


def test_a_complete_sample_passes_every_sample_verdict(tmp_path: Path) -> None:
    out = make_report(tmp_path, OHA_OK)
    assert profile.sample_verdicts("A", out) == {"A_load_tool_ok": "pass", "A_offered_rate_reached": "pass", "A_access_log_complete": "pass"}


def test_a_load_tool_that_printed_nothing_fails_the_sample_and_exits_with_one(tmp_path: Path) -> None:
    out = make_report(tmp_path, {"stderr": "boom", "returncode": 1}, requests=0, lines=0)
    assert out["oha_ok"] is False
    verdicts = profile.verdicts_abc({"A": out})
    assert verdicts["A_load_tool_ok"] == "fail"
    assert profile.exit_status(verdicts, profile.required_verdicts("A", linux=False)) == 1


def test_a_run_that_did_not_reach_the_offered_rate_fails(tmp_path: Path) -> None:
    slow = {**OHA_OK, "summary": {"successRate": 1.0, "requestsPerSec": 90.0}}  # 90 % of 100
    assert profile.sample_verdicts("A", make_report(tmp_path, slow))["A_offered_rate_reached"] == "fail"
    edge = {**OHA_OK, "summary": {"successRate": 1.0, "requestsPerSec": 95.0}}
    assert profile.sample_verdicts("A", make_report(tmp_path, edge))["A_offered_rate_reached"] == "pass"


def test_an_access_log_that_lost_or_lacks_lines_fails(tmp_path: Path) -> None:
    assert profile.sample_verdicts("A", make_report(tmp_path, OHA_OK, dropped=3))["A_access_log_complete"] == "fail"
    assert profile.sample_verdicts("A", make_report(tmp_path, OHA_OK, lines=99))["A_access_log_complete"] == "fail"
    assert profile.sample_verdicts("A", make_report(tmp_path, OHA_OK, lines=101))["A_access_log_complete"] == "fail"
    assert profile.sample_verdicts("A", make_report(tmp_path, OHA_OK, requests=0, lines=0))["A_access_log_complete"] == "fail"


def test_requests_the_load_tool_could_not_complete_count_as_errors_but_its_own_cut_off_at_the_end_does_not(tmp_path: Path) -> None:
    refused = {**OHA_OK, "errorDistribution": {"Connection refused (os error 111)": 10, "aborted due to deadline": 4}}
    out = make_report(tmp_path, refused)
    assert (out["oha_client_errors"], out["oha_aborted_at_end"]) == (10, 4)
    assert out["gateway_error_rate"] == 0.0  # the gateway answered everything it saw ...
    assert out["error_rate"] == pytest.approx(10 / 110)  # ... but ten requests never completed
    assert profile.judge_error_rate(out["error_rate"]) == "fail"
    cut_off = {**OHA_OK, "errorDistribution": {"aborted due to deadline": 32}}
    assert make_report(tmp_path, cut_off)["error_rate"] == 0.0


def test_an_error_rate_has_to_be_below_the_limit_not_at_it() -> None:
    assert profile.judge_error_rate(0.0009) == "pass"
    assert profile.judge_error_rate(0.001) == "fail"
    assert profile.judge_error_rate(None) == "not measured"


def test_a_run_without_a_single_passed_verdict_exits_with_one() -> None:
    assert profile.exit_status({"A_error_rate": "not measured", "B_stage_p95_ms": "not measured"}, set()) == 1
    assert profile.exit_status({}, set()) == 1
    assert profile.exit_status({"A_error_rate": "pass", "B_stage_p95_ms": "not measured"}, {"A_error_rate"}) == 0
    assert profile.exit_status({"A_error_rate": "pass", "B_stage_p95_ms": "fail"}, {"A_error_rate"}) == 1


def passed(scenarios: str, *, linux: bool = True) -> dict[str, str]:
    return dict.fromkeys(profile.required_verdicts(scenarios, linux=linux), "pass")


def test_a_required_verdict_that_was_not_measured_or_is_missing_exits_with_one() -> None:
    for scenarios in ("A", "B", "C", "D", "E", "ABCDE"):
        everything = passed(scenarios)
        required = profile.required_verdicts(scenarios, linux=True)
        assert profile.exit_status(everything, required) == 0, scenarios
        for name in sorted(required):
            unjudged = {**everything, name: "not measured"}
            assert profile.exit_status(unjudged, required) == 1, name
            missing = {key: value for key, value in everything.items() if key != name} | {"other": "pass"}
            assert profile.exit_status(missing, required) == 1, name


def test_the_headline_latency_targets_are_required_for_b_and_c() -> None:
    required = profile.required_verdicts("BC", linux=False)
    assert {"B_stage_p95_ms", "B_stage_p99_ms", "C_stage_p99_ms", "B_plugin_stage_complete", "C_plugin_stage_complete"} <= required
    assert "B_end_to_end_p99_over_A_ms" not in required  # a difference against A: only when A ran too
    assert "B_end_to_end_p99_over_A_ms" in profile.required_verdicts("AB", linux=False)


def test_memory_and_descriptor_growth_are_required_on_linux_only() -> None:
    growth = {"E_no_gateway_rss_growth", "E_no_gateway_fd_growth"}
    assert growth <= profile.required_verdicts("E", linux=True)
    assert not growth & profile.required_verdicts("E", linux=False)  # macOS exports neither metric: honestly not measured


def stage_report(tmp_path: Path, stage_lines: int | None, requests: int = 100) -> dict:
    out = make_report(tmp_path, OHA_OK, requests=requests)
    out["plugin_stage_ms"] = {"lines": stage_lines, "p50": None, "p95": None, "p99": None}
    return out


def test_a_plugin_stage_that_is_missing_from_the_access_log_fails_even_when_the_route_lines_are_complete(tmp_path: Path) -> None:
    out = stage_report(tmp_path, 0)
    assert profile.sample_verdicts("B", out)["B_access_log_complete"] == "pass"  # the route lines are all there ...
    assert profile.stage_complete("B", out) == {"B_plugin_stage_complete": "fail"}  # ... but none carries the stage
    assert profile.stage_complete("C", stage_report(tmp_path, 3, requests=300000)) == {"C_plugin_stage_complete": "fail"}  # a thin sample
    assert profile.stage_complete("B", stage_report(tmp_path, 100)) == {"B_plugin_stage_complete": "pass"}
    assert profile.stage_complete("B", stage_report(tmp_path, 101)) == {"B_plugin_stage_complete": "fail"}


def test_the_script_exits_with_one_when_the_stage_field_is_missing_and_the_stage_verdicts_are_not_measured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def scenario(stage_lines: int, p95: float | None) -> dict:
        out = stage_report(tmp_path, stage_lines)
        out["plugin_stage_ms"] = {"lines": stage_lines, "p50": p95, "p95": p95, "p99": p95}
        return out

    monkeypatch.setattr(profile, "scenarios_abc", lambda args: {"A": None, "B": scenario(0, None), "C": scenario(0, None)})
    assert run_main(monkeypatch, tmp_path, "--scenarios", "BC", "--duration", "10") == 1
    document = json.loads((tmp_path / "out.json").read_text())
    assert document["verdicts"]["B_stage_p95_ms"] == "not measured"
    assert document["verdicts"]["B_error_rate"] == "pass"  # the rest reads pass: only the required rule stops the exit 0
    monkeypatch.setattr(profile, "scenarios_abc", lambda args: {"A": None, "B": scenario(100, 1.0), "C": scenario(100, 5.0)})
    assert run_main(monkeypatch, tmp_path, "--scenarios", "BC", "--duration", "10") == 0


def test_an_outage_that_was_never_seen_fails_scenario_e() -> None:
    assert profile.judge_outage(True, 0, 0.0) == "fail"  # probes after the kill, all answered 200: the kill had no effect
    assert profile.judge_outage(True, 3, 0.0) == "pass"
    assert profile.judge_outage(True, 0, 12.0) == "pass"  # failures seen by the load tool and counted by the gateway
    assert profile.judge_outage(False, 0, 0.0) == "not measured"


def test_the_script_exits_with_one_when_every_verdict_is_not_measured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nothing = {"verdicts": dict.fromkeys(profile.judge_recovery(False, None, RECOVERY_LIMIT_S), "not measured")}
    monkeypatch.setattr(profile, "scenario_e", lambda args: nothing)
    assert run_main(monkeypatch, tmp_path, "--scenarios", "E", "--duration", "60") == 1


def test_the_load_tool_runs_with_latency_correction_and_is_recorded_as_running(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[list[str]] = []

    class FakeProc:
        def poll(self) -> None:
            return None

    monkeypatch.setattr(profile.subprocess, "Popen", lambda argv, **kwargs: started.append(argv) or FakeProc())
    monkeypatch.setattr(profile, "RUNNING_LOAD_TOOLS", [])
    proc = profile.start_oha("oha", "http://127.0.0.1:1/x", 100, 5, 4)
    assert "--latency-correction" in started[0] and "-q" in started[0]
    assert profile.RUNNING_LOAD_TOOLS == [proc]


class Slow(http.server.BaseHTTPRequestHandler):
    first = threading.Event()

    def do_GET(self) -> None:
        if not Slow.first.is_set():
            Slow.first.set()
            time.sleep(0.5)  # a stall of the gateway
        self.send_response(200)
        self.send_header("content-length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


def test_a_probe_that_had_to_wait_for_a_stall_carries_the_delay() -> None:
    Slow.first.clear()
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with profile.Prober(f"http://127.0.0.1:{httpd.server_port}/x", 0.1) as prober:
            time.sleep(1.2)
        results = prober.results
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert len(results) >= 3
    assert results[0][3] >= 400  # the stalled probe
    assert results[1][3] >= 250  # due 0.1 s after the first, sent only when it returned: counted from when it was due
    assert results[-1][3] < 100  # once the stall is over the delay is gone


# ---- cleanup on the failure paths ---------------------------------------------------------------------------------


@pytest.fixture
def recorded_processes(monkeypatch: pytest.MonkeyPatch):
    started: list[subprocess.Popen] = []

    class Recording(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recording)
    yield started
    for proc in started:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def temporary_directories(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    made: list[str] = []
    real = profile.tempfile.mkdtemp
    monkeypatch.setattr(profile.tempfile, "mkdtemp", lambda *a, **k: made.append(real(*a, **k)) or made[-1])
    return made


def test_a_plugin_server_that_exits_at_start_leaves_no_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded_processes: list
) -> None:
    made = temporary_directories(monkeypatch)
    # An interpreter that exits at once: independent of whether the server package is also installed in this environment.
    fake = tmp_path / "python"
    fake.write_text("#!/bin/sh\nexit 3\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(profile.sys, "executable", str(fake))
    with pytest.raises(RuntimeError, match="exited"):
        profile.PluginServer()
    assert made and not Path(made[0]).exists()


def test_a_plugin_server_that_never_listens_is_stopped_and_its_directory_removed(monkeypatch: pytest.MonkeyPatch, recorded_processes: list) -> None:
    made = temporary_directories(monkeypatch)
    monkeypatch.setattr(profile.PluginServer, "START_TIMEOUT_S", 0.5)
    monkeypatch.setattr(profile.PluginServer, "_accepts", lambda self: False)
    with pytest.raises(RuntimeError, match="did not listen"):
        profile.PluginServer()
    assert recorded_processes and all(proc.poll() is not None for proc in recorded_processes)
    assert not Path(made[0]).exists()


def test_an_upstream_that_reports_no_address_is_stopped(monkeypatch: pytest.MonkeyPatch, recorded_processes: list) -> None:
    monkeypatch.setattr(profile.Upstream, "command", staticmethod(lambda: ["sh", "-c", "exec sleep 300"]))
    monkeypatch.setattr(profile.Upstream, "START_TIMEOUT_S", 0.3)
    with pytest.raises(RuntimeError, match="did not report an address"):
        profile.Upstream(None)
    assert recorded_processes and all(proc.poll() is not None for proc in recorded_processes)


def test_a_load_tool_that_is_still_running_is_ended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded_processes: list) -> None:
    fake = tmp_path / "oha"
    fake.write_text("#!/bin/sh\nexec sleep 300\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(profile, "RUNNING_LOAD_TOOLS", [])
    proc = profile.start_oha(str(fake), "http://127.0.0.1:1/x", 1, 1, 1)
    assert proc.poll() is None
    profile.stop_load_tools()
    assert proc.poll() is not None and profile.RUNNING_LOAD_TOOLS == []


class Part:
    """Stands in for the upstream, the plugin server and the gateway: records that it was stopped, and can fail."""

    def __init__(self, name: str, log: list[str], fail_on_stop: bool = False, fail_on_start: bool = False, **_: object) -> None:
        if fail_on_start:
            raise RuntimeError(f"{name} did not start")
        self.name, self.log, self.fail_on_stop = name, log, fail_on_stop
        self.address, self.socket = "127.0.0.1:1", "/tmp/x.sock"

    def stop(self) -> None:
        self.log.append(self.name)
        if self.fail_on_stop:
            raise RuntimeError(f"{self.name} would not stop")

    close = stop


def patched_parts(monkeypatch: pytest.MonkeyPatch, **flags: dict) -> list[str]:
    log: list[str] = []
    monkeypatch.setattr(profile, "Upstream", lambda external: Part("upstream", log, **flags.get("upstream", {})))
    monkeypatch.setattr(profile, "PluginServer", lambda **kw: Part("server", log, **flags.get("server", {})))
    monkeypatch.setattr(profile, "Gateway", lambda config, workdir: Part("gateway", log, **flags.get("gateway", {})))
    monkeypatch.setattr(profile, "stop_load_tools", lambda: log.append("load tools"))
    return log


ARGS = SimpleNamespace(upstream=None)


def test_everything_started_is_stopped_when_the_body_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    log = patched_parts(monkeypatch)

    def body(gw, server):
        raise ValueError("the body failed")

    with pytest.raises(ValueError):
        profile.with_gateway({}, ARGS, body)
    assert set(log) == {"load tools", "gateway", "server", "upstream"}


def test_what_was_started_is_stopped_when_a_later_start_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    log = patched_parts(monkeypatch, gateway={"fail_on_start": True})
    with pytest.raises(RuntimeError, match="gateway did not start"):
        profile.with_gateway({}, ARGS, lambda gw, server: None)
    assert set(log) == {"load tools", "server", "upstream"}


def test_one_stop_that_fails_does_not_keep_the_others_from_running(monkeypatch: pytest.MonkeyPatch) -> None:
    log = patched_parts(monkeypatch, gateway={"fail_on_stop": True})
    with pytest.raises(RuntimeError, match="would not stop"):
        profile.with_gateway({}, ARGS, lambda gw, server: None)
    assert set(log) == {"load tools", "gateway", "server", "upstream"}


def test_a_gateway_that_is_not_ready_is_killed_by_its_constructor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "gatewayd"
    fake.write_text('#!/bin/sh\necho $$ > "$(dirname "$3")/pid"\nexec sleep 300\n')  # argv: serve --config PATH
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    pidfile = tmp_path / "pid"
    # The 40 s of the wait pass at once, but only after the fake process is running and has written its pid.
    clock = SimpleNamespace(monotonic=lambda: 1000.0 if pidfile.exists() else 0.0, sleep=lambda seconds: time.sleep(0.01))
    monkeypatch.setattr(conftest, "gatewayd_bin", lambda: fake)
    monkeypatch.setattr(conftest, "time", clock)
    config = profile.gateway_config(profile.free_port(), "127.0.0.1:2", "/tmp/x.sock")
    with pytest.raises(RuntimeError, match="not ready"):
        conftest.Gateway(config, tmp_path)
    pid = int((tmp_path / "pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
