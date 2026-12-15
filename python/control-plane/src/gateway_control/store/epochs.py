"""`set_epochs` (C2 spec §6, §8): one epoch per deployment set, from 1, raised only by `fence`.

A fence takes nodes' reported epochs into account (a restore can roll the epoch back), but a node
is not trusted to choose the new epoch freely (review MF1, security M1): a reported epoch more than
`MAX_EPOCH_JUMP` above the current one refuses the fence, and the epoch never passes `EPOCH_MAX`.
Without these bounds one compromised node could report 2^63-2 and leave its set unable to fence
for good: the epoch only increases, and the next fence would overflow `bigint`."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from gateway_control.store.pool import Connection

# The largest step one fence may take because of what nodes report. Each fence raises the epoch by
# at least 1 and fences are rare, manual admin actions, so a restore loses at most the few fences
# made between the backup and the restore; 1000 is far above that, and still leaves
# (2^63-1) / 1000 > 9 * 10^15 fences before the epoch could run out at the largest allowed steps.
MAX_EPOCH_JUMP = 1000
EPOCH_MAX = 2**63 - 1  # `set_epochs.epoch` is a bigint, and nodes accept 1..2^63-1 (spec §5.1)
# At most this many node ids go into a 409 body and an audit row.
MAX_REPORTERS = 20


@dataclass(frozen=True)
class Reporter:
    node_id: str
    reported_epoch: int


class ReportedEpochOutOfRange(Exception):
    """Nodes of the set report an epoch above `current + MAX_EPOCH_JUMP`, highest first."""

    def __init__(self, reporters: list[Reporter]) -> None:
        super().__init__("reported_epoch_out_of_range")
        self.reporters = reporters


class EpochExhausted(Exception):
    """The new epoch would pass `EPOCH_MAX`."""


@dataclass(frozen=True)
class Fenced:
    previous: int
    epoch: int
    # Nodes that reported an epoch above `previous`, highest first (at most MAX_REPORTERS).
    reporters: list[Reporter]


async def get(conn: Connection, set_id: UUID) -> int:
    cursor = await conn.execute("SELECT epoch FROM set_epochs WHERE set_id = %s", (set_id,))
    row = await cursor.fetchone()
    assert row is not None, "every set has an epoch row (0002 trigger)"
    return int(row["epoch"])


async def fence(conn: Connection, set_id: UUID, actor: str) -> Fenced:
    """Raises the epoch to max(current, highest epoch a node of the set reported in Hello) + 1.
    Call inside a transaction that holds the set lock. Raises ReportedEpochOutOfRange or
    EpochExhausted, and then changes nothing."""
    previous = await get(conn, set_id)
    cursor = await conn.execute(
        """SELECT s.node_id, s.reported_epoch
           FROM node_status s JOIN node_identities n ON n.node_id = s.node_id
           WHERE n.set_id = %s AND s.reported_epoch > %s
           ORDER BY s.reported_epoch DESC, s.node_id""",
        (set_id, previous),
    )
    above = [Reporter(row["node_id"], int(row["reported_epoch"])) for row in await cursor.fetchall()]
    out_of_range = [r for r in above if r.reported_epoch > previous + MAX_EPOCH_JUMP]
    if out_of_range:
        raise ReportedEpochOutOfRange(out_of_range[:MAX_REPORTERS])
    epoch = max([previous, *(r.reported_epoch for r in above)]) + 1
    if epoch > EPOCH_MAX:
        raise EpochExhausted()
    await conn.execute(
        "UPDATE set_epochs SET epoch = %s, updated_by = %s, updated_at = now() WHERE set_id = %s",
        (epoch, actor, set_id),
    )
    return Fenced(previous, epoch, above[:MAX_REPORTERS])
