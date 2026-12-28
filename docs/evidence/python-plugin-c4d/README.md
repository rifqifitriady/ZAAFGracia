# Python plugin server on a managed node (C4d): first Linux CI evidence

This folder records what has been run on Linux for C4d, what it shows, and what has not been run yet. It holds run ids and step names only; it does not copy logs.

## What was run

One commit, three groups of GitHub Actions workflows. Everything below ran on the pull request branch `feat/python-plugin-c4d` at commit `a1b38cc` (draft pull request 23, opened 2026-12-25 at 16:48 UTC). All runs started on 2026-12-25 between 16:48 and 16:49 UTC on GitHub-hosted Linux runners.

| Workflow | Run id | Architectures | Result |
| --- | --- | --- | --- |
| Package | 51817094193 | amd64 and arm64 (one job each) | Both jobs green |
| plugin-server | 51817094115 | amd64 only (one job, `Plugin server (Linux amd64)`) | Green |
| Rust | 51817094188 | amd64 and arm64 (one job each) | Both jobs green |
| control-plane | 51817094128 | amd64 | Green |
| managed-console | 51817094165 | amd64 | Green |
| local-console | 51817094104 | amd64 | Green |
| web-console | 51817094036 | amd64 | Green on the second attempt (see below) |

## Result per job and step

**Package, jobs `Package amd64` and `Package arm64`.** Every step passed on both architectures. The ones that matter for C4d:

- `Dry-run the installer for standalone and managed hosts` (`deploy/tests/install-managed-dryrun.sh`).
- `VM install test`.
- `Python plugin server host test` (`deploy/tests/plugin-smoke.sh`): the plugin server installed with `install.sh --with-python-plugins` on a host with real systemd.
- `Python plugin server on a managed node, host test` (`deploy/tests/plugin-managed-smoke.sh`): the same for a managed node (`install.sh --managed --with-python-plugins`), including that `/run/gateway-plugin` survives a stop of the plugin unit.

**plugin-server, job `Plugin server (Linux amd64)`.** All steps passed:

- `Tests`: 422 passed, 2 skipped.
- `Credential boundary (Linux, root)`: the step runs `python/plugin-server/tests/test_linux_boundary.py` as root with `ZAAF_REQUIRE_LINUX_BOUNDARY=1`, which makes a skipped test a failure. Result: 2 passed.

**Rust, jobs `Linux amd64` and `Linux arm64`.** All steps passed on both, including `Test`, `End-to-end proxy tests` and `Real plugin server, Linux root scenarios` (the end-to-end scenarios against a real plugin server that need Linux and root).

**control-plane, managed-console, local-console, web-console.** All green on amd64. The first attempt of the web-console run failed on one unhandled-error flake in a test that has nothing to do with plugins; the second attempt of the same run passed with no change to the code.

## What this shows

- The installer, the unit files and the drop-ins for the plugin server work on real systemd, standalone and managed, on both amd64 and arm64. This includes the behaviour that earlier existed only as a claim: `RuntimeDirectoryPreserve=yes` keeping `/run/gateway-plugin` for a managed node.
- The credential boundary test passes on Linux as root on amd64: a plugin process started as a separate user cannot read the gateway's canary file or reach its admin socket, and the plugin server's environment holds no gateway variable.
- The plugin server's unit tests and the end-to-end scenarios against a real plugin server pass on Linux.

## What this does not show

- The credential boundary test (`test_linux_boundary.py`) ran on amd64 only, because the plugin-server workflow has a single amd64 job. It has not run on arm64 in CI.
- The latency profile (`tests/performance/plugin_profile.py`) has not been run on a lab VM, on either architecture. There are no p95 or p99 figures for the plugin stage, and the 1.5 ms target is still a proposal.
- The longer profile scenarios (C: a plugin that waits 5 ms, D: offered load at twice the server's capacity, E: the plugin server killed and restarted under load) have not been run.
- The 24-hour soak has not been run.
- CI runners are shared virtual machines. Their timing says nothing about performance and their result is not a substitute for the lab runs above.

## What remains

1. Run `tests/performance/plugin_profile.py` on a lab VM for amd64 and for arm64, scenarios A to E, and record the raw result and the hardware and versions here, pass or fail.
2. Run the 24-hour soak.
3. Optionally, run the boundary test on arm64.

Until items 1 and 2 are recorded here, requirement FR-19 (see `docs/ACCEPTANCE_MATRIX.md`) and the last C4 checkbox in `docs/IMPLEMENTATION_PLAN.md` (the end-to-end run with the p95/p99 profile) stay incomplete. The credential-boundary checkbox of C4 is ticked on the strength of this record.
