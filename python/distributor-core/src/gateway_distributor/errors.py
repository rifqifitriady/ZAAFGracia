"""The one exception a host interface raises to say "temporarily unavailable"."""

from __future__ import annotations


class SourceError(Exception):
    """Raised by a host's `NodeRegistry`, `StatusSink` or `SnapshotSource` when it cannot answer for a
    temporary reason (a database or API outage). `code` is a short fixed word such as
    `database_unavailable`; the core ends the stream with `UNAVAILABLE <code>` and the node backs off.
    The message is never sent to a node."""

    code: str

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
