# Evidence: Kubernetes controller skeleton, K1b

What was run for slice K1b (the controller skeleton, `python/controller`), and what was not. The results below come from a
development run on a macOS machine. Nothing here was run against a real Kubernetes API server: every test talks to the
in-process fake server in `python/controller/tests/fake_kube.py`. The CI cells record the GitHub Actions runs of the pull request on Linux.

## What was run

```sh
cd python/controller
python3 -m venv .venv   # this run: uv venv --seed --python 3.12 .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
.venv/bin/python -m pytest -q
.venv/bin/gateway-controller check --config ../../examples/kubernetes/controller-config.json
```

| Item | Value |
|---|---|
| Date | 28 December 2026 |
| Host | macOS 27.3 on Apple silicon (arm64), a development machine |
| Python | CPython 3.12.13 (managed by `uv`); CI uses the Python 3.12 of Ubuntu 24.04 |
| Tests | 173 passed |
| Time of the whole suite | 42 to 45 s over three full runs on this machine (the slowest tests start a real process and measure memory of a relist) |
| Flaky tests seen | none in three full runs; across further runs of `test_controller.py` alone, `test_a_namespace_cannot_starve_the_others...` timed out waiting for the give-back about once in ten to fifteen runs, and does so on the code before this change too (cause not found) |
| `ruff check --select F,E9,B` | clean on the sources and tests (`ruff` 0.17.8 through `uvx`; it is not in the lock) |
| `check` on the shipped example | `config ok`, exit status 0 |
| `controller` job in CI (tests, `check`) | passed on Linux amd64 in both CI runs of the pull request, the second at commit `710cc8a` |
| `image` job in CI (build, container checks, package check, Trivy scan) | the first run failed only its scan, on four fixed high findings in the base image (libc and the login tools); with the final stage upgrading the base packages, every step passed at commit `710cc8a`, the scan included |
| Other workflows at commit `710cc8a` | Rust, Package (amd64 and arm64), control-plane, local, managed and web console and plugin server all passed |

Each new test file was run before its sources existed and failed with an import error, and passed once they were added.

## What the tests cover

| File | Tests | Covers |
|---|---|---|
| `test_logs.py` | 4 | One JSON object per line; the closed field list |
| `test_settings.py` | 42 | Defaults, bounds, unknown keys (including the K1c keys), errors that name a key and never a value, the namespace limits, the leader timing rule (a combination that lets leader work outlive the Lease is refused), an invalid CA file, the schema file against the parser |
| `test_health_metrics.py` | 10 | Prometheus text, full-precision counters, closed label sets, the series cap, `/health/live`, `/health/ready`, `/metrics`, the closed reason list, a failing check answered 503, the connection limit |
| `test_watch_queue.py` | 13 | Deduplication, dirty-while-processing, one worker per key, delays, backoff 1 s to 300 s with jitter, the cap, the worker, the resync |
| `test_kube.py` | 22 | Paging, token re-read, preconditions, typed errors, watch with bookmarks, 410 as an event and as a status, the read deadline, partial metadata, discovery, wire paths, TLS against the configured CA (and refusal of another CA), proxy variables ignored, redirects refused, a watch line and a list page cut off while they are read, the token absent from every error, a stuck watch never delaying a Lease request |
| `test_watch.py` | 30 | First list, events, 410 relist with diff and atomic swap, relist rate limit, re-watch, stall, foreign objects, the store cap and overflow, missing CRD (and its removal), 403, 401, unreachable API, a relist request that survives an API error, trust after a failure, the memory of a relist of a large foreign population, the trimmed objects kept for the oldest `retain` only, informers that share list slots, a relist asked for during a list, adaptive page size, a floor between watches, unbounded names ignored |
| `test_leader.py` | 21 | Free Lease, missing Lease, monotonic takeover with a skewed `renewTime`, renew deadline, a hung request cut at the deadline, the age of a renewal, conflicts, release, a failing start hook, a Lease held by another, two replicas, the latest possible stop of leader work for every accepted timing, a failure forgotten while not competing, a release that ends cleanly on an unexpected answer |
| `test_controller.py` | 22 | Readiness reasons, leader-only workers, shutdown with release, the shared cap (fair division, borrowing, give-back, promotion across namespaces), the memory of four namespaces that relist together, the overflow keys and the queue cap, a cancellation during shutdown, pod overflow, the RBAC pin, a busy health address, a failing handler, the queue cap, a dead informer, a failing start hook and a dead worker, readiness during a routine relist, a standby that queues nothing, an emptied queue after leadership is lost |
| `test_main.py` | 9 | `check`, argument errors, `run` outside a cluster, a real process that serves and exits 0 on SIGTERM with the Lease released and a generated token found nowhere in its output, exit 1 when a task dies, exit 2 for a CA file that holds no certificate, core dumps off, TLS verification of the client the process builds, a connection for every informer |

## Breaks to repeat

The checks that change the code on purpose and expect a named test to fail (and pass again once the change is undone) have
not been repeated on this branch, so no outcome is recorded here. The table is added when they have been made.

## Not run

- Linux and the Python 3.12 of Ubuntu 24.04 outside CI. On the development machine the hash-checked `pip install` of the lock was
  run into a virtual environment made by `uv`, not by `python3 -m venv`; CI runs the suite on Ubuntu 24.04.
- `docker build -f deploy/Dockerfile.controller`, the container checks, the image-content check and the Trivy scan of the `image` job, outside CI. The pip steps of the
  Dockerfile were run on the macOS machine against the locks, in environments made by `uv`: the runtime environment held the seven
  packages that install on this platform and the controller, `pip` was absent from it, and none of `pip`, `pytest`, `pluggy`,
  `iniconfig`, `pygments`, `colorama` or `setuptools` could be found by `importlib`; `check` ran from it and printed `config ok`.
- `kind` and any real Kubernetes API server. The fake server's behaviour for watches, bookmarks, 410, partial-metadata
  lists and Lease updates is an assumption until K1d's `kind` suite runs.
- Memory and latency under load. The size claims are two bounds that tests check: a relist of 1200 foreign Gateways of 100 KB each,
  in pages of 100, peaks under 40 MiB (holding every page would be over 120 MiB), and four namespaces of 400 heavy own Gateways
  that relist together peak under 36 MiB. The figures of a real process are K1d's.
