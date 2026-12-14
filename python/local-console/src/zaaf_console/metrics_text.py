"""A strict, bounded parser for the Prometheus text format 0.0.4 that gatewayd's `/metrics` serves (V7).

Sample lines are read; `# HELP` and blank lines are skipped. `# TYPE name counter|histogram|summary` is
remembered, and a negative value (or `-Inf`) for such a family (`name`, `name_total`, `name_bucket`,
`name_count`) is refused, because a counter cannot be negative. A sample without a `# TYPE` is not guessed
at. A malformed line, a repeated sample or more than `MAX_SERIES` samples makes the whole scrape invalid
(`MetricsFormatError`), so a half-understood answer is never turned into numbers. Numbers are plain ASCII
decimals, `+Inf`, `-Inf` or `Inf` (no `1_0`, no other-script digits, no `infinity`). Lines end at `\n`
only: U+2028, `\x85` and the like may sit inside a label value. Error messages name a line number, never
the text.
"""

from __future__ import annotations

import math
import re

MAX_SERIES = 10_000
_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\\n]|\\.)*)"')
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_INTEGER = re.compile(r"[+-]?[0-9]+")
_TYPE = re.compile(r"# TYPE ([a-zA-Z_:][a-zA-Z0-9_:]*) (counter|histogram|summary)\s*")
_COUNTER_SUFFIXES = ("_total", "_bucket", "_count")
_ESCAPE = re.compile(r"\\(.)")
_ESCAPED = {"\\": "\\", '"': '"', "n": "\n"}

Labels = frozenset[tuple[str, str]]
Samples = dict[tuple[str, Labels], float]


class MetricsFormatError(ValueError):
    """The scrape is not Prometheus text 0.0.4 as expected. The message never holds the text."""


def _unescape(value: str) -> str:
    """One pass, so an escaped backslash followed by `n` stays a backslash and an `n`."""

    def one(match: re.Match[str]) -> str:
        escaped = _ESCAPED.get(match.group(1))
        if escaped is None:
            raise ValueError("escape")
        return escaped

    return _ESCAPE.sub(one, value)


def _number(text: str) -> float:
    if text in ("+Inf", "Inf"):
        return math.inf
    if text == "-Inf":
        return -math.inf
    if _NUMBER.fullmatch(text) is None:  # float() alone would take `1_0`, `١٢`, `infinity` and `NaN`
        raise ValueError("number")
    return float(text)


def _is_counter(name: str, counters: set[str]) -> bool:
    if name in counters:
        return True
    return any(name.endswith(suffix) and name[: -len(suffix)] in counters for suffix in _COUNTER_SUFFIXES)


def _labels(rest: str, number: int) -> tuple[list[tuple[str, str]], str]:
    """Reads `{a="1",b="2"}` at the start of `rest`; returns the pairs and what follows the brace."""
    labels: list[tuple[str, str]] = []
    seen: set[str] = set()
    position = 1
    while True:
        if position >= len(rest):
            raise MetricsFormatError(f"line {number}: unterminated labels")
        if rest[position] == "}":
            return labels, rest[position + 1:]
        label = _LABEL.match(rest, position)
        if label is None:
            raise MetricsFormatError(f"line {number}: bad label")
        name = label.group(1)
        if name in seen:  # a set, so a line with many labels stays linear
            raise MetricsFormatError(f"line {number}: repeated label")
        seen.add(name)
        try:
            labels.append((name, _unescape(label.group(2))))
        except ValueError:
            raise MetricsFormatError(f"line {number}: bad escape") from None
        position = label.end()
        if position < len(rest) and rest[position] == ",":
            position += 1
        elif position >= len(rest) or rest[position] != "}":
            raise MetricsFormatError(f"line {number}: bad label separator")


def parse(text: str) -> Samples:
    samples: Samples = {}
    counters: set[str] = set()
    for number, line in enumerate(text.split("\n"), start=1):
        line = line.removesuffix("\r")
        if not line:
            continue
        if line.startswith("#"):
            declared = _TYPE.fullmatch(line)
            if declared is not None:
                counters.add(declared.group(1))
            continue
        match = _NAME.match(line)
        if match is None:
            raise MetricsFormatError(f"line {number}: no metric name")
        name, rest = match.group(0), line[match.end():]
        labels: list[tuple[str, str]] = []
        if rest.startswith("{"):
            labels, rest = _labels(rest, number)
        fields = rest.split()
        if len(fields) not in (1, 2):  # value, optional timestamp
            raise MetricsFormatError(f"line {number}: bad sample")
        try:
            value = _number(fields[0])
            if len(fields) == 2:
                if _INTEGER.fullmatch(fields[1]) is None:
                    raise ValueError("timestamp")
        except ValueError:
            raise MetricsFormatError(f"line {number}: bad value") from None
        if value < 0 and _is_counter(name, counters):
            raise MetricsFormatError(f"line {number}: negative counter")
        key = (name, frozenset(labels))
        if key in samples:
            raise MetricsFormatError(f"line {number}: repeated sample")
        samples[key] = value
        if len(samples) > MAX_SERIES:
            raise MetricsFormatError("too many series")
    return samples
