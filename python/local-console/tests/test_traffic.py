from __future__ import annotations

import asyncio
import math
from pathlib import Path

import pytest

from zaaf_console import traffic
from zaaf_console.metrics_text import MAX_SERIES, parse
from zaaf_console.traffic import (
    INTERVAL_SECONDS,
    Scrape,
    TrafficCollector,
    TrafficUnavailable,
    fetch_metrics,
    increase,
    loopback_target,
    quantile,
    summarise,
)

SAMPLE = (Path(__file__).parent / "data" / "v7-metrics-sample.txt").read_text()
# api: 21 requests (16 2xx, 3 4xx, 2 5xx); duration buckets 17 <= 5 ms, 21 <= 100 ms
API_P95_MS = (0.05 + 0.05 * (0.95 * 21 - 17) / (21 - 17)) * 1000


def scaled(factor: float, text: str = SAMPLE) -> str:
    """The captured answer with every counter and bucket multiplied (a later scrape of a busier gateway)."""
    out = []
    for line in text.splitlines():
        if line.startswith("gatewayd_") and not line.startswith(("gatewayd_build_info", "gatewayd_in_flight")):
            name, value = line.rsplit(" ", 1)
            out.append(f"{name} {float(value) * factor:g}")
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def scrape(at: float, factor: float, text: str = SAMPLE) -> Scrape:
    return Scrape(at=at, wall_ms=int(at * 1000), samples=parse(scaled(factor, text)))


def by(rows, key: str, name: str):
    return next(row for row in rows if row[key] == name)


def test_increase_handles_counter_resets() -> None:
    assert increase(10, 15) == 5
    assert increase(10, 10) == 0
    assert increase(10, 3) == 3  # gateway restarted: it counted 3 since


def test_quantile_interpolates_inside_the_bucket() -> None:
    buckets = [(0.005, 40.0), (0.01, 80.0), (0.025, 96.0), (0.05, 100.0), (math.inf, 100.0)]
    value, capped = quantile(0.95, buckets)
    assert not capped and value == pytest.approx(0.01 + 0.015 * (95 - 80) / 16)


def test_quantile_says_so_when_there_is_nothing_or_it_is_capped() -> None:
    assert quantile(0.95, [(0.005, 0.0), (math.inf, 0.0)]) == (None, False)
    assert quantile(0.95, []) == (None, False)
    assert quantile(0.95, [(30.0, 1.0), (math.inf, 100.0)]) == (30.0, True)  # above every finite bound
    assert quantile(0.5, [(0.005, 0.0), (0.01, 10.0), (math.inf, 10.0)]) == pytest.approx((0.0075, False))


def test_the_sample_buckets_are_the_ones_the_maths_assumes() -> None:
    bounds = sorted(float(dict(labels)["le"].replace("+Inf", "inf"))
                    for (name, labels) in parse(SAMPLE) if name == "gatewayd_request_duration_seconds_bucket"
                    and dict(labels)["route"] == "api")
    assert bounds == [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, math.inf]


def test_summary_rates_ratios_and_p95_over_two_scrapes() -> None:
    summary = summarise([scrape(100.0, 1), scrape(105.0, 2)], 300)
    assert summary["available"] is True and summary["window_s"] == 300 and summary["step_s"] == INTERVAL_SECONDS
    assert (summary["from_ms"], summary["to_ms"]) == (100_000, 105_000)
    api = by(summary["routes"], "route_id", "api")
    assert api["rps"] == pytest.approx(21 / 5)
    assert api["ratio_4xx"] == pytest.approx(3 / 21) and api["ratio_5xx"] == pytest.approx(2 / 21)
    assert api["p95_ms"] == pytest.approx(API_P95_MS) and api["p95_capped"] is False
    assert api["series"]["t"] == [105_000]
    assert api["series"]["rps"] == [pytest.approx(21 / 5)]
    assert api["series"]["p95_ms"] == [pytest.approx(API_P95_MS)]
    assert api["series"]["p95_capped"] == [False]
    legacy = by(summary["routes"], "route_id", "legacy")
    assert legacy["ratio_5xx"] == 1.0 and legacy["ratio_4xx"] == 0.0
    assert by(summary["routes"], "route_id", "_none")["ratio_4xx"] == 1.0  # unmatched requests keep their label


def test_backend_ratios_come_from_upstream_responses_with_errors_kept_apart() -> None:
    summary = summarise([scrape(100.0, 1), scrape(105.0, 2)], 300)
    echo = by(summary["backends"], "backend_id", "echo")
    assert echo["rps"] == pytest.approx(21 / 5)
    assert echo["ratio_4xx"] == pytest.approx(3 / 21) and echo["ratio_5xx"] == pytest.approx(2 / 21)
    assert echo["ratio_error"] == 0.0  # it answered every time
    assert echo["p95_ms"] == pytest.approx(API_P95_MS)
    assert echo["series"]["ratio_4xx"] == [pytest.approx(3 / 21)] and echo["series"]["ratio_5xx"] == [pytest.approx(2 / 21)]
    assert echo["series"]["ratio_error"] == [0.0]
    # "flaky" never answered: only `error` outcomes (upstream failures), so no latency. They are NOT 5xx.
    flaky = by(summary["backends"], "backend_id", "flaky")
    assert flaky["rps"] == pytest.approx(2 / 5)
    assert flaky["ratio_4xx"] == 0.0 and flaky["ratio_5xx"] == 0.0 and flaky["ratio_error"] == 1.0
    assert flaky["p95_ms"] is None and flaky["p95_capped"] is False
    assert flaky["series"]["ratio_5xx"] == [0.0] and flaky["series"]["ratio_error"] == [1.0]


def test_a_backend_that_mixes_5xx_and_errors_reports_each_share() -> None:
    def text(ok: int, five: int, error: int) -> str:
        return (f'gatewayd_upstream_responses_total{{backend="b",status_class="2xx"}} {ok}\n'
                f'gatewayd_upstream_responses_total{{backend="b",status_class="5xx"}} {five}\n'
                f'gatewayd_upstream_responses_total{{backend="b",status_class="error"}} {error}\n')

    scrapes = [Scrape(100.0, 100_000, parse(text(0, 0, 0))), Scrape(105.0, 105_000, parse(text(6, 3, 1)))]
    b = by(summarise(scrapes, 300)["backends"], "backend_id", "b")
    assert b["ratio_4xx"] == 0.0 and b["ratio_5xx"] == pytest.approx(0.3) and b["ratio_error"] == pytest.approx(0.1)
    assert b["series"]["ratio_error"] == [pytest.approx(0.1)]


def test_routes_have_no_error_ratio() -> None:
    summary = summarise([scrape(100.0, 1), scrape(105.0, 2)], 300)
    api = by(summary["routes"], "route_id", "api")
    assert "ratio_error" not in api and "ratio_error" not in api["series"]


def test_backend_ratios_are_null_when_it_had_no_responses_in_the_window() -> None:
    summary = summarise([scrape(100.0, 1), scrape(105.0, 1)], 300)  # nothing happened between the scrapes
    for backend in summary["backends"]:
        assert backend["rps"] == 0.0
        assert backend["ratio_4xx"] is None and backend["ratio_5xx"] is None and backend["ratio_error"] is None
        assert backend["series"]["ratio_4xx"] == [None] and backend["series"]["p95_ms"] == [None]
        assert backend["series"]["ratio_error"] == [None]
    api = by(summary["routes"], "route_id", "api")
    assert api["rps"] == 0.0 and api["ratio_5xx"] is None and api["p95_ms"] is None


def test_summary_survives_a_gateway_restart() -> None:
    before = scrape(100.0, 10)
    after = scrape(105.0, 1)  # every counter dropped: the gateway restarted
    summary = summarise([before, after], 300)
    api = by(summary["routes"], "route_id", "api")
    assert api["rps"] == pytest.approx(21 / 5)  # the new process's 21 requests, not a negative rate
    assert api["ratio_5xx"] == pytest.approx(2 / 21)
    assert api["p95_ms"] == pytest.approx(API_P95_MS)
    flaky = by(summary["backends"], "backend_id", "flaky")
    assert flaky["ratio_error"] == 1.0 and flaky["ratio_5xx"] == 0.0


def test_a_missed_scrape_is_a_gap_not_an_average() -> None:
    scrapes = [scrape(100.0, 1), scrape(105.0, 2), scrape(160.0, 3), scrape(165.0, 4)]  # 55 s without a scrape
    summary = summarise(scrapes, 900)
    api = by(summary["routes"], "route_id", "api")
    assert api["series"]["t"] == [105_000, 160_000, 165_000]
    assert api["series"]["rps"] == [pytest.approx(21 / 5), None, pytest.approx(21 / 5)]
    assert api["series"]["p95_ms"][1] is None and api["series"]["ratio_5xx"][1] is None
    assert api["series"]["p95_capped"] == [False, None, False]  # a gap is null, not "not capped"
    assert api["rps"] == pytest.approx(42 / 10)  # only time that was observed counts
    echo = by(summary["backends"], "backend_id", "echo")
    assert echo["series"]["ratio_4xx"][1] is None


def test_a_capped_p95_is_reported_for_routes_and_backends() -> None:
    """Most requests are slower than the largest finite bucket: p95 is that bound, and it says so."""
    def text(slow: int) -> str:
        lines = [f'gatewayd_requests_total{{route="slow",status_class="2xx",error="none"}} {slow}',
                 f'gatewayd_upstream_responses_total{{backend="b",status_class="2xx"}} {slow}']
        for family, key in (("gatewayd_request_duration_seconds", "route"), ("gatewayd_upstream_response_seconds", "backend")):
            name = "slow" if key == "route" else "b"
            lines += [f'{family}_bucket{{{key}="{name}",le="{le}"}} {count}'
                      for le, count in (("0.005", 0), ("30", 0), ("+Inf", slow))]
        return "\n".join(lines) + "\n"

    summary = summarise([Scrape(100.0, 100_000, parse(text(0))), Scrape(105.0, 105_000, parse(text(10)))], 300)
    route, backend = by(summary["routes"], "route_id", "slow"), by(summary["backends"], "backend_id", "b")
    for row in (route, backend):
        assert row["p95_ms"] == 30_000.0 and row["p95_capped"] is True
    for row in (route, backend):
        assert row["series"]["p95_capped"] == [True]
    # the sample's own routes are not capped
    assert by(summarise([scrape(100.0, 1), scrape(105.0, 2)], 300)["routes"], "route_id", "api")["p95_capped"] is False


def test_a_histogram_with_only_an_infinite_bucket_has_no_p95() -> None:
    assert quantile(0.95, [(math.inf, 5.0)]) == (None, False)


def test_the_window_picks_the_scrapes_inside_it() -> None:
    scrapes = [scrape(100.0 + 5 * i, 1 + i) for i in range(30)]  # 145 s, a busier gateway every step
    one = summarise(scrapes, 60)
    assert (one["to_ms"] - one["from_ms"]) == 60_000
    assert len(by(one["routes"], "route_id", "api")["series"]["t"]) == 12
    assert len(by(summarise(scrapes, 300)["routes"], "route_id", "api")["series"]["t"]) == 29


def test_one_scrape_is_not_enough() -> None:
    assert summarise([scrape(1.0, 1)], 300) == {"available": False, "reason": "warming_up"}
    assert summarise([], 300) == {"available": False, "reason": "warming_up"}


def test_summary_without_the_v7_families_is_empty_not_invented() -> None:
    bare = Scrape(1.0, 1, parse("# nothing here\n")), Scrape(6.0, 6, parse("# nothing here\n"))
    summary = summarise(list(bare), 300)
    assert summary["available"] is True and summary["routes"] == [] and summary["backends"] == []


@pytest.mark.parametrize(
    ("address", "reason"),
    [
        (None, "telemetry_disabled"),
        ("", "telemetry_disabled"),
        ("0.0.0.0:9090", "metrics_not_loopback"),
        ("10.0.0.5:9090", "metrics_not_loopback"),
        ("localhost:9090", "metrics_not_loopback"),
        ("[::]:9090", "metrics_not_loopback"),
        ("128.0.0.1:9090", "metrics_not_loopback"),
        ("127.0.0.1:0", "metrics_port_unknown"),
        ("127.0.0.1:65536", "metrics_port_unknown"),
        ("127.0.0.1", "metrics_not_loopback"),
        ("127.0.0.1:²", "metrics_port_unknown"),  # str.isdigit() is true for superscripts; int() would crash
        ("127.0.0.1:٣", "metrics_port_unknown"),  # an Arabic-Indic digit is not a port number
        ("127.0.0.1:+80", "metrics_port_unknown"),
        ("127.0.0.1:" + "9" * 5000, "metrics_port_unknown"),
        ("127.0.0.1:", "metrics_port_unknown"),
    ],
)
def test_only_loopback_metrics_are_scraped(address, reason) -> None:
    with pytest.raises(TrafficUnavailable) as error:
        loopback_target(address)
    assert error.value.reason == reason


def test_loopback_addresses_are_accepted() -> None:
    assert loopback_target("127.0.0.1:9090") == ("127.0.0.1", 9090)
    assert loopback_target("127.5.4.3:1") == ("127.5.4.3", 1)
    assert loopback_target("[::1]:9090") == ("::1", 9090)


# --- fetch_metrics against a real socket (port 0, so the test never picks a port and then races for it) ---


async def serve(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def canned(answer: bytes, *, hang: bool = False):
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        if hang:
            await asyncio.sleep(30)
        writer.write(answer)
        await writer.drain()
        writer.close()

    return handle


def run_fetch(handler, monkeypatch=None):
    async def main():
        server, port = await serve(handler)
        try:
            return await fetch_metrics("127.0.0.1", port)
        finally:
            server.close()

    return asyncio.run(main())


def test_fetch_reads_a_200_answer() -> None:
    body = b"gatewayd_in_flight 0\n"
    head = b"HTTP/1.1 200 OK\r\ncontent-type: text/plain; version=0.0.4\r\ncontent-length: %d\r\nconnection: close\r\n\r\n" % len(body)
    assert run_fetch(canned(head + body)) == "gatewayd_in_flight 0\n"


def test_fetch_sends_a_plain_get_for_metrics() -> None:
    seen = []

    async def handle(reader, writer):
        seen.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    run_fetch(handle)
    assert seen[0].startswith(b"GET /metrics HTTP/1.1\r\nHost: 127.0.0.1:")


@pytest.mark.parametrize("answer", [b"HTTP/1.1 404 Not Found\r\ncontent-length: 0\r\n\r\n", b"garbage", b""])
def test_fetch_refuses_anything_but_a_200(answer: bytes) -> None:
    with pytest.raises(TrafficUnavailable) as error:
        run_fetch(canned(answer))
    assert error.value.reason == "metrics_unreachable"


def test_fetch_refuses_non_utf8() -> None:
    with pytest.raises(TrafficUnavailable) as error:
        run_fetch(canned(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\n\xff\xfe"))
    assert error.value.reason == "metrics_invalid"


def test_fetch_caps_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(traffic, "FETCH_CAP", 1024)
    body = b"x 1\n" * 1000
    with pytest.raises(TrafficUnavailable) as error:
        run_fetch(canned(b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n" % len(body) + body))
    assert error.value.reason == "metrics_too_large"


def test_fetch_refuses_a_truncated_body() -> None:
    """A connection cut inside the last number would otherwise parse as a smaller counter and read as a restart."""
    body = b"gatewayd_in_flight 123\n"
    head = b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n" % len(body)
    with pytest.raises(TrafficUnavailable) as error:
        run_fetch(canned(head + body[:-3]))  # "gatewayd_in_flight 1"
    assert error.value.reason == "metrics_invalid"


@pytest.mark.parametrize("length", [b"abc", b"-1", b"\xc2\xb2", b"99999999999999999999999999"])
def test_fetch_refuses_a_bad_content_length(length: bytes) -> None:
    with pytest.raises(TrafficUnavailable) as error:
        run_fetch(canned(b"HTTP/1.1 200 OK\r\ncontent-length: " + length + b"\r\n\r\nx 1\n"))
    assert error.value.reason == "metrics_invalid"


def test_fetch_accepts_an_answer_without_a_content_length() -> None:
    assert run_fetch(canned(b"HTTP/1.1 200 OK\r\nconnection: close\r\n\r\nx 1\n")) == "x 1\n"


def test_fetch_budget_covers_connect_and_exchange_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """2 s is the whole fetch, not 2 s to connect and another 2 s for the answer."""
    monkeypatch.setattr(traffic, "FETCH_TIMEOUT", 0.4)
    real = asyncio.open_connection

    async def slow_connect(*args, **kwargs):
        await asyncio.sleep(0.25)  # under the budget on its own
        return await real(*args, **kwargs)

    async def slow_answer(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        await asyncio.sleep(0.25)  # also under the budget on its own
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 4\r\n\r\nx 1\n")
        await writer.drain()
        writer.close()

    monkeypatch.setattr(asyncio, "open_connection", slow_connect)
    with pytest.raises(TrafficUnavailable) as error:
        run_fetch(slow_answer)
    assert error.value.reason == "metrics_unreachable"


def test_the_shipped_limits_are_the_ones_in_the_constraints() -> None:
    assert traffic.FETCH_CAP == 4194304 and traffic.FETCH_TIMEOUT == 2.0
    assert traffic.INTERVAL_SECONDS == 5.0 and traffic.RETENTION_SECONDS == 900 and traffic.IDLE_STOP_SECONDS == 120.0
    assert traffic.WINDOWS == {"1m": 60, "5m": 300, "15m": 900}
    assert traffic.GAP_SECONDS == 12.5
    assert MAX_SERIES == 10_000


def test_fetch_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(traffic, "FETCH_TIMEOUT", 0.2)
    with pytest.raises(TrafficUnavailable) as error:
        run_fetch(canned(b"", hang=True))
    assert error.value.reason == "metrics_unreachable"


def test_fetch_reports_a_closed_port() -> None:
    async def main():
        server, port = await serve(canned(b""))
        server.close()
        await server.wait_closed()  # the port is now certainly not listening
        return await fetch_metrics("127.0.0.1", port)

    with pytest.raises(TrafficUnavailable) as error:
        asyncio.run(main())
    assert error.value.reason == "metrics_unreachable"


# --- the collector ---


class Ticker:
    """A monotonic clock that only moves when a test says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_collector_fails_soft_and_never_invents_data() -> None:
    ticker = Ticker()
    answers = [scaled(1), scaled(2)]
    calls = []

    async def fetch(host: str, port: int) -> str:
        calls.append((host, port))
        return answers.pop(0)

    async def main():
        collector = TrafficCollector(lambda: "127.0.0.1:9090", fetch=fetch, clock=ticker, wall=lambda: ticker.now)
        first = await collector.summary("5m")
        ticker.now += 5
        await collector.scrape_once()
        second = await collector.summary("5m")
        await collector.stop()
        off = TrafficCollector(lambda: "0.0.0.0:9090", fetch=fetch)
        third = await off.summary("5m")
        await off.stop()
        return first, second, third

    first, second, third = asyncio.run(main())
    assert first == {"available": False, "reason": "warming_up"}
    assert second["available"] is True and by(second["routes"], "route_id", "api")["rps"] == pytest.approx(21 / 5)
    assert third == {"available": False, "reason": "metrics_not_loopback"}
    assert calls == [("127.0.0.1", 9090)] * 2  # the non-loopback address was never dialled


@pytest.mark.parametrize(
    ("fail", "reason"),
    [(TrafficUnavailable("metrics_unreachable"), "metrics_unreachable"), (OSError("boom"), "metrics_unreachable"), ("not metrics {", "metrics_invalid")],
)
def test_collector_reports_why_it_has_nothing(fail, reason) -> None:
    async def fetch(host: str, port: int) -> str:
        if isinstance(fail, Exception):
            raise fail
        return fail

    async def main():
        collector = TrafficCollector(lambda: "127.0.0.1:9090", fetch=fetch, clock=Ticker(), wall=lambda: 0.0)
        try:
            return await collector.summary("1m")
        finally:
            await collector.stop()

    assert asyncio.run(main()) == {"available": False, "reason": reason}


def test_collector_recovers_after_a_failed_scrape() -> None:
    ticker = Ticker()
    answers: list = [scaled(1), TrafficUnavailable("metrics_unreachable"), scaled(2)]

    async def fetch(host: str, port: int) -> str:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def main():
        collector = TrafficCollector(lambda: "127.0.0.1:9090", fetch=fetch, clock=ticker, wall=lambda: ticker.now)
        await collector.scrape_once()
        ticker.now += 2
        await collector.scrape_once()  # fails
        down = await collector.summary("1m")  # the last scrape is younger than one interval: no retry yet
        ticker.now += 5
        await collector.scrape_once()
        up = await collector.summary("1m")
        await collector.stop()
        return down, up

    down, up = asyncio.run(main())
    assert down == {"available": False, "reason": "metrics_unreachable"}
    assert up["available"] is True


def test_collector_forgets_scrapes_when_the_target_changes() -> None:
    ticker = Ticker()
    address = ["127.0.0.1:9090"]
    targets = []

    async def fetch(host: str, port: int) -> str:
        targets.append(port)
        return scaled(len(targets))

    async def main():
        collector = TrafficCollector(lambda: address[0], fetch=fetch, clock=ticker, wall=lambda: ticker.now)
        await collector.scrape_once()
        ticker.now += 5
        await collector.scrape_once()
        before = await collector.summary("5m")
        address[0] = "127.0.0.1:9091"  # the applied configuration moved the metrics endpoint
        ticker.now += 1
        after = await collector.summary("5m")
        await collector.stop()
        return before, after

    before, after = asyncio.run(main())
    assert before["available"] is True
    assert after == {"available": False, "reason": "warming_up"}  # counters of another endpoint are never mixed in
    assert targets[-1] == 9091


def test_collector_keeps_at_most_fifteen_minutes() -> None:
    ticker = Ticker()

    async def fetch(host: str, port: int) -> str:
        return SAMPLE

    async def main():
        collector = TrafficCollector(lambda: "127.0.0.1:9090", fetch=fetch, clock=ticker, wall=lambda: ticker.now)
        for _ in range(400):
            await collector.scrape_once()
            ticker.now += INTERVAL_SECONDS
        count = len(collector._scrapes)  # noqa: SLF001 - the bound is the point of the test
        await collector.stop()
        return count

    assert asyncio.run(main()) == 181


def test_collector_polls_while_watched_and_stops_when_idle() -> None:
    ticker = Ticker()
    count = 0

    async def fetch(host: str, port: int) -> str:
        nonlocal count
        count += 1
        return scaled(count)

    async def main():
        collector = TrafficCollector(lambda: "127.0.0.1:9090", fetch=fetch, interval=0.01, clock=ticker, wall=lambda: ticker.now)
        await collector.summary("1m")  # first look: one scrape, and the poller starts
        assert count == 1
        for _ in range(3):
            ticker.now += 1
            await asyncio.sleep(0.05)
        polled = count
        ticker.now += traffic.IDLE_STOP_SECONDS  # nobody asked for two minutes
        await asyncio.sleep(0.05)
        stopped_at = count
        await asyncio.sleep(0.05)
        task = collector._task  # noqa: SLF001
        done = task is not None and task.done()
        await collector.stop()
        return polled, stopped_at, count, done

    polled, stopped_at, final, done = asyncio.run(main())
    assert polled >= 3
    assert final == stopped_at and done  # the poller ended itself and scraped nothing more


def test_a_new_look_after_idle_scrapes_straight_away() -> None:
    ticker = Ticker()
    count = 0

    async def fetch(host: str, port: int) -> str:
        nonlocal count
        count += 1
        return scaled(count)

    async def main():
        collector = TrafficCollector(lambda: "127.0.0.1:9090", fetch=fetch, interval=0.01, clock=ticker, wall=lambda: ticker.now)
        await collector.summary("1m")
        ticker.now += traffic.IDLE_STOP_SECONDS
        await asyncio.sleep(0.05)  # the poller notices nobody is looking and ends
        before = count
        ticker.now += 300  # a long time later
        result = await collector.summary("1m")
        ticker.now += 5
        await collector.scrape_once()
        later = await collector.summary("1m")
        await collector.stop()
        return before, count, result, later

    before, after, result, later = asyncio.run(main())
    assert after > before  # a fresh scrape, not five-minute-old ones
    assert result == {"available": False, "reason": "warming_up"}  # the 5-minute hole is never turned into a rate
    assert later["available"] is True


def test_the_event_loop_is_not_blocked_by_parsing() -> None:
    """parse() and summarise() run in a worker thread: a big answer must not stall other coroutines."""
    import threading

    names: list[str] = []
    big = "".join(f'gatewayd_requests_total{{route="r{i}",status_class="2xx",error="none"}} {i}\n' for i in range(5000))

    async def fetch(host: str, port: int) -> str:
        return big

    async def main():
        collector = TrafficCollector(lambda: "127.0.0.1:9090", fetch=fetch, clock=Ticker(), wall=lambda: 0.0)
        original = traffic.parse

        def spy(text):
            names.append(threading.current_thread().name)
            return original(text)

        traffic.parse = spy
        try:
            await collector.scrape_once()
        finally:
            traffic.parse = original
            await collector.stop()

    asyncio.run(main())
    assert names and names[0] != threading.main_thread().name


def test_concurrent_first_looks_share_one_scrape() -> None:
    ticker = Ticker()
    fetches = 0

    async def fetch(host: str, port: int) -> str:
        nonlocal fetches
        fetches += 1
        await asyncio.sleep(0.05)  # long enough for the second caller to arrive while this one is in flight
        return scaled(fetches)

    async def main():
        collector = TrafficCollector(lambda: "127.0.0.1:9090", fetch=fetch, clock=ticker, wall=lambda: ticker.now)
        results = await asyncio.gather(*(collector.summary("5m") for _ in range(5)))
        stored = len(collector._scrapes)  # noqa: SLF001
        await collector.stop()
        return results, stored

    results, stored = asyncio.run(main())
    assert fetches == 1 and stored == 1  # one pair of scrapes 20 ms apart would have been a meaningless rate
    assert results == [{"available": False, "reason": "warming_up"}] * 5


def test_a_caller_that_gives_up_does_not_cancel_the_shared_scrape() -> None:
    ticker = Ticker()
    gate: asyncio.Event

    async def fetch(host: str, port: int) -> str:
        await gate.wait()
        return scaled(1)

    async def main():
        nonlocal gate
        gate = asyncio.Event()
        collector = TrafficCollector(lambda: "127.0.0.1:9090", fetch=fetch, clock=ticker, wall=lambda: ticker.now)
        first = asyncio.ensure_future(collector.scrape_once())
        await asyncio.sleep(0.01)
        second = asyncio.ensure_future(collector.scrape_once())
        await asyncio.sleep(0.01)
        first.cancel()  # the request that started it went away
        await asyncio.sleep(0.01)
        gate.set()
        await second  # still gets the shared answer
        stored = len(collector._scrapes)  # noqa: SLF001
        await collector.stop()
        return stored

    assert asyncio.run(main()) == 1


def test_an_out_of_order_or_duplicate_scrape_is_dropped_not_read_as_a_restart() -> None:
    collector = TrafficCollector(lambda: "127.0.0.1:9090", clock=Ticker(), wall=lambda: 0.0)
    newer, older = scrape(105.0, 2), scrape(100.0, 1)  # the older one finished parsing last
    collector._store(newer)  # noqa: SLF001
    collector._store(older)  # noqa: SLF001
    collector._store(scrape(105.0, 3))  # same instant: a duplicate  # noqa: SLF001
    assert [s.at for s in collector._scrapes] == [105.0]  # noqa: SLF001
    collector._store(scrape(110.0, 3))  # noqa: SLF001
    summary = summarise(list(collector._scrapes), 300)  # noqa: SLF001
    api = by(summary["routes"], "route_id", "api")
    assert api["rps"] == pytest.approx(21 / 5)  # 2 -> 3 is an increase of one sample, not a reset spike


def test_the_scrape_is_stamped_when_the_answer_arrives_not_after_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    ticker = Ticker()

    async def fetch(host: str, port: int) -> str:
        return SAMPLE

    original = traffic.parse

    def slow_parse(text):
        ticker.now += 3.0  # parsing (or a busy worker pool) takes time
        return original(text)

    monkeypatch.setattr(traffic, "parse", slow_parse)

    async def main():
        collector = TrafficCollector(lambda: "127.0.0.1:9090", fetch=fetch, clock=ticker, wall=lambda: ticker.now)
        await collector.scrape_once()
        stamped = collector._scrapes[-1].at  # noqa: SLF001
        await collector.stop()
        return stamped

    assert asyncio.run(main()) == 1000.0  # the clock before parse; the parse delay is not part of the scrape step


def test_an_unreachable_endpoint_is_not_redialled_by_every_poll() -> None:
    ticker = Ticker()
    fetches = 0

    async def fetch(host: str, port: int) -> str:
        nonlocal fetches
        fetches += 1
        raise TrafficUnavailable("metrics_unreachable")

    async def main():
        collector = TrafficCollector(lambda: "127.0.0.1:9090", fetch=fetch, clock=ticker, wall=lambda: ticker.now)
        answers = [await collector.summary("1m")]
        ticker.now += 1
        answers.append(await collector.summary("1m"))  # another tab, a second later: reuse the answer
        after_second = fetches
        ticker.now += 5
        answers.append(await collector.summary("1m"))
        await collector.stop()
        return answers, after_second

    answers, after_second = asyncio.run(main())
    assert after_second == 1 and fetches == 2
    assert answers == [{"available": False, "reason": "metrics_unreachable"}] * 3


def test_there_is_exactly_one_poller() -> None:
    async def fetch(host: str, port: int) -> str:
        return SAMPLE

    async def main():
        collector = TrafficCollector(lambda: "127.0.0.1:9090", fetch=fetch, interval=0.01, clock=Ticker(), wall=lambda: 0.0)
        await asyncio.gather(*(collector.summary("1m") for _ in range(4)))
        first = collector._task  # noqa: SLF001
        await collector.summary("5m")
        same = collector._task is first  # noqa: SLF001
        pollers = [t for t in asyncio.all_tasks() if t.get_coro().__qualname__.endswith("TrafficCollector._run")]
        await collector.stop()
        return same, len(pollers)

    assert asyncio.run(main()) == (True, 1)


def test_stop_survives_a_poller_that_failed() -> None:
    async def main():
        collector = TrafficCollector(lambda: "127.0.0.1:9090", clock=Ticker(), wall=lambda: 0.0)

        async def boom() -> None:
            raise RuntimeError("boom")

        collector._task = asyncio.get_running_loop().create_task(boom())  # noqa: SLF001
        await asyncio.sleep(0)
        await collector.stop()

    asyncio.run(main())


def test_a_capped_step_inside_an_uncapped_window_is_flagged_per_point() -> None:
    """The window total can be under the bound while one step is over it: the flag is per point."""
    def text(fast: int, slow: int) -> str:
        counts = (("0.005", fast), ("30", fast), ("+Inf", fast + slow))
        lines = [f'gatewayd_requests_total{{route="r",status_class="2xx",error="none"}} {fast + slow}']
        lines += [f'gatewayd_request_duration_seconds_bucket{{route="r",le="{le}"}} {n}' for le, n in counts]
        return "\n".join(lines) + "\n"

    scrapes = [Scrape(100.0, 100_000, parse(text(0, 0))), Scrape(105.0, 105_000, parse(text(1000, 0))),
               Scrape(110.0, 110_000, parse(text(1000, 10))), Scrape(115.0, 115_000, parse(text(2000, 10)))]
    route = by(summarise(scrapes, 300)["routes"], "route_id", "r")
    assert route["series"]["p95_capped"] == [False, True, False]
    assert route["series"]["p95_ms"][1] == 30_000.0
    assert route["p95_capped"] is False  # the window as a whole is dominated by fast requests
    assert len(route["series"]["p95_capped"]) == len(route["series"]["t"])
