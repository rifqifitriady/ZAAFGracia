from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest

from zaaf_console.history import (
    MAX_GAP_SECONDS,
    OTHER_ROUTE,
    RETENTION_DAYS,
    TOTAL_ROUTE,
    HistoryRecorder,
    HistoryStore,
    HourRow,
    Increase,
)
from zaaf_console.traffic import TrafficUnavailable

HOUR = 3600
START = 1_800_000_000  # a realistic wall clock, on an hour boundary


def metrics(**routes: tuple[int, int, int]) -> str:
    """A scrape holding only `gatewayd_requests_total`: route -> (2xx, 4xx, 5xx) cumulative counts."""
    lines = ["# HELP gatewayd_requests_total Requests.", "# TYPE gatewayd_requests_total counter"]
    for route, (ok, e4, e5) in routes.items():
        for status, value in (("2xx", ok), ("4xx", e4), ("5xx", e5)):
            if value:
                lines.append(f'gatewayd_requests_total{{route="{route}",status_class="{status}",error="none"}} {value}')
    return "\n".join(lines) + "\n"


class Rig:
    """A recorder on a temporary store with a scripted clock and scripted answers."""

    def __init__(self, tmp_path: Path, address: str | None = "127.0.0.1:19090") -> None:
        self.mono = 1000.0
        self.wall = START + 30.0  # 30 s into the first hour
        self.address = address
        self.answers: list[str | Exception] = []
        self.calls: list[tuple[str, int]] = []
        self.store = HistoryStore(tmp_path / "history.sqlite")
        self.recorder = HistoryRecorder(
            self.store,
            lambda: self.address,
            fetch=self._fetch,
            clock=lambda: self.mono,
            wall=lambda: self.wall,
        )

    async def _fetch(self, host: str, port: int) -> str:
        self.calls.append((host, port))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def tick(self, text: str | Exception, advance: float = 60.0) -> None:
        """Moves both clocks by `advance` seconds and runs one scrape that answers `text`."""
        self.mono += advance
        self.wall += advance
        self.answers.append(text)
        asyncio.run(self.recorder.tick())

    def total(self) -> list[HourRow]:
        return self.store.read(0, TOTAL_ROUTE)


def test_the_first_scrape_records_nothing_the_second_records_the_increase(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick(metrics(orders=(10, 2, 1)), advance=0)
    assert rig.total() == []
    rig.tick(metrics(orders=(25, 3, 4)))
    assert rig.store.read(0, "orders") == [HourRow(START, 19, 1, 3, 60)]
    assert rig.total() == [HourRow(START, 19, 1, 3, 60)]


def test_the_interval_belongs_to_the_utc_hour_of_the_later_scrape(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.wall = START + HOUR - 20  # the first scrape is in the first hour
    rig.tick(metrics(orders=(10, 0, 0)), advance=0)
    rig.tick(metrics(orders=(30, 0, 0)), advance=60)  # 40 s into the second hour
    assert [row.hour_utc for row in rig.total()] == [START + HOUR]
    assert rig.total()[0].requests == 20


def test_an_interval_more_than_150_seconds_long_is_a_gap_and_counts_nothing(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick(metrics(orders=(10, 0, 0)), advance=0)
    rig.tick(metrics(orders=(500, 0, 0)), advance=MAX_GAP_SECONDS + 1)
    assert rig.total() == []
    # The scrape after the gap pairs with the one before it, not with the lost one.
    rig.tick(metrics(orders=(530, 0, 0)), advance=60)
    assert rig.total()[0].requests == 30


def test_exactly_150_seconds_is_still_counted_with_its_length(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick(metrics(orders=(10, 0, 0)), advance=0)
    rig.tick(metrics(orders=(40, 0, 0)), advance=MAX_GAP_SECONDS)
    assert rig.total() == [HourRow(START, 30, 0, 0, 150)]


def test_a_counter_reset_counts_the_new_value_as_the_increase(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick(metrics(orders=(100, 10, 5)), advance=0)
    rig.tick(metrics(orders=(4, 1, 0)))  # gatewayd restarted and counted these since
    assert rig.total() == [HourRow(START, 5, 1, 0, 60)]


def series(*lines: tuple[str, str, int]) -> str:
    """A scrape of one route `orders` from (status_class, error, count) series."""
    return "".join(
        f'gatewayd_requests_total{{route="orders",status_class="{status}",error="{error}"}} {value}\n'
        for status, error, value in lines
    )


def test_a_reset_is_found_per_series_so_the_other_series_keep_their_increase(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick(metrics(orders=(100, 0, 10)), advance=0)
    rig.tick(metrics(orders=(150, 0, 5)))  # the 5xx counter restarted, the 2xx counter did not
    assert rig.total() == [HourRow(START, 55, 0, 5, 60)]  # 50 more 2xx, and the 5 counted since the 5xx counter restarted


def test_a_restart_whose_new_total_is_larger_still_counts_every_new_request(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick(series(("2xx", "none", 5)), advance=0)
    rig.tick(series(("2xx", "none", 4), ("5xx", "upstream", 6)))  # 4 counted since the restart, plus a new series
    assert rig.total() == [HourRow(START, 10, 0, 6, 60)]


def test_series_that_differ_only_in_the_error_label_are_told_apart(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick(series(("5xx", "none", 10), ("5xx", "timeout", 50)), advance=0)
    rig.tick(series(("5xx", "none", 12), ("5xx", "timeout", 3)))
    assert rig.total() == [HourRow(START, 5, 0, 5, 60)]


def test_counters_that_overflow_when_summed_skip_the_interval_instead_of_raising(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rig = Rig(tmp_path)
    huge = series(("2xx", "none", 10**308), ("2xx", "timeout", 10**308))
    with caplog.at_level(logging.WARNING, logger="zaaf_console.history"):
        rig.tick(series(("2xx", "none", 1), ("2xx", "timeout", 1)), advance=0)
        rig.tick(huge)
        assert rig.recorder._scrape_reason == "metrics_invalid"  # noqa: SLF001
        rig.tick(series(("2xx", "none", 1), ("2xx", "timeout", 1)))  # a restart again: finite increases
        rig.tick(huge)
        assert len([r for r in caplog.records if r.name == "zaaf_console.history"]) == 1
    assert rig.total() == [HourRow(START, 2, 0, 0, 60)]  # only the restart in between was counted
    rig.tick(huge)
    assert rig.recorder._scrape_reason is None  # noqa: SLF001


def test_a_route_that_appears_between_two_scrapes_counts_from_zero(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick(metrics(orders=(10, 0, 0)), advance=0)
    rig.tick(metrics(orders=(10, 0, 0), site=(7, 0, 0)))
    assert rig.store.read(0, "site")[0].requests == 7
    assert rig.store.read(0, "orders")[0].requests == 0


def test_requests_of_every_status_class_count_toward_the_total_and_only_4xx_and_5xx_toward_theirs(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick(metrics(orders=(0, 0, 0)), advance=0)
    rig.tick(metrics(orders=(6, 3, 1)))
    assert rig.total() == [HourRow(START, 10, 3, 1, 60)]


def test_an_unreachable_gateway_is_remembered_and_the_recorder_keeps_going(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick(metrics(orders=(10, 0, 0)), advance=0)
    rig.tick(TrafficUnavailable("metrics_unreachable"))
    assert rig.recorder._scrape_reason == "metrics_unreachable"  # noqa: SLF001
    rig.tick(metrics(orders=(40, 0, 0)))  # 120 s after the last good scrape: still one counted interval
    assert rig.total() == [HourRow(START, 30, 0, 0, 120)]
    assert rig.recorder._scrape_reason is None  # noqa: SLF001


def test_garbage_and_oserror_are_scrape_failures_not_crashes(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick("this is not metrics\n", advance=0)
    assert rig.recorder._scrape_reason == "metrics_invalid"  # noqa: SLF001
    rig.tick(ConnectionRefusedError())
    assert rig.recorder._scrape_reason == "metrics_unreachable"  # noqa: SLF001


def test_another_metrics_address_starts_over_instead_of_pairing_two_counter_sets(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick(metrics(orders=(10, 0, 0)), advance=0)
    rig.address = "127.0.0.1:19091"
    rig.tick(metrics(orders=(500, 0, 0)))
    assert rig.total() == []
    rig.tick(metrics(orders=(510, 0, 0)))
    assert rig.total()[0].requests == 10
    assert rig.calls[-1] == ("127.0.0.1", 19091)


def test_no_loopback_address_means_no_scrape_and_a_reason(tmp_path: Path) -> None:
    for address, reason in ((None, "telemetry_disabled"), ("0.0.0.0:9090", "metrics_not_loopback"), ("127.0.0.1:0", "metrics_port_unknown")):
        folder = tmp_path / reason
        folder.mkdir()
        rig = Rig(folder, address)
        asyncio.run(rig.recorder.tick())
        assert rig.calls == []
        assert rig.recorder._scrape_reason == reason  # noqa: SLF001


def test_rows_older_than_36_days_are_deleted_once_per_hour(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    cutoff = START - RETENTION_DAYS * 24 * HOUR
    rig.store.add(cutoff - HOUR, {"a": Increase(1, 0, 0)}, 60)
    rig.store.add(cutoff, {"a": Increase(1, 0, 0)}, 60)
    rig.tick(metrics(orders=(1, 0, 0)), advance=0)
    assert [row.hour_utc for row in rig.store.read(0, TOTAL_ROUTE)] == [cutoff]
    rig.store.add(cutoff - HOUR, {"a": Increase(1, 0, 0)}, 60)  # written after the delete, same hour
    rig.tick(metrics(orders=(2, 0, 0)))
    assert cutoff - HOUR in [row.hour_utc for row in rig.store.read(0, TOTAL_ROUTE)]
    rig.tick(metrics(orders=(3, 0, 0)), advance=HOUR)  # a later hour: the delete runs again
    assert cutoff - HOUR not in [row.hour_utc for row in rig.store.read(0, TOTAL_ROUTE)]


def test_a_store_that_cannot_be_written_is_logged_once_per_hour_and_the_recorder_keeps_running(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rig = Rig(tmp_path)
    broken = tmp_path / "broken"
    broken.mkdir()
    rig.store._path = broken  # noqa: SLF001 - a directory where the file should be
    with caplog.at_level(logging.WARNING, logger="zaaf_console.history"):
        rig.tick(metrics(orders=(10, 0, 0)), advance=0)
        rig.tick(metrics(orders=(20, 0, 0)))
        rig.tick(metrics(orders=(30, 0, 0)))
        assert len([r for r in caplog.records if r.name == "zaaf_console.history"]) == 1
        rig.tick(metrics(orders=(40, 0, 0)), advance=HOUR)
        assert len([r for r in caplog.records if r.name == "zaaf_console.history"]) == 2
    answer = asyncio.run(rig.recorder.answer(None))
    assert answer == {"available": False, "reason": "history_unavailable"}


def test_answer_shape_route_filter_and_the_35_day_window(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    now_hour = START
    window_start = now_hour - 35 * 24 * HOUR
    rig.store.add(window_start - HOUR, {"old": Increase(9, 0, 0)}, 60)  # outside the window
    rig.store.add(window_start, {"orders": Increase(10, 1, 2)}, 60)
    rig.store.add(now_hour, {"orders": Increase(5, 0, 0), "site": Increase(3, 0, 0)}, 120)
    everything = asyncio.run(rig.recorder.answer(None))
    assert everything == {
        "available": True,
        "days": 35,
        "now_ms": int(rig.wall * 1000),
        "hours": [
            {"t_ms": window_start * 1000, "requests": 10, "r4xx": 1, "r5xx": 2, "covered_s": 60},
            {"t_ms": now_hour * 1000, "requests": 8, "r4xx": 0, "r5xx": 0, "covered_s": 120},
        ],
        "routes": ["orders", "site"],
    }
    site = asyncio.run(rig.recorder.answer("site"))
    assert [h["requests"] for h in site["hours"]] == [0, 3]
    assert [h["covered_s"] for h in site["hours"]] == [60, 120]
    assert site["routes"] == ["orders", "site"]


def test_without_history_the_answer_says_why_the_gateway_cannot_be_read(tmp_path: Path) -> None:
    rig = Rig(tmp_path, address=None)
    asyncio.run(rig.recorder.tick())
    assert asyncio.run(rig.recorder.answer(None)) == {"available": False, "reason": "telemetry_disabled"}


def test_with_history_the_answer_is_available_even_when_the_gateway_cannot_be_read_now(tmp_path: Path) -> None:
    rig = Rig(tmp_path, address=None)
    rig.store.add(START, {"orders": Increase(5, 0, 0)}, 60)
    asyncio.run(rig.recorder.tick())
    answer = asyncio.run(rig.recorder.answer(None))
    assert answer["available"] is True and len(answer["hours"]) == 1


def test_no_history_yet_and_a_healthy_gateway_is_an_empty_available_answer(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.tick(metrics(orders=(10, 0, 0)), advance=0)
    answer = asyncio.run(rig.recorder.answer(None))
    assert answer["available"] is True and answer["hours"] == [] and answer["routes"] == []


def test_start_scrapes_at_once_and_stop_ends_the_task(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.answers.append(metrics(orders=(1, 0, 0)))

    async def run() -> None:
        rig.recorder.start()
        for _ in range(100):
            if rig.calls:
                break
            await asyncio.sleep(0.01)
        assert rig.calls == [("127.0.0.1", 19090)]
        task = rig.recorder._task  # noqa: SLF001
        await rig.recorder.stop()
        assert task is not None and task.cancelled()
        assert rig.recorder._task is None  # noqa: SLF001

    asyncio.run(run())


def test_an_unexpected_error_has_its_own_message_and_its_own_hour_marker(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rig = Rig(tmp_path)

    async def boom() -> None:
        raise RuntimeError("surprise")

    async def run() -> None:
        rig.recorder.tick = boom  # type: ignore[method-assign]
        rig.recorder._interval = 0.01  # noqa: SLF001
        rig.recorder.start()
        await asyncio.sleep(0.1)
        await rig.recorder.stop()

    with caplog.at_level(logging.WARNING, logger="zaaf_console.history"):
        asyncio.run(run())
        messages = [r.getMessage() for r in caplog.records if r.name == "zaaf_console.history"]
        assert len(messages) == 1
        assert "unexpected" in messages[0] and "could not be written" not in messages[0]
        # A write failure in the same hour is still reported: the two do not share a marker.
        rig.recorder._log_once_per_hour(  # noqa: SLF001
            "write", int(rig.wall // HOUR) * HOUR, "The traffic history could not be written (%s); it is tried again every minute.", "x"
        )
        assert len([r for r in caplog.records if r.name == "zaaf_console.history"]) == 2


def test_stop_does_not_swallow_the_cancellation_of_its_own_caller(tmp_path: Path) -> None:
    rig = Rig(tmp_path)

    async def run() -> None:
        release = asyncio.Event()

        async def stubborn() -> None:
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass  # slow to stop: stop() is still waiting for it

        rig.recorder._task = asyncio.get_running_loop().create_task(stubborn())  # noqa: SLF001
        await asyncio.sleep(0)
        stopper = asyncio.get_running_loop().create_task(rig.recorder.stop())
        await asyncio.sleep(0.01)
        stopper.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await stopper

    asyncio.run(run())


def test_the_fold_id_is_a_valid_route_to_ask_for(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.store.add(START, {OTHER_ROUTE: Increase(4, 0, 0)}, 60)
    answer = asyncio.run(rig.recorder.answer(OTHER_ROUTE))
    assert answer["hours"][0]["requests"] == 4
