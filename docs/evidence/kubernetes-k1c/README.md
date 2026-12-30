# Evidence: Kubernetes ownership, ledger, adapter and node, K1c

What was run for slice K1c, and what was not. The results below come from a development run on a macOS machine. Nothing here was run
against a real Kubernetes API server: every controller test talks to the in-process fake server in `python/controller/tests/fake_kube.py`,
and the node tests use a real `gatewayd` and a real distributor core over mutual TLS on loopback. The `kind` suite is K1d.

## What was run

```sh
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --locked --workspace
cargo build --release --locked -p gatewayd

cd python/controller
uv pip compile pyproject.toml requirements-build.in --extra test --universal --python-version 3.12 \
  --generate-hashes --exclude-newer 2026-11-30 --output-file requirements.lock
uv pip compile pyproject.toml --universal --python-version 3.12 \
  --generate-hashes --exclude-newer 2026-11-30 --output-file requirements-runtime.lock
uv venv --python 3.12 .venv   # this run; CI uses python3 -m venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e ../distributor-core
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
ZAAF_GATEWAYD=../../target/release/gatewayd .venv/bin/python -m pytest -q
.venv/bin/gateway-controller check --config ../../examples/kubernetes/controller-config.json
```

| Item | Value |
|---|---|
| Date | 29 December 2026; the controller and core counts updated on 30 December 2026 |
| Host | macOS 27.3 on Apple silicon (arm64), a development machine, often under heavy load (load average 6 to 46 during the runs) |
| Python | CPython 3.12 (managed by `uv`) |
| Controller tests | 509 passed with the real `gatewayd` in the development environment on 30 December 2026, in four full runs at load average 2 to 9: 87.9 s, then 2 failed and 507 passed (155.3 s; `test_service.py::test_a_second_replica_refuses_nodes_and_takes_over_when_the_first_stops`, where the test process made no progress for about 60 s so the Lease expired, and the `test_watch.py` request count described below; both passed five times in a row on their own), then 88.0 s and 92.6 s. Before the changes of 30 December, 494 passed in an environment built as the commands above build it (a new virtual environment: hash-checked lock, then the core and the controller with `--no-deps`), without any `PYTHONPATH`, and twice in a row in the development environment (88.7 s and 82.2 s) |
| Distributor core tests | 63 passed, 1 failed: `test_independence.py` runs `python -I`, which does not see the core when it is put on the path with `PYTHONPATH` rather than installed; the environment, not the code |
| Locks | rebuilt with the commands of their headers; `requirements-runtime.lock` 8 to 13 pins (`cffi`, `cryptography`, `grpcio`, `protobuf`, `pycparser` added), `requirements.lock` 15 to 20, `requirements-build.lock` unchanged; the only other change is that `typing-extensions` lost its environment marker because `grpcio` needs it everywhere; the hash-checked install of `requirements.lock` into the new environment succeeded |
| Rust workspace | `cargo fmt --all -- --check` and `cargo clippy --workspace --all-targets --locked -- -D warnings` clean; `cargo test --locked --workspace` 1415 passed, 0 failed, 72 ignored (the third run; the two runs before it failed in `gatewayd`'s CLI tests and the doctests because another build that shared the build directory replaced the `gatewayd` binary during the run; the same targets passed on rerun) |
| `check` on the shipped example | `config ok`, exit status 0 |
| Dockerfile lint | not run: the local Docker has no `buildx`, so `docker build --check` and `--build-context` are unavailable |
| Workflow lint | `actionlint` 1.7.12 on `.github/workflows/controller.yml`: clean |
| Linux CI | not run when this note was written: record the `controller` and `image` jobs here once they have run |
| Image build and scan | not run locally; the `image` job builds it and Trivy scans it |
| Real Kubernetes API server | not run (K1d) |

## What the controller tests cover

| File | Tests | Covers |
|---|---|---|
| `test_settings.py`, `test_settings_sets.py` | 39, 38 | The `sets`, `defaults`, `distributor`, `ledger`, `secrets`, `validator` and `classes` keys: bounds, duplicates, the pod-watch list, the schema file against the parser |
| `test_ownership.py` | 38 | The set identity (a fixed vector), the class claim and takeover, node-to-set mapping, pod authorization by a live pod, overflow |
| `test_adapter.py` | 31 | Listener ids, required capabilities, problem codes, canonical bytes, the 4 MiB document cap; documents checked by the real `gatewayd check --context kubernetes` |
| `test_validate.py` | 34 | The check run: timeout, output cap, concurrency, a private temporary file, a minimal environment, every failure kind, slow `--version` answers counted, the self-check document |
| `test_tls_secrets.py` | 20 | Shape checks, size limits, the result of each read failure and its `secret_read` line, change notification, stable ids and versions |
| `test_ledger.py` | 42 | Write-ahead allocation by compare-and-swap, the Lease check before each write, the three recovery triggers, the epoch bound, fence, retention (a collect pass never writes back an entry that changed under it) and the entry limit |
| `test_distribution.py` | 41 | The host of the core over mTLS: authorization, Hello and ACK accounting, NACK handling, leadership loss and unhealthy source (`halt`), the control case showing the core alone would still send, refused streams counted by code, the first heartbeat right after Hello |
| `test_status.py` | 22 | Condition merging, 409 handling, the `Programmed` rule and its grace, the `status_written` line |
| `test_failure_modes.py` | 38 | The failure-mode table of the design that belongs to the controller |
| `test_service.py` | 19 | Controller, ledger, core and a node stream together; an unhealthy source closes streams at once; readiness reasons; two replicas and failover; the pinned list of API requests; a check that crashed heals with no new document (Gateway reverted or deleted, and on a standby); a new term checks again; a former leader drops `class_claimed`; the `gatewayd_version` label |
| `test_operator.py` | 4 | `fence` and `takeover` |
| `test_node_e2e.py` | 4 | A real node applies the snapshot and reports its source, a request to an empty table gives 404, the listener presents the Secret's certificate, a node expecting the control plane refuses the snapshot with `SOURCE_KIND_MISMATCH`, a node of no set is not served |
| `test_pins.py`, `test_core_missing.py` | 2, 2 | The controller and the core pin the same packages in both locks; a missing core is named with its install command |

The files of K1b (`test_watch.py`, `test_kube.py`, `test_leader.py`, `test_controller.py`, `test_main.py`, `test_health_metrics.py`, `test_logs.py`, `test_watch_queue.py`) make up the rest of the 509.

The Rust side adds tests for the compiler context, `gatewayd check --context`, the bootstrap `source`, the source check on the stream and on the cache, the
capability names and the status field (`crates/gateway-config/tests/kubernetes_context.rs`, `crates/gateway-runtime/tests/empty_table.rs`,
`apps/gatewayd/tests/{config_cli,managed_cli}.rs` and the unit tests of `gateway-distribution`).

## Tests that failed on a busy machine

On a machine with a load average of 11 to 15, several controller tests that wait on a fixed short time failed although the code was right. They were changed
to wait on the condition they assert instead (or to a timeout that is not itself under test); nothing they assert was weakened:

- `test_validate.py`: the tests that start a fake `gatewayd` and kill it on a timeout of 0.3 to 0.5 s needed the program to have started in that time. The ones that
  read a record the program writes now use a timeout of 4 s (10 s where the output cap ends the run first); a good run after a timeout uses 20 s; the bounds that say
  "not the 30 s the program sleeps" are wide.
- `test_controller.py` (`until`), `test_distribution.py` (the node's `read`, `snapshot`, `end`, `until_end` and `eventually`) and `test_service.py` (`until_ready`): the
  default waits of 5 to 6 s are 20 s. Tests that check that something does not arrive keep their short times.
- `test_watch.py`: a K1b test counted watch requests after waiting for "one watcher", which the dropped watcher satisfied until its handler ended; it now waits for a watcher
  other than the dropped one.

## Breaks to repeat

Replacing the clearing in `Distribution.halt` (the three assignments that drop what is queued for each stream) by `pass` makes
`test_halt_takes_back_what_is_queued_even_when_the_gate_opens_again_and_closes_the_streams` and
`test_halt_also_drops_a_waiting_snapshot_and_a_pending_retry` fail (2 failed, 2 passed in the four halt tests of `test_distribution.py`);
with the original code all four pass. The control test `test_the_core_does_not_write_an_offer_when_the_lease_is_lost_in_the_same_step_and_nobody_halts` is one of the two that pass either way: the core reads the gate itself, so the host's step matters for an offer that would be sent after the gate opens again, which the first test above covers.
This was run on 29 December 2026 against the code of this branch and undone.

## Not proved by this run

- Behaviour against a real API server: the fake server is our own double. K1d runs the same scenarios on `kind`.
- The Gateway API field facts the adapter relies on for the status of unsupported fields (items to check in section 24 of the K1 design): the CRD was not available offline.
- Linux behaviour of the image, the CI jobs and the Trivy scan; the Dockerfile and the workflow were not run (the YAML of the workflow was parsed).
- Performance: no load test and no benchmark was run, and none of the resource budgets of the design is measured here (K1d). The load figures above describe the machine during the runs; they are not a measurement.
