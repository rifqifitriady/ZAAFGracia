"""A small in-process rate limit for `GET /auth/login`.

Why it exists: a pending login is created before the identity provider is asked anything, and the
store holds at most 1000 of them (the oldest goes first). Without a limit, one client that hits
`/auth/login` in a loop evicts the logins of people who are in the middle of signing in.

How it works: one token bucket per client address on the injected clock. A bucket holds at most
`LOGIN_BURST` tokens and gets `LOGIN_REFILL_PER_SECOND` back every second; every sign-in start takes
one. The numbers:

- 20 in a burst: a team that starts the day together behind one proxy address, or a person who
  retries after an IdP error a few times, never notices the limit.
- 0.5 a second (30 a minute): a person cannot start sign-ins faster than that. Over the 10 minutes a
  pending login lives, one address can start 20 + 0.5 * 600 = 320, a third of the 1000-entry store,
  so no single address can evict a genuine pending login.
- 4096 tracked addresses: the table is bounded, the least recently used address is dropped first. A
  dropped address only gets a fresh full bucket, which an attacker who rotates addresses had anyway.

The client address is the TCP peer (`proxy_headers` is off and `X-Forwarded-For` is never read, so it
cannot be spoofed). Behind a reverse proxy that is the proxy's address: every user then shares one
bucket, which is what the numbers above allow for. That also means a client at the proxy's front door
can take every token and keep all users from starting a sign-in for as long as it keeps at it
(sessions already open are not affected): the proxy must rate limit per real client.
An IPv6 client is its /64, so it cannot buy fresh buckets by changing its address inside that block.
That is a speed bump, not a defence: delegations are often /56 or /48 and a host can have many
prefixes, so a client with several prefixes, or a distributed flood, gets past a per-address bucket
(each bucket still holds one address to 320 starts in 10 minutes, but one attacker may hold many).
Only the proxy or a firewall in front can stop that.

It is per process, like the sessions: the console server runs one worker.
"""

from __future__ import annotations

import ipaddress
from collections import OrderedDict
from collections.abc import Callable

LOGIN_BURST = 20
LOGIN_REFILL_PER_SECOND = 0.5
MAX_TRACKED_CLIENTS = 4096


def client_key(peer: str | None) -> str:
    """The bucket of a peer address: an IPv4 address, or the /64 of an IPv6 one."""
    if not peer:
        return "unknown"
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


class ClientRateLimit:
    def __init__(
        self, *, burst: int = LOGIN_BURST, per_second: float = LOGIN_REFILL_PER_SECOND,
        clock: Callable[[], float], max_clients: int = MAX_TRACKED_CLIENTS,
    ) -> None:
        self._burst = float(burst)
        self._per_second = per_second
        self._clock = clock
        self._max_clients = max_clients
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()  # key -> (tokens, last update)

    def __len__(self) -> int:
        return len(self._buckets)

    def take(self, key: str) -> float:
        """Takes a token for `key`: 0.0 when there was one, else the seconds until the next one (nothing is taken)."""
        now = self._clock()
        tokens, updated = self._buckets.pop(key, (self._burst, now))
        # A clock that steps back counts as no time passed: it neither refunds tokens nor lets them go negative.
        tokens = min(self._burst, tokens + max(0.0, now - updated) * self._per_second)
        wait = 0.0
        if tokens >= 1.0:
            tokens -= 1.0
        else:
            wait = (1.0 - tokens) / self._per_second
        self._buckets[key] = (tokens, now)
        while len(self._buckets) > self._max_clients:
            self._buckets.popitem(last=False)
        return wait
