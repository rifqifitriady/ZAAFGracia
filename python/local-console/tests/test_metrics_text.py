from __future__ import annotations

import time
from pathlib import Path

import pytest

from zaaf_console.metrics_text import MAX_SERIES, MetricsFormatError, parse

SAMPLE = (Path(__file__).parent / "data" / "v7-metrics-sample.txt").read_text()


def test_parser_reads_the_captured_v7_answer() -> None:
    samples = parse(SAMPLE)
    five_xx = ("gatewayd_requests_total", frozenset({("route", "api"), ("status_class", "5xx"), ("error", "none")}))
    assert samples[five_xx] == 2
    assert samples[("gatewayd_request_duration_seconds_bucket", frozenset({("route", "api"), ("le", "+Inf")}))] == 21
    assert samples[("gatewayd_upstream_responses_total", frozenset({("backend", "flaky"), ("status_class", "error")}))] == 2
    assert samples[("gatewayd_in_flight", frozenset())] == 0
    assert samples[("gatewayd_request_duration_seconds_sum", frozenset({("route", "_none")}))] == pytest.approx(5.0292e-05)


@pytest.mark.parametrize(
    "bad",
    [
        'x{a="1" 1',  # unterminated labels
        "x 1 2 3",  # too many fields
        "x{a=1} 1",  # unquoted label value
        "x NaN",
        'x 1 nope',  # timestamp is not a number
        '{a="b"} 1',  # no name
        'x{a="1"b="2"} 1',  # no separator
        'x{a="1",a="2"} 1',  # duplicate label name
        'x{a="\\q"} 1',  # unknown escape
        "x",  # no value
        "x abc",
        "x 1_0",  # float() would take it; Prometheus text does not
        "x ١٢",  # Unicode digits are not Prometheus numbers
        "x 1 1_0",  # nor in a timestamp
        "x 0x10",
        "x infinity",
    ],
)
def test_parser_refuses_malformed_lines(bad: str) -> None:
    with pytest.raises(MetricsFormatError):
        parse(bad + "\n")


def test_parser_refuses_a_repeated_sample() -> None:
    with pytest.raises(MetricsFormatError):
        parse('x{a="1"} 1\nx{a="1"} 2\n')


def test_parser_unescapes_label_values_in_one_pass() -> None:
    samples = parse('x{route="a\\"b\\\\c",other="\\\\n"} 1\n')
    labels = dict(next(iter(samples))[1])
    assert labels["route"] == 'a"b\\c'
    assert labels["other"] == "\\n"  # an escaped backslash followed by n, not a newline


def test_parser_handles_braces_commas_and_spaces_inside_label_values() -> None:
    samples = parse('x{a="}, {",b="1",} 7 1700000000\n')
    ((name, labels), value), = samples.items()
    assert name == "x" and dict(labels) == {"a": "}, {", "b": "1"} and value == 7


def test_parser_accepts_infinities_and_ignores_comments_and_blank_lines() -> None:
    samples = parse('# HELP x h\n# TYPE x gauge\n\nx{le="+Inf"} +Inf\ny -Inf\n')
    assert samples[("x", frozenset({("le", "+Inf")}))] == float("inf")
    assert samples[("y", frozenset())] == float("-inf")


def test_parser_bounds_the_number_of_series() -> None:
    text = "".join(f'x{{i="{i}"}} 1\n' for i in range(MAX_SERIES + 1))
    with pytest.raises(MetricsFormatError):
        parse(text)
    assert len(parse(text[: text.rfind("x{")])) == MAX_SERIES


def test_error_messages_never_echo_the_scraped_text() -> None:
    with pytest.raises(MetricsFormatError) as error:
        parse('secret_route{a="1"b="2"} 1\n')
    assert "secret_route" not in str(error.value)


def test_a_huge_label_line_is_parsed_in_linear_time() -> None:
    """A repeated-label check that scans the labels so far is quadratic: 50 000 labels took over 20 s."""
    labels = ",".join(f'l{i}="v"' for i in range(50_000))
    started = time.monotonic()
    ((name, parsed), value), = parse(f"x{{{labels}}} 1\n").items()
    assert time.monotonic() - started < 5.0  # linear takes about 0.1 s; the generous bound avoids flakes
    assert len(parsed) == 50_000 and value == 1


def test_a_label_repeated_far_apart_on_a_huge_line_is_still_refused() -> None:
    labels = ",".join(f'l{i}="v"' for i in range(20_000))
    started = time.monotonic()
    with pytest.raises(MetricsFormatError, match="repeated label"):
        parse(f'x{{{labels},l0="again"}} 1\n')
    assert time.monotonic() - started < 5.0


def test_a_negative_value_is_refused_where_the_type_says_counter() -> None:
    with pytest.raises(MetricsFormatError):
        parse("# TYPE x_total counter\nx_total -1\n")
    with pytest.raises(MetricsFormatError):
        parse('# TYPE d histogram\nd_bucket{le="1"} -2\n')
    with pytest.raises(MetricsFormatError):
        parse("# TYPE d histogram\nd_count -1\n")
    with pytest.raises(MetricsFormatError):
        parse("# TYPE x_total counter\nx_total -Inf\n")
    # gauges may be negative, and an untyped sample is not guessed at
    assert parse("# TYPE g gauge\ng -3\nu -4\n") == {("g", frozenset()): -3.0, ("u", frozenset()): -4.0}


def test_the_captured_answer_declares_counter_types_the_parser_checks() -> None:
    assert "# TYPE gatewayd_requests_total counter" in SAMPLE  # the real answer is covered by the negative check


def test_unicode_line_separators_inside_a_label_do_not_split_the_line() -> None:
    samples = parse('x{route="a\u2028b\x85c"} 1\ny 2\n')
    assert dict(next(iter(samples))[1])["route"] == "a\u2028b\x85c" and len(samples) == 2


def test_windows_line_endings_are_accepted() -> None:
    assert parse("x 1\r\ny 2\r\n") == {("x", frozenset()): 1.0, ("y", frozenset()): 2.0}
