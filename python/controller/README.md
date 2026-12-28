# ZAAF Gracia Kubernetes controller

`gateway-controller` is the Kubernetes controller of ZAAF Gracia. This is slice **K1b**, the controller
skeleton: the parts every later slice stands on, with no reconcile logic yet.

What it does today:

- Watches `GatewayClass` (cluster scope) and `Gateway` (per watched namespace) with bounded informers:
  list with paging (each page is trimmed as it arrives, so a relist never holds the raw objects, and the
  informers of the process read their lists one at a time),
  watch with bookmarks, 410 handling with a rate-limited relist and an atomic store swap, backoff, a
  read deadline for silent watches, and a count of objects of other controllers that are never stored.
  The 500-Gateway cap is shared by all watched namespaces and divided fairly between them: every
  namespace is guaranteed an equal share before the others may borrow what it leaves unused. The
  informer for data-plane `Pod`s (metadata only, label-selected) is built and tested, but the process
  starts none until K1c gives it the data-plane namespaces.
- Keeps a keyed work queue: deduplication, one worker per key, rate-limited retry (1 s doubling to
  300 s), a hard cap, and a jittered resync.
- Elects a leader with a pre-created `Lease`: monotonic-clock takeover, release on shutdown, workers
  only on the leader.
- Treats the death of any internal task (an informer, the elector, a worker, the resync) as fatal: it
  releases the Lease and exits with status 1, and the kubelet restarts it.
- Serves `GET /health/live`, `GET /health/ready` (503 with reasons from a closed list) and
  `GET /metrics` on one address.

What it does not do yet (owner slice in brackets): translate a Gateway into a configuration, the ledger,
the class claim, node authorization and streams, status writes, TLS Secrets (K1c); manifests and the
`kind` suite (K1d); routes (K2).

## Install

Python 3.12 or newer. Every dependency is pinned with hashes: `requirements.lock` for development and
tests, `requirements-runtime.lock` (eight pins, seven of them installed on Linux) for the image, `requirements-build.lock` for the
wheel build.

```sh
cd python/controller
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
.venv/bin/python -m pytest -q
```

## Commands

```sh
gateway-controller check --config FILE   # validate the config file; no network
gateway-controller run   --config FILE   # run until SIGTERM or SIGINT
```

Exit codes: 0 ok, 1 an internal task died (the process was stopped in order and the Lease released), 2
invalid config or arguments, 3 the health address cannot be bound.

## Configuration

One JSON file, read once at startup. Unknown keys are rejected and every error names the key, never the
value. The contract is `contracts/config/controller-v1alpha1.schema.json`; a test keeps it equal to what
the parser accepts. An example is `examples/kubernetes/controller-config.json`.

| Key | Meaning |
|---|---|
| `cluster_id` | Required. Names the cluster inside set identities (K1c). `^[a-z0-9][a-z0-9-]{0,62}$`. |
| `namespace` | Required. The controller's own namespace: where the Lease lives. |
| `watch_namespaces` | Required. One Gateway informer per namespace, at most 100 and at most `limits.max_gateways`; there is no cluster-wide Gateway read. |
| `controller_name` | Default `gateway.example.org/controller`. Only classes naming it are ours. |
| `leader` | `lease_name` (default `zaaf-gracia-controller`), `lease_duration_seconds` 15, `renew_deadline_seconds` 10, `retry_period_seconds` 2. The config is refused unless `retry_period_seconds` x 1.2 < `renew_deadline_seconds` and `renew_deadline_seconds` + `retry_period_seconds` x 1.2 < `lease_duration_seconds`: a step can come 1.2 retry periods after the last, so this is what keeps leader work from outliving the Lease. |
| `health.address` | Default `127.0.0.1:8472`. Set `0.0.0.0:8472` in a pod. |
| `kube` | `api_server` (default from `KUBERNETES_SERVICE_HOST`; plain `http` only for loopback), `token_file`, `ca_file`. A named `https` `api_server` needs a readable `ca_file` of PEM certificates (the default is the pod's `ca.crt`), or `"ca_file": null` to use the system store; a file that holds no certificate is exit 2. The token is re-read every minute; the CA is read once at start, so a rotated cluster CA needs a restart of the pod. |
| `limits` | `max_gateways` 500 (shared by all watched namespaces), `max_classes` 100. |
| `queue` | `workers` 2, `resync_seconds` 600. |

## Health and metrics

Readiness describes the process, not leadership: a standby with synced informers is ready. The reasons
are `api_unreachable`, `crd_missing:<resource>`, `crd_version_unsupported`, `rbac_denied`,
`unauthorized`, `lease_missing`, `informer_overflow`, `informers_not_synced`, `internal_error`. A Gateway CRD that is not installed is a
reason, never "no Gateways". Metrics are Prometheus text, cluster-internal only; every label is a closed
set and the series count is capped at 1024.

After an API failure an informer is trusted again only when a list has replaced its store, or when an
event or a bookmark arrives on the resumed watch; a watch that is accepted and stays quiet does not
count. On a quiet cluster readiness can therefore take up to a minute to return after a short outage.

A routine relist (after a 410 Gone) does not take the process out of rotation: an informer that was synced
and is listing again stays ready for 15 s, as the design's source-health rule says of a quick relist. The
store is still not trusted during that time. A relist that takes longer, an informer that never synced,
and every API failure (`api_unreachable`, `rbac_denied`, ...) are reported at once.

## What it reads and writes

Reads: `gatewayclasses` (cluster), `gateways` in the watched namespaces (and `pods` in the namespaces K1c
will give it), API discovery for
`gateway.networking.k8s.io`, one Lease. Writes: that one Lease (`update`). It never creates or deletes
anything and never requests a Secret, an Event or a Namespace; a test pins this list.

## Tests

`pytest` runs with no cluster, no Docker and no network. `tests/fake_kube.py` is an in-process fake API
server for the verbs above; it is a test double for our own client, and its semantics are checked
against a real API server by the `kind` suite of K1d.

## Image

`deploy/Dockerfile.controller` is a two-stage build on the Ubuntu 24.04 base pinned by digest. The
final stage first upgrades the packages of the base from the Ubuntu security pocket (the digest pins the
base, and a pinned base ages, so the scan below would otherwise fail on fixes that are already published) and
holds the distro's `python3`, the packages of `requirements-runtime.lock`
(seven on Linux, hash-checked) and the controller; it has no `pip`, no `setuptools` and no test tools, and the CI job
checks that. The job also scans the built image with Trivy and fails on a high or critical finding that
has a fix. The process runs as uid 10001, works on a read-only root file system, turns core dumps off and
never writes the service account token to its output.
