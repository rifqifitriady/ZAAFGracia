# ZAAF Gracia — K1: Kubernetes controller foundation and source ownership

Date: 2026-12-24. Status: design written without an interactive owner. Every open question has a recommended decision; the ones that are genuine owner choices (scope, security posture, a change to a shipped contract) are collected in §23 and marked **OWNER DECISION** where they first appear. Facts that could be checked from the repository are marked as verified in §24; facts about Gateway API v1.7.0 and Kubernetes itself could not be checked offline and are listed there as needing network verification before the plan is written. No code was written.
Builds on: C2 (`2026-12-14-distribution-c2-design.md`, merged: mTLS stream, node enrollment, fencing), C3 (`2026-12-15-managed-rollout-c3-design.md`, merged: staleness limit, disk cache, rollout), V1 (`crates/gateway-config`) and the console specs only where §7 says what a console shows. Sources: `docs/IMPLEMENTATION_PLAN.md` §1 and §5 (K1–K4), §11; `docs/PRD.md` FR-20 to FR-25, FR-47, NFR-09, NFR-13; `docs/TECHNICAL_DESIGN.md` §4, §11 and §13; `docs/ACCEPTANCE_MATRIX.md`; `docs/adr/DECISIONS.md` ADR-001, ADR-004, ADR-005, ADR-007; `docs/REVERSE_PROXY_INGRESS.md` §3 and §4; `docs/OPERATIONS.md`; `docs/runbooks/managed.md`; `contracts/proto/gateway/control/v1/control.proto`; `contracts/config/{native-v1alpha1,managed-bootstrap-v1alpha1}.schema.json`; the code on `main` at d0163b6 (`crates/gateway-config`, `crates/gateway-distribution`, `apps/gatewayd/src/{managed,serve}.rs`, `python/control-plane/src/gateway_control/{distributor,validate,plan,store}`).
Scope: K1 puts a controller in a cluster that watches `GatewayClass` and `Gateway`, owns exactly one deployment set per Gateway, publishes that set's configuration to pre-provisioned data-plane pods through the C2 distribution protocol, and proves, with tests, that it does so with bounded memory, a single writer, truthful status and a source that cannot be written from two places. It translates no routes (K2), enforces no cross-namespace permissions (K3) and claims no conformance (K4).

## 1. Purpose and scope

**Goals.**
1. A controller process that reconciles `GatewayClass` and `Gateway` for its `controllerName` and for nothing else, and never touches an object of another controller.
2. **Source ownership** as a first-class, enforced rule: a deployment set has exactly one owner (file, managed control plane, Kubernetes-native), the owner is recorded where it is enforced, a second claimant is refused with a visible reason, and no code path lets two owners publish to the same set (ADR-004, FR-23).
3. Snapshot distribution to data-plane pods with the **same protocol, fencing and node code** as managed mode, reusing the C2 distributor logic and the V1 compiler, with no PostgreSQL (FR-23, plan §1).
4. Lease-based leader election, bounded informers, a keyed rate-limited queue, an idempotent reconcile loop, list/watch recovery (410), and a failure behavior that is fail-closed and written down (FR-47, NFR-13).
5. Least-privilege RBAC, no Secret access in K1, namespace scoping by configuration.
6. Pre-provisioned data-plane Deployment and Service manifests and the controller manifests, as plain Kubernetes YAML (ADR-007).
7. A test pyramid that runs without a cloud: unit tests, a fake API server, and a `kind` cluster on Linux.

**Not in K1 (the table says where it goes).**

| Item | Where |
|---|---|
| `HTTPRoute`/`GRPCRoute` translation, attachment, route precedence, `ReferenceGrant`, route and listener status (`attachedRoutes`, `ResolvedRefs`), runtime IR `gateway.runtime/v1alpha1+json`, error and redirect actions | K2 |
| `ReferenceGrant`, `allowedRoutes` namespace selectors, namespace watch, TLS `Secret` watch and rotation, deletion semantics, revocation timing (NFR-09 measurement) | K3 |
| Conformance profile, Helm chart, address provisioning (`LoadBalancer`), `Service`/EndpointSlice discovery | K4 |
| `Ingress`/`IngressClass` | R3 |
| HPA, PodDisruptionBudget tuning, topology spread, autoscaling (FR-48) | E9 |
| Secret distribution to data-plane pods (`Snapshot.secrets` stays empty), so HTTPS listeners | E2, see §10.2 and R5 |
| A certificate authority in the controller, bootstrap tokens, automatic node enrollment | not scheduled (§11.2) |
| Any change to what the managed control plane does | none (§7.5) |
| Console screens | U4 (K1 only defines the data it will read, §7.6) |
| Policy CRDs and `ExtensionRef` (FR-85) | K2/K3 |

## 2. What exists today (checked against `main`)

| Fact | Where | Consequence for K1 |
|---|---|---|
| There is no `python/controller`, no `deploy/kubernetes`, no `tests/kubernetes` and no controller workflow. `PROJECT_STRUCTURE.md` lists `python/controller/README.md` only. | `ls python deploy tests .github/workflows` | K1 creates all of them. |
| The C2 distributor is part of the control-plane package: `gateway_control.distributor.{server,sessions,plan_cache,outbox_consumer,identity,status,capabilities,health,rollout_monitor}`. `Distributor.__init__` takes `Settings` and opens a PostgreSQL pool; the sessions code imports `SetPlan`/`SetSnapshot` from `plan_cache`, which reads `revisions`, `set_epochs` and `rollouts`. It is not a library today. | `distributor/server.py`, `plan_cache.py` | "Reuse the C2 distributor library" needs an extraction first (§4.3). |
| The node accepts only `payload_format == "gateway.example.org/v1alpha1+json"` and only `source_id == "control-plane:<deployment_set_id>"`. | `crates/gateway-distribution/src/envelope.rs` `verify` | A Kubernetes source needs a node change or must pretend to be the control plane (§11.4, O3). |
| `control.proto` reserves `gateway.runtime/v1alpha1+json` "for the runtime IR (K1)". No `runtime_ir.rs` exists in `gateway-config`; the plan puts it in K2. | `control.proto`, `crates/gateway-config/src` | K1 sends native JSON. The comment is wrong about K1 and is corrected in a comment-only change (§11.4). |
| Any message on an answered stream, a heartbeat included, resets the staleness clock. | `crates/gateway-distribution/src/client.rs` ("any message on an answered stream is contact"); `docs/runbooks/managed.md` section on the staleness limit | TD §13 says a data-plane heartbeat must not extend the source lease; the node does not behave that way (§11.3, C3 row). |
| `max_stale_seconds` has a floor of 1800 in the control plane's schema and docs; the node does not enforce a floor (`envelope.rs` copies the value; `staleness.rs` uses any non-zero limit). | `set_policy.py`, C3 spec §8, `staleness.rs` | A 60 s source lease works on the node without a node change (O6). |
| Native schema requires at least one `backends` and one `routes` entry (`minItems: 1`); `CompileContext` is an empty struct whose comment says "managed and Kubernetes contexts come later". | `contracts/config/native-v1alpha1.schema.json`, `crates/gateway-config/src/compile.rs` | A Gateway with no routes cannot be expressed today (§10.3, O4). |
| Listener `address`, `admin.socket_path` and `telemetry.metrics_address` are restart-required; a managed node NACKs `RESTART_REQUIRED` for a listener change and binds listeners from the newest snapshot only at process start. | C2 spec §3.5, `restart.rs` | Gateway listener edits do not reach a running pod (§10.2). |
| A node holds one stream per node id; a newer accepted stream for the same id closes the older with `ABORTED superseded`. Registration is per node id in `node_identities`. | C2 spec §5.2, `store/node_identities.py` | Pods of one Deployment need distinct identities (§11.2, O5). |
| The node id regex is `^[a-z0-9][a-z0-9-]{0,62}$`; a certificate carries exactly one `zaaf://node/<id>` URI SAN. | C2 spec §3.2, `identity.py` | A pod name can be a node id. |
| Source ownership is nowhere stored in the control plane: no `source_owner` column, no `source_id` in the schema. The only owner marks are the node's start mode (`--config` xor `--managed`) and `Revision.source_id` fencing (`SOURCE_CHANGED`). | `migrations/0001..0003`, `fence.rs`, `cli.rs` | §7 makes ownership explicit and enforceable without touching the database. |
| Validation of a document is the real `gatewayd check`, run as a bounded subprocess by `GatewaydRunner` (a copy per service by project convention). | `python/control-plane/src/gateway_control/validate.py` | The controller validates the same way (§4.4). |
| `gatewayd serve --managed` readiness: `GET /health/ready` is 503 `no_snapshot` until the first snapshot serves; no listener is bound before that; the bootstrap has optional `health.address`, `cache.directory` and `files`. | `docs/OPERATIONS.md`, `managed-bootstrap-v1alpha1.schema.json` | Data-plane pods get a readiness probe on `health.address`; cache directory is an `emptyDir`. |
| SIGTERM drain is 55 s plus up to 5 s; a Kubernetes default `terminationGracePeriodSeconds` of 30 s would send SIGKILL first. | `README.md`, `deploy/Dockerfile.gatewayd` | Data-plane pods set `terminationGracePeriodSeconds: 75`. |
| The example manifest uses `gateway.networking.k8s.io/v1`, `controllerName: gateway.example.org/controller`, class `rust-gateway`, namespace `gateway-system`. | `examples/kubernetes/gateway-api-demo.json` | K1 keeps these names as defaults. |
| GitHub Actions is blocked by billing at the time of writing; recorded evidence in earlier specs is local runs. | C3 spec, C4 spec §15 | K1 defines CI files but its evidence is local `kind` runs (§18.5, O10). |

## 3. Decisions taken in this spec

| # | Decision | Section |
|---|---|---|
| D1 | The controller is a Python process (`python/controller`, package `gateway_controller`), Python 3.12 or newer like the control plane. | §4 |
| D2 | The C2 session and protocol logic moves into a shared, database-free package `python/distributor-core` (`gateway_distributor`). The control plane depends on it with unchanged behavior; the controller depends on it too. | §4.3 |
| D3 | The Kubernetes API client is a small in-house asynchronous REST client over the HTTP library the control plane already pins. No generated client, no new dependency tree. | §4.5 |
| D4 | One Gateway is one deployment set. The set id is a UUID derived from `(cluster_id, namespace, name)`, not the Gateway UID; the UID is recorded and a changed UID bumps the epoch. | §7.2 |
| D5 | K1 publishes native JSON (`gateway.example.org/v1alpha1+json`) built from Gateway listeners only; routes are K2. | §10 |
| D6 | Ownership is enforced in four places: the node bootstrap, the node envelope check, the distributor registry, and a class-level claim in the cluster. The control-plane database is not involved. | §7 |
| D7 | Generations are allocated by compare-and-swap in a pre-created ConfigMap (the ledger), by the leader only. Epoch starts from wall-clock seconds. | §8.3 |
| D8 | Every controller replica serves streams; only the leader allocates generations and writes status. A replica sends a snapshot only when the bytes it built hash to the ledger's value. | §8.2, §11.1 |
| D9 | The source lease is `max_stale_seconds = 60`, kept alive by the controller sending messages only while its source is healthy. No node change for the lease. | §11.3 |
| D10 | K1 writes `GatewayClass` `Accepted` and `Gateway` `Accepted`/`Programmed` at set level; listener and route status are K2. | §12 |
| D11 | K1 reads no `Secret`. TLS and CA material reach the controller as mounted files. | §14 |
| D12 | K1 ships plain manifests under `deploy/kubernetes/base`; Helm is K4. | §16 |

## 4. Language and runtime of the controller

### 4.1 What the controller must reuse

Two things are fixed by the plan and TD §13: the **distributor** (stream, fencing inputs, retry rules, write deadlines, status) and the **compiler/validator** (V1, Rust, the authority for what a node accepts). Today the first is Python (`gateway_control.distributor`, grpc.aio) and the second is Rust, reachable from Python only through the `gatewayd` binary (`gatewayd check`) or from Rust directly as the `gateway-config` crate.

### 4.2 Python or Rust

| Criterion | Python (recommended) | Rust with kube-rs |
|---|---|---|
| Reuse of the C2 distributor | Direct, after the extraction of §4.3. The session logic (`sessions.py`, the `_connect`/`_run` loop of `server.py`) is about 800 lines with the timeouts, supersede, temporary-NACK retry and write-deadline rules already tested against a real node. | None: nothing in Rust serves the `Connect` stream. The server side would be written a second time in tonic, with the retry, supersede, heartbeat and registry-recheck rules reimplemented and kept equal to the Python one the control plane keeps running. Two distributors diverge. |
| Reuse of the V1 compiler | Through `gatewayd check`, exactly as the control plane does (bounded subprocess, JSON result). | Direct crate call (`parse_config`, `compile_config`), no process. |
| Plan and docs | PRD matrix row "Gateway API controller Python", TD §13 "Controller Python", ADR-001 "controller and Python plugin are separate processes", plan K1 files are `python/controller/...`. | Contradicts all four; needs an ADR. |
| Kubernetes client maturity | We write the few verbs we need (§4.5); kube-rs is mature, with informers, `Controller` runtime, leader election crates. | Better: reflectors, finalizers and reconcilers come from the library. |
| Memory and latency | Adequate for the preview scale (tens of Gateways, up to 2000 pods in view); bounded by the caps of §9.3. A Python process idles at tens of MiB. | Smaller and faster; not needed at this scale. |
| Release surface | One more Python service with a pinned lockfile, like three that exist (control plane, plugin server, consoles). | A second Rust binary and a tonic server in the workspace. |
| Tests | pytest with a fake API server and a real `gatewayd` node, the style of `python/control-plane/tests`. | Rust integration tests; fake API server in Rust. |

**Recommendation: Python.** The decisive point is not language preference; it is that the only distributor that exists is Python and its behavior is the contract the Rust node was built and tested against. The cost of choosing Python is calling `gatewayd check` as a process and writing a small Kubernetes client; both are small and have precedent in the repository. If the owner prefers Rust, the cost is a second distributor server and an ADR (O1).

### 4.3 Extracting the distributor core (prerequisite, K1a)

The controller must not import the control-plane package: it drags `psycopg`, `fastapi`, `PyJWT` and the migration runner into a pod that has no database, and ties the controller release to the control plane's. The reusable parts are separated from the database parts as follows (names are proposals; the plan fixes them):

| New package `gateway_distributor` (`python/distributor-core`) | Stays in `gateway_control` |
|---|---|
| `identity` (`PeerIdentity`, `peer_identity`, `node_id_of`), generated `control_pb2*`, `sessions` (`Session`, `SessionRegistry`, constants), the stream loop of `server.py` (`_connect`, `_run`, `_offer`, `_result`, write deadline, supersede, server options), `health` | `outbox_consumer`, `plan_cache` loaders, `rollout_monitor`, `status` (database writes), `store/*`, Admin API, migrations |

The core talks to its host through four small interfaces, each with a trivial in-memory test double:
- `SnapshotSource`: the snapshot a given node should run now, and a change notification per set (replaces `SetPlan.desired` plus the outbox wake-up);
- `NodeRegistry`: `set_of(node_id)` and a registry-change notification (replaces `registered_set`/`node_identities`);
- `StatusSink`: stream opened, snapshot sent, apply result, stream closed (replaces `StatusWriter`);
- `SourceGate`: `healthy()`, consulted before a Hello is accepted and on every heartbeat tick (new; always true in the control plane).

Rules for the extraction: the control-plane test suite (`python/control-plane/tests`) passes unchanged except imports; `SetSnapshot.message()` takes the `source_id` prefix as a parameter (`control-plane` for the control plane, `kubernetes` for the controller); `PAYLOAD_FORMAT` stays one constant; `control.proto` generated code has one copy in `gateway_distributor`, regenerated by one script, with the drift check CI already runs. If the extraction turns out larger than a refactor (the C3 rollout code is interleaved with the stream loop), the fallback is copying `sessions`/`server` into the controller package and extracting later; that fallback is worse and is recorded as a risk (R1).

### 4.4 Validation through the V1 compiler

The controller builds a native document (§10), serialises it with the C1 canonical rule (sorted keys, compact separators, `ensure_ascii=False`, no NaN: `store/drafts.py` `canonical_bytes`), and runs `gatewayd check --config FILE --output json` on it before it allocates a generation. A document that fails `check` is never published: the previous generation stays and the Gateway status says why (§12). The runner is a bounded subprocess like `GatewaydRunner` (private 0700 temp dir, argv list, no shell, closed stdin, environment `PATH` and `LC_ALL=C`, 5 s timeout, 1 MiB output cap, at most 4 concurrent checks). The controller image therefore contains the `gatewayd` binary (the same file the data-plane image contains), so the validator and the nodes are the same build; the version is logged and reported in `gateway_controller_info`.

### 4.5 Kubernetes client

**Recommendation: write a thin client** (`kube.py`, about 400 lines) on `httpx2`, which `python/control-plane` and `python/managed-console` already pin and review. It does in-cluster configuration (service account token file re-read on every request or at least every 60 s because bound tokens rotate; CA from `ca.crt`; API host from `KUBERNETES_SERVICE_HOST`/`PORT`), list with `limit` and `continue`, watch as a chunked JSON-lines stream with `allowWatchBookmarks`, `resourceVersion` and `timeoutSeconds`, get, create, JSON merge patch, update with `resourceVersion` precondition, and status subresource patch. Gateway API objects are untyped dictionaries in any Python client, so a generated client buys nothing for them. The official `kubernetes` package and the community asyncio port are the alternatives: they add a large generated tree to the lockfile, hold full typed objects (worse for the memory bound of §9.3) and, for the synchronous one, need threads inside an asyncio server. If the owner prefers a maintained library, `kubernetes_asyncio` is the candidate to evaluate (pre-coding item V9); the rest of this spec does not depend on the choice because the client is behind the interface `KubeApi` used by `watch.py`, `leader.py`, `ledger.py` and `status.py`.

### 4.6 Process and container

One asyncio process, `gateway-controller run --config FILE`; subcommands `check` (validate config and files, no network), `fence --set NAME` and `takeover --class NAME` (operator actions, §7.4; they need a kubeconfig or run in a pod with the controller's service account). Image `deploy/Dockerfile.controller` (named in `PROJECT_STRUCTURE.md`): non-root uid, read-only root filesystem, `gatewayd` binary copied in like `deploy/Dockerfile.gatewayd`, base image pinned by digest, `requirements.lock` installed with `--require-hashes`. Python `>=3.12` in `pyproject.toml`, as the control plane (TD §2 says the baseline is 3.13; the repository's own services use `>=3.12`, see §20 row C-9).

## 5. Architecture and layout

```text
                 Kubernetes API server
                 |  list/watch GatewayClass, Gateway (+ Pods of the data plane)
                 |  patch status; CAS on ledger ConfigMap; Lease
        +--------v---------+                       +----------------------------+
        |  controller pod  | (2 replicas)          |  data-plane pod (Deployment) |
        |  informers       |                       |  gatewayd serve --managed     |
        |  queue/reconcile |  mTLS gRPC Connect    |  bootstrap.json (source:      |
        |  adapter + check |<----------------------|   "kubernetes")               |
        |  ledger          |  Snapshot / ApplyResult  per-pod identity cert        |
        |  distributor core|---------------------->|  /health/ready for kubelet    |
        +------------------+                       +----------------------------+
```

**Python** (`python/controller`): `src/gateway_controller/{main,settings,kube,watch,queue,leader,ledger,ownership,reconcile,adapter,validate,distribution,status,health,metrics,logs}.py`. `main` wires everything; `settings` reads the config file; `kube` is §4.5; `watch` holds informers (§9); `queue` is the keyed queue; `leader` the Lease; `ledger` the ConfigMap CAS (§8.3); `ownership` the class claim and set registry (§7); `reconcile` the loop (§9.5); `adapter` Gateway to native document (§10); `validate` the `gatewayd check` runner; `distribution` the controller's implementations of the four interfaces of §4.3; `status` condition writing (§12); `health`/`metrics`/`logs` as in C2. The plan's file list (`main, watch, queue, leader, distribution`) is a subset; `translate`, `permissions` and part of `status` arrive in K2/K3. Tests: `python/controller/tests/{test_watch_queue,test_leader,test_ledger,test_ownership,test_adapter,test_distribution,test_status,test_failure_modes}.py` and `fake_kube.py`.

**Shared**: `python/distributor-core` (§4.3). **Rust**: small changes in `crates/gateway-distribution` and `apps/gatewayd` (§11.4). **Contracts**: `contracts/config/managed-bootstrap-v1alpha1.schema.json` (optional `source`), `native-v1alpha1.schema.json` (O4), `control.proto` (comments), `contracts/config/controller-v1alpha1.schema.json` (new, the controller's config). **Deploy**: `deploy/Dockerfile.controller`, `deploy/kubernetes/base/{kustomization,namespace,controller,rbac,deployment,service,networkpolicy}.yaml`. **Tests**: `tests/kubernetes/{test_k1_lifecycle,test_k1_failover,test_k1_partition,test_k1_ownership,test_k1_rbac}.py`. **CI**: `.github/workflows/controller.yml` (unit and fake API server) and `.github/workflows/kubernetes.yml` (`kind` jobs; the file name K4 lists).

## 6. Kubernetes API surface in K1

Gateway API **v1.7.0, standard channel** is the baseline (TD §2, `REFERENCES.md`); group `gateway.networking.k8s.io`, version `v1`. K1 touches only the resources below. Anything else is K2/K3 and is not watched, so K1 neither reacts to nor reports on it.

| Resource | Verbs | Why | Watched |
|---|---|---|---|
| `gatewayclasses` (cluster) | get, list, watch | Find classes whose `spec.controllerName` equals ours | yes, all classes, filtered client-side |
| `gatewayclasses` named in config | patch (metadata annotation) | Class-level ownership claim (§7.3) | no |
| `gatewayclasses/status` named in config | patch | `Accepted` condition | no |
| `gateways` in `watch_namespaces` | get, list, watch | The unit of ownership | yes |
| `gateways/status` named in config | patch | `Accepted`, `Programmed` at set level | no |
| `pods` in each data-plane namespace | get, list, watch | Authorize a node id as a live data-plane pod (§11.2) | yes, label-selected |
| `leases` (`coordination.k8s.io/v1`), one name, controller namespace | get, update, patch | Leader election | read by every replica |
| `configmaps`, one name, controller namespace | get, update, patch | Ledger (§8.3) | read on start and on CAS conflict |

Not requested in K1: `secrets`, `events`, `namespaces`, `nodes`, `services`, `endpointslices`, `httproutes`, `grpcroutes`, `referencegrants`, CRDs of our own. `GatewayClass.spec.parametersRef` is not used: configuration is the controller's file (TD §13: the Gateway to set mapping is operator-owned and a route developer cannot change it). A Gateway of our class that no `sets[]` entry maps gets `Accepted=False` and no data plane (§12). `Gateway.spec.addresses` is rejected as unsupported (`Accepted=False`, reason from the pinned release; the service address is the operator's, ADR-007). Listener protocols other than `HTTP` are rejected in K1 (§10.2).

## 7. Source ownership

### 7.1 Definitions

A **deployment set** is the unit that receives one configuration stream of generations (C1/C2 vocabulary). It has exactly one **owner**:

| Owner | A node of that owner | Authoritative source | Writers allowed |
|---|---|---|---|
| `file` | `gatewayd serve --config FILE`; no distribution client; reload by SIGHUP/admin socket | the file | the operator editing the file |
| `managed` | `gatewayd serve --managed BOOTSTRAP` with `source` absent or `"control-plane"` | PostgreSQL revisions in the control plane | Admin API (publish, rollback, rollout) |
| `kubernetes` | `gatewayd serve --managed BOOTSTRAP` with `source: "kubernetes"` | Gateway API objects, read by the controller | resource authors through the Kubernetes API; nobody through an Admin API |

The `source_id` on the wire carries the owner: `control-plane:<set_id>` (today) and `kubernetes:<set_id>` (K1). Fencing already compares `source_id` first (`SOURCE_CHANGED`, C2 §6 rule 2).

### 7.2 Identity of a Kubernetes-owned set

One Gateway is one set (TD §13: "satu deployment set per Gateway"). `set_id` is a UUIDv5 over the string `zaaf-gracia/kubernetes/<cluster_id>/<namespace>/<name>` in a fixed namespace UUID that the code defines; `cluster_id` is a string in the controller config (so the controller needs no access to `kube-system`). The node requires a UUID (`envelope.rs` `is_uuid`), which a Kubernetes UID also is, but TD's "Gateway UID" choice has a cost: deleting and re-creating a Gateway (routine in GitOps) changes the UID and so the `source_id`, and every node would NACK `SOURCE_CHANGED` until restarted. A stable derived id avoids that. The Gateway UID is kept in the ledger entry; when the live Gateway has another UID than the entry, the controller treats it as a new incarnation and bumps the epoch (§8.3), which nodes accept at any generation (C2 §6 rule 4). Recommendation, owner decision O9.

### 7.3 Where ownership is recorded and enforced

Ownership is checked at four layers; each alone blocks a second owner on its own path, and a test per layer proves it (§18.4).

| Layer | Record | Enforcement | Refusal the operator sees |
|---|---|---|---|
| 1. Node start | `serve --config` xor `serve --managed` (exists, C2 §3.1) | exit 2 if both or neither | process exit and journal |
| 2. Node bootstrap and envelope | new optional `/source` in the bootstrap: `"control-plane"` (default) or `"kubernetes"`; new capability `kubernetes_source` | the node accepts only snapshots whose `source_id` prefix equals its configured source; otherwise NACK `SOURCE_KIND_MISMATCH` (new code, pointer `/revision/source_id`) and nothing is applied | NACK in the distributor log and in Gateway status; node `last_apply` shows the code |
| 3. Distributor registry | the controller's registry accepts only node ids that are live data-plane pods of a set it owns (§11.2); the control plane's `node_identities` registry accepts only ids an admin registered | an unregistered id gets `PERMISSION_DENIED node_not_registered` | stream refused, `stream_refused` log |
| 4. Class claim | annotation `gateway.example.org/installation: <controller-namespace>/<lease-name>` on each `GatewayClass` the controller serves, written by the leader with a patch | a controller that finds a class claimed by another installation does not serve it: `/health/ready` 503 `class_claimed`, metric `gateway_controller_ownership_conflicts_total`, log `class_claimed`; no status write, no stream | readiness, metric, log; the class keeps its current owner's status untouched |

Layers 1 and 2 live on the data plane and make a K8s-owned node structurally unable to take configuration from a control plane (and a managed node from a controller), even when an operator points a bootstrap at the wrong endpoint or registers the same node id in two registries. Layer 3 keeps unknown or stale pods out. Layer 4 handles the one case no data-plane check sees: two controller installations with the same `controllerName` in one cluster, both writing status and both publishing to different node populations. Status written by two installations would flap; the claim makes the second one stop. The claim is advisory against a hostile cluster admin (anyone who can patch the class can change it) and decisive against configuration mistakes, which is its purpose.

### 7.4 Conflict cases, takeover and fence

| # | Case | Result |
|---|---|---|
| S1 | Two `sets[]` entries map the same Gateway, or two Gateways derive the same `set_id` | `gateway-controller check` and `run` exit 2 `CONFIG_INVALID` naming both entries |
| S2 | A second controller installation with our `controllerName` starts | Layer 4: it sets `class_claimed`, not ready, serves nothing; the first installation is unaffected |
| S3 | A Gateway's `spec.gatewayClassName` is changed to another controller's class | The set is retired: streams close with `PERMISSION_DENIED node_not_registered`, nodes go stale after 60 s (§11.3), the ledger entry is kept for the retention window (§8.3) |
| S4 | A node bootstrap says `source: "kubernetes"` but points at a managed distributor, or the reverse | Layer 2: NACK `SOURCE_KIND_MISMATCH`; the node keeps what it ran (or serves nothing if it had nothing) |
| S5 | A control-plane admin registers the node id of a data-plane pod | Harmless by construction: the pod connects only to its configured endpoint. The control plane has no way to publish to a node that is not connected to it |
| S6 | A set moves between owners (for example, from `managed` to `kubernetes`) | No live takeover. A node binds to one source at start. The move is: new bootstrap with the other `source`, node restart. The fenced old set is left idle. This is the same rule C2 §6 (rule 2) gives for moving a node between sets |
| S7 | The ledger entry is lost (ConfigMap deleted or restored from an old backup) | The epoch restarts from the wall clock, which is higher than any earlier epoch (§8.3), so nodes accept it. If it does not (clock stepped back), nodes NACK `EPOCH_STALE` and the controller reports `ledger_behind_nodes`; `gateway-controller fence --set NAME` raises the epoch above the highest epoch nodes report, bounded by `MAX_EPOCH_JUMP` 1000 as C2 §6 |
| S8 | Operator wants to move a class between installations | `gateway-controller takeover --class NAME` (needs patch on the class), which replaces the annotation; the old installation sees it on the next sync and stops (S2's behavior). Not automatic |

### 7.5 What does not change

The control plane gains no `source_owner` column, no new endpoint and no knowledge of Kubernetes sets. That is deliberate: the plan and ADR-004 forbid dual writes, FR-23 requires K8s-native to run without PostgreSQL, and a registry shared between the two systems would be exactly the coupling to avoid. Cross-system visibility belongs to U4 (§7.6) and to E7's environment mapping, where the CP can hold a read-only reference to an externally-owned set. If the owner wants the CP to refuse a node id that is in use by the controller, that is a registry-sharing feature for E7, not K1 (O2 mentions the alternative).

### 7.6 What a console shows

K1 builds no screen. It defines the data U4 and E7 read, and the behavior the console must follow (PRD FR-25, WEB_CONSOLE_DESIGN: Kubernetes-owned resources are read-only):
- **Owner badge** per set: `file`, `managed`, `kubernetes`. For `kubernetes`, the source reference is `cluster_id`, Gateway `namespace/name`, class, and the resource version last reconciled. No edit, publish or rollback control is enabled for it; the screen says the owner and links to the manifest workflow (GitOps), and never offers an Admin API write (a control-plane write to such a set is impossible, §7.5).
- **Where the data comes from** in K1: the Gateway `status` (conditions with `observedGeneration`), the ledger ConfigMap (epoch, generation, content hash, owner, class, installation), and the controller metrics (§15). A read-only controller status endpoint is not added in K1 because an authenticated API surface is a design of its own (U4).
- **Desired versus active** is the ledger's `(epoch, generation, hash)` against each node's reported active revision; the controller keeps the latter in memory from `Hello` and `ApplyResult` and exposes it only as metrics in K1.

## 8. Controller identity, leader election and the ledger

### 8.1 Roles of a replica

All replicas run informers, build documents and serve streams. Exactly one replica, the **leader**, holds the Lease and is the only one that: allocates a new generation in the ledger, writes status, writes the class claim, and garbage-collects ledger entries. Two replicas is the supported minimum for the test (plan K1: "uji dua replica controller pada cluster test"); one replica works and has no failover.

### 8.2 Why every replica serves streams

If only the leader served, the data plane would have to find the leader. A Service cannot, without the leader labelling its own pod (a `patch pods` right in the controller namespace, which RBAC cannot restrict to one name because pod names are dynamic). Then, after a leader loss, a node would wait for a new election (about 15 s), a label and endpoint update, and its own reconnect backoff (1 s doubling to 60 s, C2 §10), against a source lease of 60 s: too close (NFR-13 asks for controller leader recovery within 30 s, and a node should not go stale during it). With read-only serving by every replica, a node connected to a follower keeps receiving messages through a leader change, and a node whose replica dies reconnects through the Service to a live one. The rule that keeps this safe: **a replica sends a snapshot only when the document it built from its own cache hashes to the ledger's current `content_sha256`** (it uses the ledger's `(epoch, generation)`). A replica whose cache is behind or ahead has a different hash, sends nothing, and keeps heartbeating while healthy. Two replicas can never send different bytes under one `(epoch, generation)`, because the generation is allocated by CAS on the ledger and the bytes are a pure function of the cache (§10.4). Owner decision O7; the fallback is leader-only serving with the label approach, at the cost above.

### 8.3 The ledger

A ConfigMap `zaaf-gracia-ledger` in the controller namespace, **pre-created by the manifests** (so RBAC can name it and needs no `create`). One data key per set, key = `set_id`, value a JSON object:

```json
{"v":1,"owner":"kubernetes","installation":"gateway-system/zaaf-gracia-controller",
 "cluster_id":"prod-eu1","gateway":{"namespace":"gateway-system","name":"public","uid":"…"},
 "epoch":1798070400,"generation":7,"content_sha256":"<64 hex>","updated_at":"2026-12-24T10:00:00Z"}
```

- **Allocation.** When the leader's built document hashes to something other than the entry's `content_sha256`, it writes `generation + 1` and the new hash with an update that carries the ConfigMap's `resourceVersion`. A conflict means another writer changed the ConfigMap (another set, or a deposed leader): re-read and decide again. The write comes **before** any snapshot is sent: a snapshot with a generation that is not in the ledger is never sent (write-ahead). A deposed leader that still believes it leads cannot allocate: its update fails once the new leader has written, and it checks the Lease before each write.
- **Epoch.** A new entry starts at the Unix time in seconds, not at 1. Epoch bumps are `+1`, so they stay far below the wall clock, and any entry created later starts above every earlier one. This makes a lost or recreated ledger converge without an operator in the usual case (S7), where the control plane needs an explicit `fence` after a restore. Bumps happen on: a Gateway UID change (§7.2), and `fence`. Epochs fit `1 ≤ epoch ≤ 2^63−1` with room for centuries.
- **Size.** One ConfigMap is capped at 1 MiB; an entry is about 400 bytes, so the controller refuses more than `max_sets` 200 sets (config error at start) and the whole object is rewritten per generation (a few hundred kilobytes at the cap). That is a preview limit, recorded in R4.
- **Retention.** The leader removes the entry of a Gateway that is gone or retired after `ledger_retention` (24 h default), so a re-created Gateway within the window continues the history and a late one starts a new, higher epoch.
- **Why a ConfigMap and not a custom resource:** a CRD would add an API group to install, version and conformance-test before FR-85 decides the group, needs `create` or pre-created instances, and adds nothing the ConfigMap does not give. (Owner decision O9, with per-set ConfigMaps as the alternative that removes write contention at the cost of `create` rights.)

### 8.4 Lease

`coordination.k8s.io/v1` Lease `zaaf-gracia-controller` in the controller namespace, pre-created. Proposed timings (the usual client-go defaults; the verification of §24 V5 checks them): lease duration 15 s, renew deadline 10 s, retry period 2 s; all configurable within bounds. Holder identity is the pod name plus a random suffix. The leader renews by update with `resourceVersion`; if it cannot renew within the renew deadline it stops leader work **before** the lease can be taken (writes stop, `gateway_controller_leader` becomes 0) and keeps serving streams read-only. A candidate acquires only an expired lease and increments `leaseTransitions`. Worst-case leadership gap is lease duration plus retry period (about 17 s), inside the 30 s of NFR-13; nodes see no gap because followers serve. The Lease is never created by the controller; a missing Lease is `lease_missing`, not ready.

## 9. Watches, informers, queue and reconcile

### 9.1 Informers

One informer per (resource, namespace scope): `gatewayclasses` (cluster), `gateways` (per entry in `watch_namespaces`), `pods` (per data-plane namespace, `labelSelector` from the set config). Each informer does the standard sequence: list with `limit=500` and `continue`, remember `metadata.resourceVersion`, watch from it with `allowWatchBookmarks=true` and `timeoutSeconds=55`, apply `ADDED`/`MODIFIED`/`DELETED`, record bookmarks' `resourceVersion`, re-watch from the last version when the server ends the watch.
- **410 Gone** (or `ERROR` event with code 410, or any watch error that is not a plain disconnect): drop the watch, **relist**, diff against the store, and enqueue the keys whose objects changed or vanished. The store is replaced atomically after the new list, so a reconcile never sees a half-relisted store.
- **Disconnect or timeout**: re-watch from the last `resourceVersion` with exponential backoff and jitter (1 s doubling to 30 s, reset by a delivered event).
- **Silent stall**: each watch has a client read deadline of 65 s against the 55 s server timeout; nothing received means restart. A watch that connects but delivers nothing is bounded by this.
- **Synced** means the first list finished and the store is current; `source healthy` (§11.3) needs every informer synced.

### 9.2 What an informer stores

Only what reconcile reads, never the raw object: for a Gateway `metadata.{namespace,name,uid,generation,resourceVersion,deletionTimestamp}`, `spec.gatewayClassName`, `spec.listeners[].{name,port,protocol,hostname}`, `spec.addresses` presence, and `status.conditions` of our own writing; for a class `name`, `controllerName`, `generation`, annotations we own; for a pod `namespace`, `name`, `uid`, `phase`, `deletionTimestamp`, and nothing else. `managedFields`, other annotations and labels, and `status` are dropped at parse time. Free-text fields are never logged.

### 9.3 Bounds

| Bound | Default | On exceeding |
|---|---|---|
| Gateways in the store | 500 | informer marked `overflow`; source unhealthy (§11.3); metric and log; no more growth |
| GatewayClasses | 100 | same |
| Pods in the store, per data-plane namespace | 2000 (the distributor accepts at most 1000 streams) | same |
| Listeners per Gateway | 64 | that Gateway `Accepted=False` |
| Sets (`sets[]`) | `max_sets` 200 (§8.3) | config error at start |
| Document size | 4,194,304 bytes (node cap) | not published, status says so |
| Process memory | request 128 MiB, limit 256 MiB (proposed; measured in K1d and recorded) | the kubelet's OOM kill is the last resort; the caps above are the first |

Memory is bounded by object counts and by the trimmed objects, not by the number of events. The informers use list pagination, so a relist never holds the full raw response.

### 9.4 Queue

A keyed work queue: key = `(kind, namespace, name)` for `Gateway`, `(GatewayClass, name)` for classes, `(Pod, namespace, name)` for registry changes.
- **Deduplication.** A key already waiting is not added twice; a key being processed and enqueued again runs once more afterwards, once, however many events arrived (dirty-while-processing flag).
- **One worker per key**, two workers overall. Reconcile of different Gateways may overlap; the same Gateway never does.
- **Retry.** A failed reconcile re-enqueues its key with per-key exponential backoff, 1 s doubling to 300 s, with jitter (±20 %); success forgets the key. Failures that cannot heal by retry (an invalid listener) are not errors: they are status, reconciled again when the object changes.
- **Resync.** Every key is enqueued every 10 minutes (default) as a safety net, in jittered batches, so a missed event cannot persist.
- **Coalescing and fairness.** A `GatewayClass` event enqueues the Gateways of that class (bounded by the store caps); a pod event only enqueues the registry recheck of one set.
- The queue has a hard cap (4× the Gateway cap); at the cap new unique keys wait for resync and `gateway_controller_queue_dropped_total` counts it (this cannot happen below the store caps, and the test pins it).

### 9.5 Reconcile of one Gateway

Idempotent; every step reads the store, not the API, except the ledger (§8.3) and the final status patch.
1. Gateway absent from the store or `deletionTimestamp` set: retire the set (close its streams, schedule ledger retention). Done.
2. Resolve `gatewayClassName`; the class must exist, name our `controllerName` and be claimed by this installation (else ignore the Gateway: not ours, no status, no log noise at `info`).
3. Find the `sets[]` entry for the Gateway; none: status `Accepted=False` (§12), no set.
4. Check the Gateway against K1's supported surface (§10.1); collect problems per listener.
5. Build the document (§10.2), canonical bytes, SHA-256.
6. `gatewayd check`; a failure keeps the previous generation, records the first error code and pointer in status, and increments `gateway_controller_reconcile_errors_total{reason="check_failed"}`.
7. If the hash differs from the ledger's: leader only, allocate a generation (§8.3); a follower waits for the ledger watch to show the leader's write (it reads the ledger on a short poll, 1 s, plus on conflict). Install the snapshot for the set (`SnapshotSource`), which notifies connected streams.
8. Leader only: patch status if it differs (§12), using `resourceVersion` on the status patch of the Gateway and `observedGeneration` equal to the generation reconciled.
Total target, event received to snapshot written on every connected stream: p95 within 2 s on a healthy cluster (the C2 bound), recorded by the test; the 10 s convergence of NFR-09 is K3's measurement with routes.

## 10. K1 configuration adapter

### 10.1 What K1 supports from a Gateway

| Field | K1 behavior |
|---|---|
| `spec.gatewayClassName` | selects the controller (step 2 of §9.5) |
| `spec.listeners[]` with `protocol: HTTP`, a `port`, a `name` | mapped to a native listener (§10.2) |
| `spec.listeners[].hostname`, `allowedRoutes` | kept in the store, not used until K2 (routes) and K3 (selectors) |
| `protocol: HTTPS`, `TLS`, `TCP`, `UDP`, or `tls` options | `Accepted=False` at Gateway level in K1 with the unsupported reason (§12). HTTPS listeners need key material on the data plane; `Snapshot.secrets` is always empty until E2 and listener certificates are operator-mounted files named in the document (`control.proto` comment). Whether K3 solves it with mounted Secrets or waits for E2 is a K3 question (R5) |
| `spec.addresses` | unsupported (§6) |
| `spec.infrastructure`, `backendTLS`, `defaultScope` and other fields added after v1.0 | ignored if absent; rejected with the unsupported reason if set (list fixed by the pre-coding check V2) |

### 10.2 Native document

```text
apiVersion gateway.example.org/v1alpha1, kind <as native schema>, metadata.name = set name
spec.listeners   one entry per supported Gateway listener: id from the listener name, address and
                 http2 from the set's `listeners[]` mapping in the controller config
spec.admin       socket_path and telemetry.metrics_address as the bootstrap's values (ignored on a
                 managed node, required by the schema; the node ignores bootstrap-owned fields,
                 C2 §3.5)
spec.backends, spec.routes   empty (O4)
spec.limits, spec.timeouts   the node's defaults, from the controller config's `defaults`
```

**Why a listener mapping exists.** A listener's bind address is restart-required on a node, and a Gateway listener's `port` is the Service port, not the container port. So each set's config lists `listeners: [{ "gateway_listener": "http", "address": "0.0.0.0:8080" }]`; the controller publishes that address for the Gateway listener of that name, and the DP pod's `containerPort` and the Service's `targetPort` are set to match by the manifests. A Gateway listener with no mapping is `Accepted=False`; a mapping edit that changes an address is not applied to running pods (the node NACKs `RESTART_REQUIRED`, the controller reports it, and a rolling restart of the data plane applies it). Gateway listener names (RFC 1123 labels) are lower-cased and padded to the native id pattern `^[a-z][a-z0-9-]{0,62}$`; names that do not fit are `Accepted=False`.

### 10.3 The empty table (OWNER DECISION O4)

Because native requires one route and one backend, a Gateway with no attached route cannot be published today, and neither can a managed set whose routes were all removed (a revoke-everything change is inexpressible, which is itself a gap). Options: (a) relax `routes` and `backends` to `minItems: 0` in the native schema, with a new `check` warning `NO_ROUTES` so a standalone file that empties its routes is still visible; unmatched requests already answer 404 (FR-03 evidence); (b) add `CompileContext::kubernetes()` and a Kubernetes-only schema; (c) publish nothing until a route exists. **Recommended: (a).** It is one contract, it fixes the managed gap too, and (c) makes K1 untestable end to end. The cost is a V1 contract change: schema, `structure.rs`/`compile.rs` checks, tests, `examples`, and the web console's generated types (the drift check). That change is K1c's first task and is small; if the owner prefers (b), K1 carries a larger compiler change.

### 10.4 Determinism

The document is a pure function of the stores, the controller config and the mapping: listeners sorted by id, objects as sorted-key canonical JSON, no timestamps, no resource versions, no random ordering. A test builds the same inputs in shuffled order from two separate processes and asserts equal bytes. This property is what makes D8 safe, and it is a test, not a hope.

### 10.5 Capabilities

`required_capabilities` is computed by the same rules as `distributor/capabilities.py` (always `routing`, `managed`; `https_listeners`, `jwt`, ... only when the document needs them), plus `managed_staleness` (the lease is non-zero, as in C3) and `kubernetes_source`. The names are checked against a real `gatewayd` binary in a test, as the control plane does. A node that lacks one is shown `incompatible`, gets no snapshot, and the Gateway's `Programmed` message names the missing capability.

## 11. Distribution to nodes

### 11.1 Stream serving

The controller embeds the distributor core (§4.3) behind mTLS on `distributor.listen.address` (default `0.0.0.0:8471` in a pod; the control plane's default is loopback). Everything C2 §5 to §7 says about streams applies unchanged: Hello checks, one in flight, the 120 s apply timeout, the temporary-NACK retry (`RELOAD_BUSY`, `PREPARE_TIMEOUT`, `NOT_READY`), heartbeats every 10 s, the 30 s idle and write deadlines, supersede, 1000 streams, the server options. K1 adds only: the snapshot a node is offered is the set's current snapshot (no rollout, no canary: those are C3 features and have no meaning when the Gateway is the source of truth; every ready node gets the newest generation), and the `SourceGate` of §11.3.

### 11.2 Node identity and authorization

**Identity.** Same as C2: the operator's CA issues certificates with exactly one URI SAN `zaaf://node/<node-id>`. The controller trusts one CA bundle file, `distributor.client_ca_file`. No CA in the controller and no bootstrap tokens (C2 §1; enrollment automation is outside K1).

**Authorization** replaces `node_identities`: a TLS-authenticated node id is accepted for a set when (1) it matches the set's `node_id_pattern` (default: the Deployment name followed by `-` and any `[a-z0-9-]` suffix; the controller config states it per set), (2) a Pod of that name exists in the set's data-plane namespace in the pod informer with the set's labels, and (3) `Hello.node_id` equals the certificate id, as in C2. A pod that is gone or not matching is refused with `PERMISSION_DENIED node_not_registered` and its open stream is closed within a second of the pod's deletion event (the registry-change notification of C2 §5.2 step 7, now driven by the informer, with the 60 s periodic recheck kept). This is the answer to TD §13's "list of deployment sets and nodes from the bootstrap": a static list cannot follow pods that start and stop, so the list is the live pod set. It does not stop a stolen key and certificate of a live pod from being used elsewhere; only short certificate lifetimes do (R6).

**Per-pod identities (OWNER DECISION O5).** Because a second stream for one node id supersedes the first, replicas of one Deployment cannot share a certificate. Options: (a) a per-pod certificate issued at pod start by a certificate provisioner that can template the pod name into the URI SAN (cert-manager's CSI driver supports a `uri-sans` attribute with pod variables; V6 checks the exact syntax) with the Deployment unchanged; (b) a StatefulSet with one pre-created Secret per ordinal (an init container selecting by ordinal, or one Secret per pod template, which means all keys visible to all pods); (c) a controller that signs per-pod CSRs (a CA in the controller; rejected for K1). **Recommended: (a) as the documented path, and a one-replica data plane with a single Secret as the supported shape for the development and `kind` tests**; a Deployment of more than one replica with one shared certificate is explicitly unsupported, and the controller says so (`node_superseded` counter and log) when it sees streams fight.

### 11.3 Source health and the 60 second lease (OWNER DECISION O6)

TD §13: a Kubernetes-native snapshot has a lease of 60 s, renewed at most every 20 s only while the source is synchronized and the API reachable; when it lapses, new requests are refused and readiness drops; a data-plane heartbeat alone must not renew it. The node cannot tell a heartbeat from a snapshot for staleness: any message on an answered stream is contact (verified, §2). So the rule is moved to the sender: **while the source is unhealthy the controller sends nothing**, no snapshot, no heartbeat, and closes every stream; it refuses new Hellos with `UNAVAILABLE source_unhealthy` (which is a status, not a message, so it is not contact). While healthy it sends heartbeats every 10 s (inside the 20 s ceiling) and snapshots as they come. Each snapshot carries `max_stale_seconds = 60`; the node then answers 503 `config_stale` and reports not ready (`snapshot_stale`) 60 s after the last message. The node needs no change for this: it enforces any non-zero limit and the 1800 floor exists only in the control plane (verified), and `managed_staleness` is already a node capability.

**Source healthy** means all of: every informer synced and not outside `synced` for more than 15 s (a quick relist does not flip it); the periodic probe (a cheap `GET` of the ledger ConfigMap every 5 s) succeeded within the last 15 s, which exercises API reachability, authentication and the ledger; the ledger is readable; `gatewayd check` is runnable (a startup self-check and the last run's outcome); no informer is in `overflow`; the controller has not lost its configured state (`CONFIG_INVALID`). The principle: any condition that would stop the controller from shipping a change, in particular a revocation, within its target makes the source unhealthy, because a node that cannot hear about a revocation must stop serving after the lease (fail closed). Leadership is not part of health: followers serve.

**Failover and the lease.** A node on a dead replica reconnects through the Service to a live one. Worst case from the last message: stream failure detected within 30 s (heartbeat timeout) on a hard node loss, then 1 s backoff, so a reconnect lands near 31 s, inside 60 s. A test measures it (§18.4). If it proves too tight, the lease default rises; it is a config value (`source_lease_seconds`, 30 to 3600, default 60), not a constant.

**Revocation on a connected stream.** A change that removes access reaches connected nodes as a new snapshot in the same pipeline as any change (K3 measures NFR-09). Existing long-lived streams are not cut by a snapshot; that is a data-plane drain concern, as in TD §13 (not changed by K1).

### 11.4 Changes on the node side (small, additive)

All behind the existing contract, none touching the request path:
1. `managed-bootstrap-v1alpha1.schema.json` and `bootstrap.rs`: optional `/source` (`"control-plane"` default, `"kubernetes"`), `additionalProperties` stays false.
2. `envelope.rs` `verify`: `source_id` must be `<source>:<set_id>` for the configured source; mismatch NACK `SOURCE_KIND_MISMATCH` (pointer `/revision/source_id`). `fence.rs` is unchanged: `SOURCE_CHANGED` still compares full ids.
3. `apps/gatewayd/src/serve.rs`: capability `kubernetes_source` appended to `CAPABILITIES`; managed status shows `source`.
4. `control.proto`: comments only, as C2 §5.5: the `payload_format` comment stops saying the runtime IR is "K1"; `Snapshot.max_stale_seconds` says the floor of 1800 applies to the control plane and a Kubernetes-native source may use a smaller value. Generated code is regenerated for the comment change in both languages; no field changes.
5. Tests: node unit tests for the envelope, an integration test that a `source: "kubernetes"` node refuses a `control-plane:` snapshot and the reverse, and the capability parity test.
The data-plane image is built from the same Dockerfile; no new binary.

### 11.5 Data-plane shape in the cluster

`deploy/kubernetes/base/deployment.yaml` (one data plane per Gateway): `Deployment` (replicas per O5), container args `serve --managed /etc/gateway/bootstrap.json`; bootstrap from a ConfigMap with `source: "kubernetes"`, `control_plane.endpoint` the controller's distributor Service (`https://zaaf-gracia-controller.gateway-system.svc:8471`), `server_name` equal to a SAN of the distributor certificate, `identity` files from the per-pod volume, `admin.socket_path` `/run/gateway/admin.sock` on a memory `emptyDir`, `health.address` `0.0.0.0:9091`, `cache.directory` an `emptyDir`, `telemetry.metrics_address` a pod address; `readinessProbe` `httpGet /health/ready` on 9091 (so a pod receives Service traffic only after it serves a snapshot), `livenessProbe` `/health/live`; `terminationGracePeriodSeconds: 75`; non-root uid 10001, read-only root filesystem, `capabilities.drop: [ALL]`, `seccompProfile: RuntimeDefault`, no host namespaces, resource requests and limits; `service.yaml`: `ClusterIP` for the Gateway's listener ports with `targetPort` matching the mapping (the operator changes the type for external access: provisioning is K4; a GatewayClass does not create a load balancer, plan K1). Rolling update `maxUnavailable: 0`, `maxSurge: 1`. Topology spread and PDB are E9.

## 12. Status reporting

K1 writes three things, all with `observedGeneration` equal to the generation of the object it reconciled, patched with the status subresource and skipped when unchanged (so a quiet cluster produces no writes and no watch churn):

| Object | Condition | Meaning in K1 | Reasons (pinned-release names; custom ones marked) |
|---|---|---|---|
| `GatewayClass` | `Accepted` | `True` when the class names our `controllerName` and the installation holds the claim | `Accepted`; `False` with `InvalidParameters` if `parametersRef` is set (not supported) |
| `Gateway` | `Accepted` | `True` when the class is ours, a `sets[]` entry maps the Gateway, and every listener is supported (§10.1) | `Accepted`; `False` with `ListenersNotValid`, `UnsupportedAddress`, or a custom `NotMapped` for an unmapped Gateway, and message text naming the problem without echoing user text |
| `Gateway` | `Programmed` | `True` only after at least one eligible, ready node has ACKed the **current** generation; `False` with `Pending` before the first ACK, with `Invalid` after a permanent NACK of the current generation (the NACK code is in the message), `Unknown` when the source is unhealthy | `Programmed`, `Pending`, `Invalid`; custom `SourceUnhealthy`, `NoReadyNode` |

Rules: `Programmed=True` is never set from "the document was compiled" or "the snapshot was sent", only from an `ApplyResult` ACK for the current `(epoch, generation)` (FR-22; TD §13: Programmed only after the relevant configuration is active). K1 writes no `status.addresses`, no `status.listeners` (so no `attachedRoutes`, which would be false while routes are not watched) and nothing for objects of other controllers. Status writes use `resourceVersion` on the patch; a 409 re-reads and retries once, then the key is retried by the queue. Only the leader writes status; followers compute the same decision and do not write. Whether the custom reasons are acceptable is check V3 in §24. Listener-level conditions (`Accepted`, `Programmed`, `ResolvedRefs`, `Conflicted`) arrive with K2.

## 13. Failure modes

| Failure | Detection | Controller behavior | Data-plane effect | Recovery |
|---|---|---|---|---|
| API server unreachable at start | list fails | not ready `api_unreachable`, retry with backoff 1 s to 30 s, no stream accepted (source unhealthy) | pods that were running keep serving for up to 60 s then answer 503 `config_stale`; new pods wait with `no_snapshot` | automatic when the API returns; the stores are rebuilt by list |
| API server lost while running | watch errors, probe fails, Lease renewal fails | stores keep their last state but are not trusted: source unhealthy within 15 s; leader work stops at the renew deadline; no message, streams closed | same as above: serves up to the 60 s lease, then 503 | on recovery informers relist (410 or resync) and the controller resumes; no snapshot is lost because the document is rebuilt from the stores |
| Gateway API CRDs not installed (`404` on the group/resource) | list returns 404 for `gatewayclasses`/`gateways`; discovery check | state `crd_missing`; **never** treated as "no Gateways" (that would retire every set); not ready with `crd_missing:<resource>`; source unhealthy; polls discovery every 30 s | lease lapses, 503 `config_stale` (fail closed; the operator removed the API, not a route) | install the CRDs; informers start; sets resume under the same epoch |
| CRD installed at an unsupported version | list or discovery shows only versions other than `v1` | `crd_version_unsupported`, same handling | same | upgrade the CRDs |
| Watch returns 410 or a bad `resourceVersion` | event or status 410 | relist, diff, enqueue changes (§9.1) | none unless the relist exceeds the 15 s grace | automatic |
| Ledger ConfigMap or Lease missing, or RBAC denies it | 404/403 on get or update | not ready `ledger_unavailable` / `lease_missing`; no generation can be allocated, so source unhealthy | lease lapses | operator fixes manifests |
| Ledger CAS conflict | 409 on update | re-read and decide again; counted | none | automatic |
| Leader lost or crashed | Lease expiry | another replica acquires within about 17 s and continues from the ledger; followers served throughout | none for nodes on live replicas; nodes of the dead replica reconnect | automatic; test asserts ≤ 30 s (NFR-13) and no stale node |
| Two controllers write the same Gateway | class claim differs | the second stops (§7.4 S2) | none | `takeover` or remove the duplicate |
| Data-plane pod unreachable or not ready | no stream, or Hello not received | nothing to do; `Programmed` only requires an eligible ready node, not all | Service excludes it by readiness | automatic |
| Node NACKs permanently | `ApplyResult` NACK, code not temporary | stays on the previous generation; `Programmed=False/Invalid` with the code if no node holds the current one | the node keeps its previous config | fix the Gateway or the mapping; a new generation retries |
| Node NACKs `RESTART_REQUIRED` (listener address change) | NACK code | reported; status message says restart; no retry | node keeps old listeners | rolling restart of the data plane |
| `gatewayd check` rejects the built document, or times out, or is missing | runner result | previous generation stays; `Accepted`/`Programmed` message; counted; if the binary is missing the source is unhealthy | previous config until lease | fix the cause (a controller bug is a defect, not user input) |
| Document over 4 MiB | size check | not published | previous config | reduce the Gateway (cannot happen in K1 without routes) |
| Informer overflow | store cap | source unhealthy | lease lapses | raise caps or reduce scope; documented |
| Clock stepped back (new ledger epoch below nodes') | nodes NACK `EPOCH_STALE` | `ledger_behind_nodes`, metric | nodes keep the old config | `gateway-controller fence --set NAME` |
| Controller config invalid | `check` at start | exit 2 with pointers; never starts half-configured | existing pods keep their lease then 503 | fix config |
| Memory pressure / OOM kill | kubelet | the pod restarts, the other replica serves | none | resource tuning |

No row has the controller keep sending messages while it cannot ship changes. That is the single rule behind the whole table.

## 14. RBAC and manifests

Manifest files: `deploy/kubernetes/base/{kustomization,namespace,controller,rbac,deployment,service,networkpolicy}.yaml`. Names below are the defaults; the sample serves one Gateway `public` in `gateway-system`.

```yaml
# rbac.yaml (excerpt). No Secret, no Event, no Namespace, no cluster-wide Pod access.
apiVersion: v1
kind: ServiceAccount
metadata: {name: zaaf-gracia-controller, namespace: gateway-system}
automountServiceAccountToken: true
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: zaaf-gracia-controller-classes}
rules:
  - apiGroups: [gateway.networking.k8s.io]
    resources: [gatewayclasses]
    verbs: [get, list, watch]
  - apiGroups: [gateway.networking.k8s.io]
    resources: [gatewayclasses]
    resourceNames: [rust-gateway]          # the classes named in the controller config
    verbs: [patch]
  - apiGroups: [gateway.networking.k8s.io]
    resources: [gatewayclasses/status]
    resourceNames: [rust-gateway]
    verbs: [patch]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role                                  # one per entry of watch_namespaces
metadata: {name: zaaf-gracia-controller-gateways, namespace: gateway-system}
rules:
  - apiGroups: [gateway.networking.k8s.io]
    resources: [gateways]
    verbs: [get, list, watch]
  - apiGroups: [gateway.networking.k8s.io]
    resources: [gateways/status]
    resourceNames: [public]                 # the Gateways named in sets[]
    verbs: [patch]
  - apiGroups: [""]
    resources: [pods]                       # the data-plane namespace, here the same
    verbs: [get, list, watch]
  - apiGroups: [coordination.k8s.io]
    resources: [leases]
    resourceNames: [zaaf-gracia-controller]
    verbs: [get, update, patch]
  - apiGroups: [""]
    resources: [configmaps]
    resourceNames: [zaaf-gracia-ledger]
    verbs: [get, update, patch]
```

Notes. (1) `patch` on named classes and Gateway statuses relies on names known to the operator, which `sets[]` already requires (TD §13: the mapping is the operator's). (2) `list`/`watch` cannot be restricted by `resourceNames` without a field selector, so reads of Gateways and pods are namespace-wide inside the granted namespaces; that is the reason for per-namespace Roles instead of one ClusterRole (OWNER DECISION O8: the recommended default is explicit namespaces; a cluster-wide ClusterRole is a documented alternative). (3) The Lease and ledger are pre-created, so there is no `create`. (4) Pod `get/list/watch` exposes pod specs in the data-plane namespace to the controller (not Secret values); it is the price of §11.2's authorization, and a static list is the alternative. (5) K2 adds `httproutes`, `grpcroutes`, `services`; K3 adds `referencegrants`, `namespaces`, `secrets` (metadata first), each with its own justification. (6) A test runs the controller with exactly this RBAC and checks `auth can-i` denies Secrets, Events, Namespaces and cross-namespace pods.

`controller.yaml`: `Deployment` with 2 replicas, `RollingUpdate` `maxUnavailable: 1`, `topologySpreadConstraints` by hostname (soft), `PodDisruptionBudget` `minAvailable: 1` (a controller PDB is in K1; the data-plane one is E9), config `ConfigMap`, distributor server certificate and client CA mounted from Secrets as **volumes** (the controller never calls the Secret API), the pre-created Lease and ledger `ConfigMap`, `Service` `zaaf-gracia-controller` on 8471 (gRPC, ClusterIP) and the health port 8472, container security context as for the data plane, `terminationGracePeriodSeconds: 30`, resources. `networkpolicy.yaml`: ingress to the distributor port only from data-plane pods (by label) and to the health port only from the monitoring namespace; egress to DNS and the API server; if the cluster has no policy enforcement the file is inert, and the runbook says so.

## 15. Observability

Logs: JSON lines as the control plane (`logs.py`): `controller_started`, `config_loaded`, `informer_synced{resource}`, `watch_restarted{resource,reason}`, `relist{resource,objects}`, `leader_acquired`, `leader_lost`, `class_claimed`, `reconcile{kind,namespace,name,result,duration_ms}`, `ledger_allocated{set,epoch,generation}`, `snapshot_installed`, `source_health_changed{healthy,reasons[]}`, `stream_opened`, `stream_refused{code}`, `stream_closed{code}`, `apply_result{status,error_codes}`, `status_written`. Fields are namespaces, names, UIDs, generations, hashes (hex), counts and codes, never object bodies, snapshot payloads, certificate PEM, tokens or `ApplyError.message`.
Metrics (Prometheus text on the health port, `GET /metrics`, cluster-internal only; every label is a closed set or a configured set name, at most 200 sets, never a node id or a Gateway free-text field): `gateway_controller_info{version,gatewayd_version}`, `_leader`, `_source_healthy`, `_source_unhealthy_reason{reason}`, `_informer_synced{resource}`, `_informer_objects{resource}`, `_watch_restarts_total{resource,reason}`, `_relists_total{resource}`, `_queue_depth`, `_queue_retries_total`, `_queue_dropped_total`, `_reconcile_duration_seconds` (histogram), `_reconcile_errors_total{reason}`, `_ledger_cas_conflicts_total`, `_snapshots_installed_total`, `_streams_open`, `_streams_refused_total{code}`, `_apply_results_total{status,code}`, `_status_writes_total{kind,result}`, `_ownership_conflicts_total`, `_node_superseded_total`. Probes: `/health/live` 200 while the loop runs; `/health/ready` 200 only when informers are synced, the claim is held, the ledger and Lease are present and the validator is runnable, else 503 with `reasons[]` from a closed list (`api_unreachable`, `crd_missing:<resource>`, `crd_version_unsupported`, `class_claimed`, `ledger_unavailable`, `lease_missing`, `validator_unavailable`, `informer_overflow`, `config_invalid`). Readiness of the controller never gates the data plane's readiness: the data plane's is its own `/health/ready`.

## 16. Packaging: K1 versus K4

**K1** ships what an engineer needs to run the preview and what the tests need: the controller and data-plane images (Dockerfiles), the base manifests of §14 with `kustomization.yaml` (plain `kubectl apply -k`), a sample Gateway and GatewayClass (the existing example), and a runbook `docs/runbooks/kubernetes.md` (install, certificates, per-pod identity, failure behavior, fence and takeover). **K4** owns Helm (`deploy/helm/`), multi-namespace install, upgrade and uninstall tests, address provisioning and the conformance harness (plan K4 files). Reason: a chart freezes values and naming before K2 and K3 add watched resources and RBAC; K1 manifests are meant to change. Owner decision O12; the alternative (Helm already in K1) means rewriting the chart twice.

## 17. Security

| # | Threat | Control |
|---|---|---|
| T1 | Secrets in logs, status, metrics or errors | No object bodies logged; fixed field list (§15); status messages built from codes and field pointers, never user strings; a canary test puts a marker string in every user-controlled field of a Gateway (annotations, listener names, hostnames) and greps all log lines, metrics, statuses and the ledger |
| T2 | Controller compromise reads cluster Secrets | K1 requests no Secret access at all; certificate material is mounted by the operator into the controller pod only |
| T3 | Wide read access to the cluster | per-namespace Roles, `resourceNames` where the API allows, no cluster-wide pod or Secret access |
| T4 | A resource author influences the data plane beyond intent | the set mapping, listener mapping and node authorization are the operator's config, not Gateway content; K1 ignores `allowedRoutes` and has no routes; a Gateway cannot change an address, a port or another set's config |
| T5 | A Gateway names a class of another controller, or claims ours without mapping | step 2 and 3 of §9.5: not ours, ignored; not mapped, `Accepted=False` and no set |
| T6 | Rogue node or stolen identity | mTLS to the operator's CA, exact SAN, registry by live pod (§11.2), one stream per id with supersede (so a stolen identity is visible as `node_superseded`), short-lived per-pod certificates (O5), certificate expiry closes the stream (C2) |
| T7 | Stale or replayed configuration | fencing on `(source_id, epoch, generation, sha)` at the node; write-ahead ledger; payload digest check |
| T8 | A controller that cannot reach the API keeps the old authority alive | source lease (§11.3): silence, then `config_stale` after 60 s |
| T9 | Two controllers publish different content under one generation | allocation by CAS; the hash rule of §8.2 |
| T10 | Document injection into `gatewayd check` | argv list, no shell, private temp dir, size and time caps, output never logged |
| T11 | Denial of service through event storms | dedup queue, per-key backoff, store caps, queue cap, relist rate limit (a relist at most every 5 s per resource) |
| T12 | Controller image and pod hardening | non-root, read-only root, drop ALL, `RuntimeDefault` seccomp, no host namespaces, no service account token for the data plane (`automountServiceAccountToken: false` on data-plane pods, which never call the API) |
| T13 | Information leak about other namespaces | K1 lists only configured namespaces and writes nothing outside the set config; the existence of unauthorized targets is a K2/K3 topic and the K3 error rule applies there |

## 18. Testing strategy

### 18.1 Levels

1. **Unit (pytest, no network).** Queue (dedup, dirty-while-processing, per-key backoff with a fake clock, caps), informer state machine on scripted event streams, adapter and canonical bytes, determinism, ledger CAS logic, ownership checks, source-health state machine, status condition builder, config validation, redaction canary. Fast; runs on every platform.
2. **Fake API server.** An in-process asyncio HTTP server (`tests/fake_kube.py`) that implements only the verbs of §4.5 with `resourceVersion` semantics, list pagination, watch with bookmarks and timeouts, injected 410, injected disconnects and silent stalls, status subresource, update preconditions (409), 403/404 injection, and a controllable clock. It is a test double for our own client, not a Kubernetes implementation, so its semantics are checked against a real API server in level 3.
3. **`kind` integration on Linux.** A real API server and real pods: controller (2 replicas) and data-plane pods (real `gatewayd` image). Used also as the contract test of the fake server: a small set of API-semantics tests runs against both.
4. **Existing suites as regression.** The control-plane and node suites run in CI as before; K1a's extraction is proven by them passing unchanged.

`envtest` (kube-apiserver and etcd binaries without nodes) is not chosen: it adds binaries and Go-oriented harness assumptions for little over `kind`, which also gives the pod and readiness behavior K1 needs. If `kind` cannot run where the owner works, envtest is the fallback for the API semantics tests only (V8).

### 18.2 The plan's checkboxes, as tests

| Plan K1 checkbox | Test |
|---|---|
| enqueue deduplication | `test_watch_queue.py`: N events for one key run once; an event during processing runs once more; distinct keys are independent |
| rate-limited retry | same file: failures back off 1, 2, 4 ... 300 s with jitter bounds on the fake clock; success resets; a flood of failures does not starve other keys |
| watch 410/relist | same file against `fake_kube`: resourceVersion expiry mid-watch gives a relist, a diff, enqueues for changed and deleted keys, and the store is never half-replaced; a 410 during relist restarts the relist |
| leader failover | `test_leader.py` (fake) and `tests/kubernetes/test_k1_failover.py` (`kind`): kill the leader pod, a follower holds the Lease within 20 s, the ledger continues, no generation repeats, data-plane pods stay ready |
| source ownership conflict | `test_ownership.py`, `test_k1_ownership.py`: second installation does not serve (class claim); `source: "kubernetes"` node refuses a `control-plane:` snapshot and a `control-plane` node refuses `kubernetes:`; duplicate `sets[]` exits 2; two `Gateway` objects of different classes never share a set |
| DP Deployment and Service explicit | `test_k1_lifecycle.py`: apply `base/`, a GatewayClass creates no Service or Deployment, nothing outside the manifests is created |
| Kubernetes config adapter and distributor without the database | `test_adapter.py`; `test_k1_lifecycle.py` asserts the controller pod has no database setting and starts without PostgreSQL in the cluster |
| two controller replicas on a test cluster | `test_k1_failover.py` |

### 18.3 Unit and fake-server cases beyond the checkboxes

Source health: each of the conditions of §11.3 flips health and the controller sends nothing within one tick; a relist of under 15 s does not flip it. Ledger: concurrent allocation from two writers yields distinct generations; a deposed leader's write fails; a lost entry restarts at a higher epoch; UID change bumps the epoch; retention. Snapshot rule: a replica whose cache differs sends nothing; two replicas with equal caches send identical bytes. CRD missing is not an empty list. Authorization: pod delete closes the stream within 1 s; a certificate of a pod that does not exist is refused; `Hello.node_id` mismatch. Status: `Programmed` only after ACK of the current generation; quiet cluster writes nothing; two reconciles are idempotent; `observedGeneration` follows. Redaction canary. Config schema negative tests.

### 18.4 `kind` scenarios (`tests/kubernetes/`)

K1-1 lifecycle: install `base/`, GatewayClass `Accepted`, Gateway `Accepted`, data plane becomes ready only after the ACK, `Programmed=True`, a request to the mapped listener answers 404 (empty table), the controller has no PostgreSQL. K1-2 change: edit a listener port mapping (restart-required path) and an allowed field, and watch NACK and status. K1-3 failover: delete the leader pod, assert Lease holder changes within 20 s (NFR-13's 30 s), the data plane never loses readiness and never answers `config_stale`; delete a data-plane pod, assert reconnect and readiness. K1-4 partition: block the controller's API access (stop the API server container in the kind node), assert source unhealthy, streams closed, the data plane answers 503 `config_stale` after 60 s and returns to ready after restore, with no new generation needed. K1-5 CRD removal: delete the Gateway CRD, assert `crd_missing`, no set retired, lease lapse, recovery on reinstall under the same epoch and generation. K1-6 ownership: second controller installation in another namespace; node with the wrong source. K1-7 RBAC: only the shipped rules; negative `can-i`. K1-8 limits: 500 Gateways of a foreign class and 2000 foreign pods in the stores stay under the memory limit (a synthetic load), and informer overflow flips health. K1-9 canary: marker strings in Gateway fields never appear in logs.

### 18.5 Environment and evidence

The `kind` jobs need Docker and Linux (amd64 and arm64 per the global constraints). GitHub Actions is blocked by billing at the time of writing, so the K1 evidence is local `kind` runs recorded with commands, versions and commit (like `docs/evidence/console-u3-managed/`) and the workflow files exist but are not claimed green (O10). Tests that need Linux-only behavior are not skipped silently: a missing prerequisite fails the run.

## 19. Requirements traceability

| Requirement | K1 contribution | Test / evidence | Remaining |
|---|---|---|---|
| FR-20 (controller handles GatewayClass, Gateway, HTTPRoute, GRPCRoute, Service, Secret, ReferenceGrant) | GatewayClass and Gateway; controller and data-plane lifecycle; `Pod` for authorization | §18.2, K1-1 | the other kinds: K2, K3 |
| FR-21 (attachment, cross-namespace permission, revocation) | none (listener attachment of routes needs routes) | n/a | K2, K3 |
| FR-22 (status and `observedGeneration` separate accepted, valid, active) | `Accepted`, `Programmed` at set level, ACK-based; `observedGeneration`; no invented status | `test_status.py`, K1-1 | listener and route status: K2 |
| FR-23 (K8s-native source of truth, no CP database, no dual edit) | no PostgreSQL; ownership at four layers; duplicate ownership refused | `test_ownership.py`, K1-6, K1-1 | route source: K2 |
| FR-47 (controller failover, no stale generation, no revived revoked access) | Lease, ledger write-ahead, followers serve; no generation repeats | K1-3, `test_ledger.py` | HA of the data plane: E9; distributor HA of the control plane: E9 |
| FR-25 (K8s read-only in the console) | defines the read-only data and the owner badge contract (§7.6) | none in K1 | U4 |
| FR-41/NFR-15 (source owner per environment, no cross-environment leaks) | owner recorded and enforced per set; no secret crosses | `test_k1_ownership.py` | E7 promotion artifacts |
| NFR-09 (converge 10 s, revoke 5 s) | pipeline and p95 2 s bound for the change-to-snapshot leg; no route revocation yet | K1 latency test | K3 measurement |
| NFR-13 (controller leader recovery ≤ 30 s) | Lease timings (§8.4) | K1-3 | with E9 profile |
| NFR-17 (provider event storm, API outage, expiry) | queue, relist, source lease behaviors for the K1 resources | K1-4, K1-5, `test_failure_modes.py` | R3 resources |
| ACCEPTANCE_MATRIX rows that list K1: FR-20 (K1, K2), FR-23 (K1, K2), FR-47 (E9, C1, C2, C3, K1), FR-64 (R3, K1, K3) | evidence above; the FR-23 row requires "duplicate source ownership ditolak"; for FR-64 K1 contributes only the Gateway-independent parts (class ownership, namespace RBAC, pod and API outage handling), not Ingress | | R3 for Ingress |

## 20. Conflicts between documents and code

| # | Conflict | Resolution |
|---|---|---|
| C-1 | The plan calls the C2 distributor a "library" usable "tanpa repository PostgreSQL"; the code is a database-bound service (`Distributor(settings)`). | §4.3: extract a core; K1a. |
| C-2 | `control.proto` says the runtime IR format is for K1; the plan builds the IR in K2 and TD §4 says "M1 hanya menghasilkan subset forward". | K1 sends native JSON; comment corrected; IR with K2. |
| C-3 | TD §13 says a heartbeat must not extend the lease; the node and `managed.md` say any message is contact. | Moved to the sender (§11.3): no messages while unhealthy. No node change. |
| C-4 | TD §13 lease 60 s versus C3's floor of 1800 s for `max_stale_seconds` and the proto comment "at least 1800". | The floor is a control-plane rule (set policy, CHECK). The node accepts any value; the proto comment is clarified. |
| C-5 | TD §13 says the mapping is by "Gateway UID" and nodes come from "a list in the bootstrap". UIDs change on re-creation; a list cannot follow pods. | §7.2 stable derived id with UID recorded; §11.2 live pod authorization. |
| C-6 | PRD/TD/plan say "DP Deployment"; C2 allows one stream per node id, so replicas cannot share an identity. | §11.2, O5. |
| C-7 | Native schema needs ≥ 1 route and ≥ 1 backend; a Gateway with none must be representable. | §10.3, O4. |
| C-8 | `docs/PROJECT_STRUCTURE.md` lists `.github/workflows/python.yml`; the repository has one workflow per component and the plan names `kubernetes.yml`. | K1 adds `controller.yml` and `kubernetes.yml`. |
| C-9 | TD §2 baseline is CPython 3.13; `pyproject.toml` of the control plane says `>=3.12`. | Controller follows the repository (`>=3.12`), CI pins the interpreter. |
| C-10 | The plan's K1 file list omits the shared core, the ledger, the class claim, the adapter and the node changes. | §5 and §21 list them; the plan is updated with K1. |
| C-11 | `ACCEPTANCE_MATRIX` FR-23 says "duplicate source ownership ditolak" without saying where. | §7.3 defines four layers and the tests. |
| C-12 | `README.md` says a ConfigMap-volume config symlink swap needs a restart for `gatewayd`; irrelevant for managed pods (the bootstrap is read at start and snapshots are not files), but easy to misapply. | Documented in the runbook: the data-plane bootstrap is not hot-reloaded. |

## 21. Decomposition

Four parts, in this order; each ends green and independently reviewable.

| Part | Delivers | Tests | Depends on |
|---|---|---|---|
| **K1a: distributor core extraction** | `python/distributor-core`, the four interfaces, control plane switched to it, shared generated proto, nothing user-visible | the whole control-plane suite unchanged; unit tests of the core with in-memory doubles | main |
| **K1b: controller skeleton** | `python/controller` (`kube`, `watch`, `queue`, `leader`, `settings`, `health`, `metrics`, `logs`), `fake_kube`, config schema, Dockerfile | `test_watch_queue`, `test_leader`, fake-server cases | none (parallel to K1a) |
| **K1c: ownership, ledger, adapter and node changes** | `ledger`, `ownership`, `adapter`, `validate`, `distribution`, `status`, `reconcile`; node `source`, `kubernetes_source`, `SOURCE_KIND_MISMATCH`; native schema relaxation (O4); proto comments | `test_ledger`, `test_ownership`, `test_adapter`, `test_distribution`, `test_status`, `test_failure_modes`, node tests | K1a, K1b |
| **K1d: manifests, `kind` suite, runbook** | `deploy/kubernetes/base`, `Dockerfile.controller`, `tests/kubernetes/*`, workflows, `docs/runbooks/kubernetes.md`, the recorded evidence, plan and matrix updates | §18.4 scenarios | K1c |

After K1a nothing changes for users; after K1c a controller and a node can interoperate in tests; after K1d an operator can install the preview. K2 starts when K1c is merged (it needs the adapter and ledger), not when K1d is.

## 22. Risks

| # | Risk | Mitigation |
|---|---|---|
| R1 | The extraction in K1a is larger than expected because C3's rollout logic is interleaved with the stream loop | Time-box it; fallback is a copy in the controller with a documented follow-up; the control-plane suite is the safety net |
| R2 | A Python Kubernetes client we write has subtle watch bugs | Contract tests against a real API server in `kind` (§18.1); fallback to a maintained library behind `KubeApi` (V9) |
| R3 | Followers serving streams is more complex than leader-only | The hash rule is simple and tested; fallback in O7 |
| R4 | One ConfigMap ledger limits the set count and rewrites itself per generation | `max_sets` 200; measured in K1d; per-set ConfigMaps if it bites (O9) |
| R5 | HTTPS listeners cannot be programmed until key material reaches the data plane (`secrets` empty until E2) | K1 rejects them visibly; K3 must choose mounted Secrets or E2 before the preview can claim TLS; stated in the release feature matrix |
| R6 | A stolen per-pod certificate impersonates a live pod | Short lifetimes (O5), supersede visibility, mTLS CA scoped per cluster; a stronger bind (certificate to pod UID) is later work |
| R7 | The 60 s lease is tight for a hard node loss plus reconnect backoff | Measured in K1-3; `source_lease_seconds` is configurable; documented |
| R8 | A silent API stall keeps the source "healthy" up to the 65 s read deadline, longer than the lease | Probe every 5 s with a 15 s ceiling covers reachability; the residual is stated as a known limit |
| R9 | The relaxation of the native schema (O4) changes a V1 contract | One change with schema, compiler, tests, examples and console type drift check; owner decision |
| R10 | Gateway API v1.7.0 details (reasons, fields, validating policies) differ from what is assumed here | Pre-coding verification V1 to V4 before the plan is written |
| R11 | CI is blocked, so Linux and `kind` evidence is local | O10; evidence recorded with versions; no claim of green CI |
| R12 | Pod access for authorization exposes pod specs to the controller | Namespace-scoped, read-only, documented; static list is the alternative |
| R13 | Two installations or a hand-edited annotation defeats the class claim | Advisory by design (§7.3); data-plane layers 2 and 3 remain |
| R14 | Memory of informers in large clusters | Trimmed objects, caps, overflow fails closed; measured in K1-8 |

## 23. Decisions for the owner

Each has a recommendation that the rest of this spec already assumes.

| # | Decision | Options | Recommendation |
|---|---|---|---|
| O1 | Language of the controller | Python (reuses the only distributor that exists); Rust with kube-rs (needs a second distributor server and an ADR) | **Python** (§4.2) |
| O2 | How the controller reuses the distributor | Extract `python/distributor-core` (K1a); import the control-plane package; copy and diverge; share a node registry with the CP so the CP refuses a node id the controller uses | **Extract the core**; no registry sharing in K1 (§4.3, §7.5) |
| O3 | Wire identity of the Kubernetes source | New `kubernetes:<set_id>` with a bootstrap `source` field, capability and NACK code (small additive node change); or reuse `control-plane:<set_id>` and change nothing on the node | **New source kind**: ownership is checkable at the data plane (§7.3, §11.4) |
| O4 | An empty route table | Relax native `minItems` for `routes` and `backends` plus a `NO_ROUTES` warning; a Kubernetes-only schema and `CompileContext`; publish only when a route exists | **Relax the native schema** (§10.3) |
| O5 | Per-pod node identity | Per-pod certificate from a provisioner that templates the pod name (documented path) and one replica with one Secret for dev and `kind`; StatefulSet with per-ordinal Secrets; controller-issued certificates | **Per-pod provisioner path plus single-replica dev shape** (§11.2) |
| O6 | The source lease | 60 s via `max_stale_seconds`, kept alive by the sender sending only while healthy (no node change); or change the node so heartbeats do not count | **Sender-side rule, 60 s, configurable** (§11.3) |
| O7 | Who serves streams | Every replica serves, leader allocates; or leader-only with a leader label on its pod | **Every replica serves** (§8.2) |
| O8 | Default RBAC scope | Per-namespace Roles plus a small ClusterRole for classes; or one cluster-wide ClusterRole | **Per-namespace** (§14) |
| O9 | Ledger and identity of sets | One pre-created ConfigMap, stable derived set id, epoch seeded from the clock; or a custom resource; or one ConfigMap per set (needs `create`); or the Gateway UID as set id | **One ConfigMap, derived id, clock-seeded epoch** (§7.2, §8.3) |
| O10 | Test infrastructure and evidence | `kind` plus a fake API server, local runs as evidence while CI is blocked; or add envtest | **kind plus fake server**; local evidence is recorded as such (§18) |
| O11 | Status written in K1 | `GatewayClass` `Accepted` and Gateway `Accepted`/`Programmed`; or defer all status to K2 | **Write them** so an ownership conflict and an unsupported listener are visible in K1 (§12) |
| O12 | Packaging in K1 | Plain base manifests (Helm in K4); or Helm now | **Plain manifests** (§16) |
| O13 | Supported Kubernetes versions | A window (for example the three newest minor versions at plan time) verified in `kind`; or one pinned version | **A window of three minors, pinned in the workflow**, chosen when V5 is verified |
| O14 | Gateway deletion and re-creation | Stable id with epoch bump and 24 h ledger retention; or treat re-creation as a new set that needs node restarts | **Stable id and epoch bump** (§7.2, §8.3) |

## 24. Pre-coding verification

**Verified from local files while writing this spec** (commands: `ls`, `grep` and reading on `main` at d0163b6; nothing was executed):
- No `python/controller`, `deploy/kubernetes` or `tests/kubernetes` exist; the C2 distributor modules and their database imports; `Distributor(settings)`; `SetSnapshot.message()` hard-codes `control-plane:`.
- The node envelope accepts only the native payload format and `control-plane:<set_id>` source ids; `snapshot_id` and UUID rules; the digest rule.
- Any message resets staleness; the node does not enforce the 1800 floor; `managed_staleness` and the capability list in `serve.rs`.
- Native schema `minItems: 1` for `routes`, `backends`; `CompileContext` is an empty struct; no `runtime_ir.rs`; listener fields; the managed bootstrap has optional `cache`, `files`, `health`.
- `control.proto` messages and comments; migrations 0001 to 0003 and no source-owner column; `canonical_bytes`; `GatewaydRunner` limits; control-plane dependency pins (`httpx2`, `grpcio`, `protobuf`).
- Documents: plan K1 to K4, §1 dependency notes; PRD FR-20 to FR-25, FR-47, NFR-09, NFR-13; TD §13; acceptance rows; ADR-004, ADR-005, ADR-007; the example manifest's names; the graceful shutdown of 55 s plus 5 s; GitHub Actions blocked by billing as stated in earlier specs.

**Need network verification before the plan is written** (none of these was checked; the spec states what depends on each):

| # | Check | Depends on it |
|---|---|---|
| V1 | Gateway API **v1.7.0** standard channel: that it exists as pinned; the exact `GatewayClass`/`Gateway` fields, the condition types and reasons for `Accepted`, `Programmed` (and listener reasons `PortUnavailable`, `UnsupportedProtocol`), whether `status.supportedFeatures` is required on `GatewayClass`, which spec fields are new since v1.0 (`infrastructure`, `backendTLS`, `defaultScope`) and what the CRDs and any bundled validating policies require of installers | §10.1, §12 |
| V2 | Whether implementation-defined condition reasons (the custom `NotMapped`, `SourceUnhealthy`, `NoReadyNode`) are allowed and whether conformance checks them; the official reason for "Gateway names an unsupported or unmapped configuration" | §12 |
| V3 | Supported Kubernetes versions of Gateway API v1.7.0 and the version window for O13; deprecations in the `coordination.k8s.io/v1` Lease and watch semantics (bookmarks, watch-list streaming) in those versions | §8.4, §9.1, O13 |
| V4 | The standard-channel list of kinds in v1.7.0 (that `GRPCRoute` and `HTTPRoute` are `v1` standard) for the K2 boundary, and whether a Gateway can be `Accepted` with zero routes without further condition rules | §6 |
| V5 | Lease defaults commonly used for leader election (15 s, 10 s, 2 s) and `leaseTransitions` behavior | §8.4 |
| V6 | cert-manager's CSI driver: whether a per-pod certificate with `zaaf://node/<pod-name>` as a URI SAN can be produced (attribute names, pod variable templating), certificate lifetime, and key never stored in a Secret | O5, §11.2 |
| V7 | `kind` current stable version and node images for the version window, arm64 support, Docker requirement on the owner's machine and on Linux runners; how to stop and start the API server container in a `kind` node for K1-4 | §18.4 |
| V8 | Whether envtest binaries are usable from Python without Go, if the fallback is wanted | §18.1 |
| V9 | `kubernetes_asyncio` (or another asyncio client): pinned release, hash-pinnable wheels, watch bookmark and 410 behavior, memory per object; and `httpx2` streaming reads (`aiter_lines` or equivalent), TLS client config from a CA file, and per-request timeouts for a long watch | §4.5, R2 |
| V10 | Pod Security Standards "restricted" profile for the controller and data-plane pods; that `emptyDir` with `medium: Memory` plus `readOnlyRootFilesystem` is accepted with uid 10001 | §11.5, §14 |
| V11 | Whether the API server answers list and watch with `PartialObjectMetadata` for pods (a memory option) and whether `sendInitialEvents` watch-list is available in the version window | §9.2, optional optimization |
| V12 | `NetworkPolicy` behavior of the `kind` default CNI (it may not enforce policy); whether the policy tests need a different CNI | §14, §18.4 |

## 25. Out of scope and definition of done

**Out of scope for K1**, beyond §1: route translation and status of any kind below Gateway level; weighted backends and filters; `Service`, EndpointSlice, headless and `ExternalName` handling; `ReferenceGrant`; HTTPS listeners and any Secret handling; `Gateway.spec.addresses` and Service provisioning; a CA or enrollment in the controller; changes to the control plane or its console; HPA, PDB for the data plane, topology spread; Helm; multi-cluster or multi-controller coordination beyond the class claim; native policy CRDs; Ingress; any claim of Gateway API conformance or of NFR-09 compliance.

**K1 is done when K1a to K1d are each done and:**
- the plan's K1 checkboxes have passing tests with no skip for a missing dependency (deduplication, rate-limited retry, 410 relist, leader failover, ownership conflict; explicit DP Deployment and Service; adapter and distributor without a database; two replicas on a `kind` cluster);
- the control-plane suite passes unchanged after K1a;
- the `kind` scenarios of §18.4 pass locally, with the commands, versions, commit and raw results recorded under `docs/evidence/`, and the statement that GitHub Actions did not run them if that is the case;
- a controller running under exactly the shipped RBAC works, and `can-i` denies Secrets, Events, Namespaces and cross-namespace pod reads;
- the redaction canary finds no marker in any log line, metric, status or ledger value;
- a node of one source kind refuses the other kind's snapshots, in both directions;
- measured numbers are recorded, pass or fail, with hardware and versions: change-to-snapshot p95, leader recovery time, node lease margin on a hard node loss, controller memory with the synthetic load of K1-8;
- the documentation changes below are made and a whole-branch review is clean.

**Documentation changes made with K1 (in the plans, not by this spec):** `docs/IMPLEMENTATION_PLAN.md` K1 (file list, decomposition, checkbox evidence), `docs/PROJECT_STRUCTURE.md` (new packages, manifests, workflows), `docs/TECHNICAL_DESIGN.md` §13 (stable set id, live pod authorization, the sender-side lease, the ledger) and §4 (K1 emits native JSON), `docs/ACCEPTANCE_MATRIX.md` rows FR-20, FR-22, FR-23, FR-47, NFR-13 evidence, `docs/OPERATIONS.md` (managed node `source`, `kubernetes_source`, `SOURCE_KIND_MISMATCH`, the empty-table warning), `docs/runbooks/kubernetes.md` (new), `docs/runbooks/managed.md` (the staleness limit text mentions the Kubernetes source), `docs/adr/DECISIONS.md` (a new ADR for the controller's language, the shared distributor core, the ownership layers and the ledger; ADR-007 gains a pointer), `README.md` status table, `examples/kubernetes/README.md`, `docs/DOCUMENTATION_CHANGELOG.md`.
