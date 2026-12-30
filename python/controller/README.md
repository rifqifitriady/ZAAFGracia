# ZAAF Gracia Kubernetes controller

`gateway-controller` is the Kubernetes controller of ZAAF Gracia. This is slice **K1c**: on top of the K1b
skeleton it owns a GatewayClass, turns each configured Gateway into a native document, keeps the revision
ledger, serves the node streams through the distributor core and writes the status. Routes (`HTTPRoute`)
come in K2; a Gateway has no routes yet, so a node answers 404 on its listeners.

What it does:

- Watches `GatewayClass` (cluster scope) and `Gateway` (per watched namespace) with bounded informers:
  list with paging (each page is trimmed as it arrives, so a relist never holds the raw objects, and the
  informers of the process read their lists one at a time),
  watch with bookmarks, 410 handling with a rate-limited relist and an atomic store swap, backoff, a
  read deadline for silent watches, and a count of objects of other controllers that are never stored.
  The 500-Gateway cap is shared by all watched namespaces and divided fairly between them: every
  namespace is guaranteed an equal share before the others may borrow what it leaves unused. The
  informer for data-plane `Pod`s (metadata only, label-selected) runs once a set names a data plane.
- Keeps a keyed work queue: deduplication, one worker per key, rate-limited retry (1 s doubling to
  300 s), a hard cap, and a jittered resync.
- Elects a leader with a pre-created `Lease`: monotonic-clock takeover, release on shutdown, workers
  only on the leader.
- Treats the death of any internal task (an informer, the elector, a worker, the resync) as fatal: it
  releases the Lease and exits with status 1, and the kubelet restarts it.
- Serves `GET /health/live`, `GET /health/ready` (503 with reasons from a closed list) and
  `GET /metrics` on one address.
- Claims the GatewayClass with an annotation (`gateway.example.org/installation: <namespace>/<lease name>`)
  and serves nothing of a class another installation holds.
- Builds one native `GatewayConfig` per configured Gateway (listeners only), checks it with the real
  `gatewayd check --context kubernetes`, allocates its `(epoch, generation)` in a ConfigMap ledger before
  anything is sent, and hands it to the distributor core, which streams it to the pods of the set's
  StatefulSet over mutual TLS.
- Reads the named TLS Secrets of a set (shape check only) and sends them as a secret bundle.
- Writes `Accepted` and `Programmed` on the Gateway and `Accepted` on the class. `Programmed` becomes
  `True` only after a node of the set acknowledged the current revision.
- Stops sending and closes the streams at once when it loses the Lease or its source turns unhealthy.

What it does not do yet (owner slice in brackets): manifests, the node-pool side and the `kind` suite
(K1d); routes (K2; until then a request to a listener answers 404). A Gateway that uses `spec.addresses`,
a listener protocol other than `HTTP` and `HTTPS`, `tls.mode: Passthrough`, `tls.options`, more than one
certificate reference or a reference into another namespace is not accepted.

## Install

Python 3.12 or newer. Every dependency is pinned with hashes: `requirements.lock` for development and
tests, `requirements-runtime.lock` (thirteen pins, twelve of them installed on Linux) for the image, `requirements-build.lock` for the
wheel build. The distributor core (`python/distributor-core`) is a separate package that the controller
imports; install it first, without dependencies (its packages are in the controller's lock). Without it
the controller stops at import and prints this command. The tests need a `gatewayd` binary
(`ZAAF_GATEWAYD`, default `target/release/gatewayd`; build it with `cargo build --release --locked -p gatewayd`).

```sh
cd python/controller
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e ../distributor-core
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
ZAAF_GATEWAYD=../../target/release/gatewayd .venv/bin/python -m pytest -q
```

## Commands

```sh
gateway-controller check --config FILE   # validate the config file; no network
gateway-controller run   --config FILE   # run until SIGTERM or SIGINT
gateway-controller fence --config FILE --set [NAMESPACE/]NAME --epoch N   # raise a set's epoch in the ledger
gateway-controller takeover --config FILE --class NAME                    # claim a GatewayClass held by another installation
```

`fence` and `takeover` are the two operator actions. They reach the API server through the `kube` section of
the config file and need `update` on the ledger ConfigMap and `patch` on the GatewayClass; the API server's
audit log is the record of who ran them. A running leader meets a fence at its next ledger write or, for a set
the one-day bound refused, at the next retry of that set (at most 5 minutes later); restart the leader to apply
it at once. Choose an `--epoch` above the ledger's current value and above the epoch every node of the set runs
(`gatewayd_managed_epoch`), or the nodes refuse the next revision with `EPOCH_STALE`.

Exit codes: 0 ok, 1 an internal task died (the process was stopped in order and the Lease released) or an
operator action failed, 2 invalid config or arguments, 3 the health or distributor address cannot be bound.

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
| `limits` | `max_gateways` 500 (shared by all watched namespaces), `max_classes` 100, `max_sets` 200, `max_pods` 2000 (per data-plane namespace). |
| `queue` | `workers` 2, `resync_seconds` 600. |
| `classes` | Optional allow-list of class names; empty means every class that names `controller_name`. |
| `sets[]` | One entry per Gateway served: `gateway{namespace,name}`, `data_plane{namespace,statefulset,pod_labels}`, `listeners[]{gateway_listener,address,http2}` and `tls_secrets[]`. A Gateway not listed here is never sent to a node. |
| `defaults` | The node's limits and timeouts and the two bootstrap-owned values of the document (`admin_socket_path`, `metrics_address`). |
| `distributor` | Needed once `sets` is not empty: `listen{address}`, `certificate_file`, `private_key_file`, `client_ca_file`. Without it the process only observes, as K1b did. |
| `source_lease_seconds` | Default 60, from 30 to 3600: how long a node keeps serving without contact; after that it answers 503 `config_stale` (see below). |
| `ledger` | `config_map` (default `zaaf-gracia-ledger`, pre-created by the operator) and `retention_seconds` (default 86400). |
| `secrets` | `poll_seconds` (default 30, from 5 to 3600) of the named-Secret reads. |
| `validator` | `binary` (default `gatewayd`, looked up on PATH) and `timeout_seconds` (default 5). |

## Health and metrics

Readiness describes the process, not leadership: a standby with synced informers is ready. The reasons
are `api_unreachable`, `crd_missing:<resource>`, `crd_version_unsupported`, `rbac_denied`,
`unauthorized`, `lease_missing`, `informer_overflow`, `informers_not_synced`, `class_claimed` (another installation holds a class we would serve),
`ledger_unavailable`, `validator_unavailable`, `config_invalid`, `internal_error`. A Gateway CRD that is not installed is a
reason, never "no Gateways". Metrics are Prometheus text, cluster-internal only; every label is a closed
set, a configured set's Gateway name (at most 200) or the version the check program reports
(`gateway_controller_info{version,gatewayd_version}`), and the series count is capped at 1024.

After an API failure an informer is trusted again only when a list has replaced its store, or when an
event or a bookmark arrives on the resumed watch; a watch that is accepted and stays quiet does not
count. On a quiet cluster readiness can therefore take up to a minute to return after a short outage.

A routine relist (after a 410 Gone) does not take the process out of rotation: an informer that was synced
and is listing again stays ready for 15 s, as the design's source-health rule says of a quick relist. The
store is still not trusted during that time. A relist that takes longer, an informer that never synced,
and every API failure (`api_unreachable`, `rbac_denied`, ...) are reported at once.

## What it reads and writes

Reads: `gatewayclasses` (cluster), `gateways` in the watched namespaces, `pods` (metadata only, label-selected)
in the data-plane namespaces, API discovery for `gateway.networking.k8s.io`, the Lease, the ledger ConfigMap
and the named TLS Secrets (one `get` each; never a list or a watch of Secrets). Writes: the Lease, the ledger
ConfigMap, the class claim annotation and the `status` subresource of Gateways and GatewayClasses. It never
creates or deletes anything and never reads an Event or a Namespace; a test pins this list.

The RBAC of the controller's service account (design section 14): `get`, `list`, `watch` on `gatewayclasses`,
and `patch` on each served class and on its `status`; `get`, `list`, `watch` on `gateways` and `patch` on
`gateways/status` in each watched namespace; `list` and `watch` on `pods` in each data-plane namespace; `get`
and `update` on the Lease and on the ledger ConfigMap; `get` on each Secret a set lists in `tls_secrets`, by
name. A name added to `tls_secrets` needs the same name in the Role; until then the listener reports
`secret_forbidden`.

## Failure behaviour and upgrades

- The source lease fails closed. Every snapshot carries `source_lease_seconds` (60 s by default) as the
  node's staleness limit. While the controller sends nothing (no replica leads, the Lease was not renewed for
  15 s, an informer has been unsynced for more than 15 s, the ledger cannot be read, or the check program is
  broken), a node keeps serving that long after the last message and then answers 503 `config_stale` until a
  leader serves it again. Stopping every replica for longer than the lease takes the data plane out of
  service; raise `source_lease_seconds` (up to 3600) before planned maintenance.
- A node saves its last contact at most every 60 s, so after a crash restart (not a clean one) with a lease
  of 60 s it usually judges its disk cache stale and waits for a leader instead of starting from the cache.
- Upgrade order: a `gatewayd` older than this release rejects a bootstrap that has `source`
  (`BOOTSTRAP_INVALID`), so upgrade the data-plane image before the first node starts with
  `"source": "kubernetes"`, and build the controller image with the `gatewayd` of the same release.

The [Kubernetes runbook](../../docs/runbooks/kubernetes.md) has the full install and recovery steps.

## Tests

`pytest` runs with no cluster, no Docker and no network, against a real `gatewayd` binary where a node test asks for one. `tests/fake_kube.py` is an in-process fake API
server for the verbs above; it is a test double for our own client, and its semantics are checked
against a real API server by the `kind` suite of K1d.

## Image

`deploy/Dockerfile.controller` is a two-stage build on the Ubuntu 24.04 base pinned by digest. The
final stage first upgrades the packages of the base from the Ubuntu security pocket (the digest pins the
base, and a pinned base ages, so the scan below would otherwise fail on fixes that are already published) and
holds the distro's `python3`, `libssl3t64`, the packages of `requirements-runtime.lock`
(twelve on Linux, hash-checked), the controller, the distributor core and the `gatewayd` binary
(a named build context, `--build-context gatewayd=DIR`; nothing is compiled in the image); it has no `pip`, no `setuptools` and no test tools, and the CI job
checks that. The job also scans the built image with Trivy and fails on a high or critical finding that
has a fix, and runs the controller's own check runner inside the image as uid 10001 with a read-only root
file system and a writable `/tmp`. The process runs as uid 10001, works on a read-only root file system as
long as `/tmp` is writable (an `emptyDir`: the node check writes each document there), turns core dumps off
and never writes the service account token to its output.
