"""A strict, bounded parser for the Prometheus text format 0.0.4 that gatewayd's `/metrics` serves (V7).

Only sample lines are read; `# HELP` / `# TYPE` and blank lines are skipped. A malformed line, a repeated
sample or more than `MAX_SERIES` samples makes the whole scrape invalid (`MetricsFormatError`), so a
half-understood answer is never turned into numbers. Error messages name a line number, never the text.
"""

from __future__ import annotations

import math
import re

MAX_SERIES = 10_000
_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\\n]|\\.)*)"')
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
    if text == "+Inf":
        return math.inf
    if text == "-Inf":
        return -math.inf
    value = float(text)  # ValueError on garbage; "NaN" parses and is refused below
    if math.isnan(value):
        raise ValueError("NaN")
    return value


def _labels(rest: str, number: int) -> tuple[list[tuple[str, str]], str]:
    """Reads `{a="1",b="2"}` at the start of `rest`; returns the pairs and what follows the brace."""
    labels: list[tuple[str, str]] = []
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
        if any(name == seen for seen, _ in labels):
            raise MetricsFormatError(f"line {number}: repeated label")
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
    for number, line in enumerate(text.splitlines(), start=1):
        if not line or line.startswith("#"):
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
                int(fields[1])
        except ValueError:
            raise MetricsFormatError(f"line {number}: bad value") from None
        key = (name, frozenset(labels))
        if key in samples:
            raise MetricsFormatError(f"line {number}: repeated sample")
        samples[key] = value
        if len(samples) > MAX_SERIES:
            raise MetricsFormatError("too many series")
    return samples
