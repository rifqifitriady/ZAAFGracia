# ZAAF Gracia — K1: Kubernetes controller foundation and source ownership

Date: 2026-12-24. Status: draft for owner review. Five owner decisions of 2026-12-24 are applied as decided: the controller language is Python, only the leader serves node streams, HTTPS listeners are in K1 and K1 is sequenced after E2, the new `kubernetes:<set_id>` source kind is accepted, and the empty route table is allowed for the Kubernetes source only. The other choices are collected in §23 as working choices, each with its consequence. Repository facts are listed in §2; facts about Gateway API v1.7.0 and Kubernetes are listed in §24 as items to check before the implementation plan is written.
Builds on: E2 (`2026-12-24-credentials-e2-design.md`: secret transport, slice E2a), C2 (`2026-12-14-distribution-c2-design.md`: mTLS stream, node enrollment, fencing), C3 (`2026-12-15-managed-rollout-c3-design.md`: staleness limit, disk cache, rollout), V1 (`crates/gateway-config`) and the console specs only where §7.6 says what a console shows. Sources: `docs/IMPLEMENTATION_PLAN.md` §1 and §5 (K1–K4), §11; `docs/PRD.md` FR-20 to FR-25, FR-47, NFR-07, NFR-08, NFR-09, NFR-13; `docs/TECHNICAL_DESIGN.md` §4, §11 and §13; `docs/ACCEPTANCE_MATRIX.md`; `docs/adr/DECISIONS.md` ADR-001, ADR-004, ADR-005, ADR-007; `docs/REVERSE_PROXY_INGRESS.md` §3 and §4; `docs/OPERATIONS.md`; `docs/runbooks/managed.md`; `contracts/proto/gateway/control/v1/control.proto`; `contracts/config/{native-v1alpha1,managed-bootstrap-v1alpha1}.schema.json`; the code on `main` at d0163b6 (`crates/gateway-config`, `crates/gateway-distribution`, `apps/gatewayd/src/{managed,serve}.rs`, `python/control-plane/src/gateway_control/{distributor,validate,plan,store}`).
Scope: K1 puts a controller in a cluster that watches `GatewayClass` and `Gateway`, owns exactly one deployment set per Gateway, publishes that set's configuration to pre-provisioned data-plane pods through the C2 distribution protocol, and shows, with tests, that it does so with bounded memory, a single serving writer, truthful status and a source that cannot be written from two places. HTTP and HTTPS listeners are supported; the certificate of an HTTPS listener comes from a named Kubernetes Secret and travels to the data plane through the secret transport of E2 (§1.2). It translates no routes (K2), enforces no cross-namespace permissions (K3) and claims no conformance (K4). Four items that the plan lists under K2 or K3 are pulled into K1 because K1 cannot be tested or trusted without them (§1.1).

## 1. Purpose and scope

**Goals.**
1. A controller process that reconciles `GatewayClass` and `Gateway` for its `controllerName` and for nothing else, and never touches an object of another controller.
2. **Source ownership** as a first-class, enforced rule: a deployment set has exactly one owner (file, managed control plane, Kubernetes-native), the owner is recorded where it is enforced, a second claimant is refused with a visible reason, and no code path lets two owners publish to the same set (ADR-004, FR-23).
3. Snapshot distribution to data-plane pods with the **same protocol, fencing and node code** as managed mode, reusing the C2 distributor logic and the V1 compiler, with no PostgreSQL (FR-23, plan §1).
4. Lease-based leader election, bounded informers, a keyed rate-limited queue, an idempotent reconcile loop, list/watch recovery (410), and a failure behavior that is fail-closed and written down (FR-47, NFR-13).
5. Least-privilege RBAC, namespace scoping by configuration, and Secret access limited to the TLS Secrets the operator names for a set (§10.6, §14).
6. Pre-provisioned data-plane and controller manifests as plain Kubernetes YAML (ADR-007).
7. Tests that need no cloud account: unit tests, a fake API server, and a `kind` cluster on a Linux runner.
8. HTTPS listeners whose certificate and private key come from a Kubernetes Secret, delivered to the data plane over the existing mTLS stream as the secret bundle of E2a and held in node memory only (§10.6).

### 1.1 Moved forward from K2 and K3

| Item | Plan home | Why it is in K1 |
|---|---|---|
| The source lease (60 s) and its partition test | K3, fourth checkbox | The lease is how a Kubernetes-native node fails closed; the controller cannot be accepted without it (FR-23, T8). K3 keeps the revocation timing and NFR-09 measurement. |
| `Gateway` and `GatewayClass` status at set level (`Accepted`, `Programmed`) | K2, `status.py` and third checkbox | An ownership conflict or an unsupported listener must be visible somewhere, and `Programmed` after ACK is the only honest way to say the data plane has the configuration. K2 keeps listener, route and `ResolvedRefs` status. |
| The shared distributor core and the node `source` field | not in the plan | "Reuse the C2 distributor library" needs both (§4.3, §11.4). |
| Reading the TLS `Secret` that a listener names, for same-namespace references the operator allows | K3 ("TLS Secret watch") | HTTPS listeners are in K1 by owner decision (O13); without the Secret there is no certificate to send. K3 keeps cross-namespace references (`ReferenceGrant`), watching Secrets beyond the named ones, and deletion and revocation semantics. |

The plan edits that follow are listed in §25. The traceability rows are in §19.

### 1.2 Sequence relative to E2, and what K1 needs from it

K1 is sequenced **after E2** (owner decision O13). The reason is that HTTPS listeners need key material on the data plane, and `main` has no path for it: `envelope::verify` NACKs any non-empty `Snapshot.secrets` with `SECRETS_UNSUPPORTED` (`crates/gateway-distribution/src/envelope.rs`). E2 designs that path (`2026-12-24-credentials-e2-design.md`, §9 and §18). K1 needs the following from the first slice, **E2a**, and from nothing else in E2:

| K1 needs | E2a provides (as specified) | Used in |
|---|---|---|
| A wire carrier for secret bytes | `Snapshot.secrets` (`SecretMaterial`), sent only to nodes that list `secret_bundle` in `Hello`, and only the secrets the document references | §10.6, §11.1 |
| Node-side validation and memory-only handling | the `envelope::verify` bundle checks with NACK codes `SECRET_INVALID`, `SECRET_TOO_LARGE`, `SECRET_DIGEST_MISMATCH`, `SECRET_MISSING`, `SECRET_UNREFERENCED`, `SECRET_REUSED`; a `Secret` type with no `Debug`/`Serialize`, zeroized on drop; secrets never written to the disk cache | §10.6, §17 T14 |
| A way to name key material in a listener | `tls.certificate_ref` and `tls.private_key_ref` (exactly one of the file form and the reference form) | §10.2 |
| Rotation without a restart, or a stated fallback | the certificate cell served through `certificate_callback`; if that proves unusable, a listener TLS change stays `RESTART_REQUIRED` and rotation is a rolling restart (E2 §9.5) | §10.6, §18.4 |
| The capability name | `secret_bundle`, added to the node's capability list and to `required_capabilities` of a document that references a secret | §10.5 |

E2b (credential sets), E2c (introspection) and E2d (client certificates) are not needed: a Kubernetes-native source has no credential sets (E2 §17). Three consequences:

1. **The source of the bytes is K1's.** E2a fills `Snapshot.secrets` from the control-plane database (`secrets`, `secret_versions`, `revision_secrets`). A Kubernetes-native deployment has no such database, so K1's adapter reads the named Kubernetes Secrets and supplies the same `SecretMaterial` through the `SnapshotSource` interface of §4.3. E2 §9.5 leaves this choice to K1 and notes that a rule of no Secret reads in K1 would have forced mounted files; K1 does not adopt that rule (D11, O17), and E2's §9.5 sentence is updated when K1 is implemented (§25).
2. **K1a extracts the distributor after E2a has landed**, so the core carries the secret fill path as one of its interfaces instead of being extracted twice. K1b (the controller skeleton) does not touch secrets and may proceed in parallel with E2a; K1c (adapter, Secrets, HTTPS) and K1d (tests) need E2a merged.
3. **What E2's rotation outcome changes.** With the certificate callback, a Secret rotation reaches a running listener without a restart; without it, K1 reports `Programmed=False/Pending` with "restart required" after a rotation (the same path as any listener change, §10.2) and the runbook says to restart the data plane. K1's tests run against whichever E2a ships (§18.4, V18).

A node that is restarted while the controller is down cannot activate a cached revision that has HTTPS listeners: secrets are never cached (E2 §9.4), so it waits for the stream like a cold start (§13).

**Not in K1 (the table says where it goes).**

| Item | Where |
|---|---|
| `HTTPRoute`/`GRPCRoute` translation, attachment, route precedence, `ReferenceGrant`, route and listener status (`attachedRoutes`, `ResolvedRefs`), runtime IR `gateway.runtime/v1alpha1+json`, error and redirect actions | K2 |
| `ReferenceGrant`, cross-namespace certificate references, `allowedRoutes` namespace selectors, namespace watch, Secret watches beyond the TLS Secrets the operator names, deletion and revocation semantics for Secrets and routes, revocation timing (NFR-09 measurement) | K3 |
| Conformance profile, Helm chart, address provisioning (`LoadBalancer`), `Service`/EndpointSlice discovery | K4 |
| `Ingress`/`IngressClass` | R3 |
| HPA, PodDisruptionBudget tuning of the data plane, topology spread, autoscaling (FR-48) | E9 |
| `TLS` passthrough, `TCP` and `UDP` listeners, `client_auth` and client-certificate identity | R6, E2d |
| A certificate authority in the controller, bootstrap tokens, automatic node enrollment | not scheduled (§11.2) |
| Any change to what the managed control plane does | none (§7.5) |
| Console screens | U4 (K1 defines only the data it will read, §7.6) |
| Policy CRDs and `ExtensionRef` (FR-85) | K2/K3 |

## 2. What exists today (checked against `main`)

| Fact | Where | Consequence for K1 |
|---|---|---|
| There is no `python/controller`, no `deploy/kubernetes`, no `tests/kubernetes` and no controller workflow. `PROJECT_STRUCTURE.md` lists `python/controller/README.md` only. | `ls python deploy tests .github/workflows` | K1 creates all of them. |
| The C2 distributor is part of the control-plane package: `gateway_control.distributor.{server,sessions,plan_cache,outbox_consumer,identity,status,capabilities,health,rollout_monitor}`. `Distributor.__init__` takes `Settings` and opens a PostgreSQL pool; `Distributor.start` runs `status_store.disconnect_all` and `rollouts_store.reset_gates` against the database; the sessions code imports `SetPlan`/`SetSnapshot` from `plan_cache`, which reads `revisions`, `set_epochs` and `rollouts`. It is not a library today. | `distributor/server.py`, `plan_cache.py` | "Reuse the C2 distributor library" needs an extraction first (§4.3). |
| The node accepts only `payload_format == "gateway.example.org/v1alpha1+json"` and only `source_id == "control-plane:<deployment_set_id>"`; the disk-cache load path re-verifies through the same function. | `crates/gateway-distribution/src/{envelope,cache}.rs` | A Kubernetes source needs a node change or must pretend to be the control plane (§11.4, O3). |
| `envelope::verify` returns `SECRETS_UNSUPPORTED` for any non-empty `Snapshot.secrets`; the node has no secret type, no `secret_bundle` capability and no `certificate_ref`; the disk cache stores no secrets. E2a (specified, not built) adds them. | `crates/gateway-distribution/src/envelope.rs`, E2 spec §9 | HTTPS listeners in K1 wait for E2a (§1.2). |
| `control.proto` reserves `gateway.runtime/v1alpha1+json` "for the runtime IR (K1)". No `runtime_ir.rs` exists in `gateway-config`; the plan puts it in K2. | `control.proto`, `crates/gateway-config/src` | K1 sends native JSON. The comment is corrected in a comment-only change (§11.4). |
| Any message on an answered stream, a heartbeat included, resets the staleness clock. | `crates/gateway-distribution/src/client.rs` ("any message on an answered stream is contact"); `docs/runbooks/managed.md`, staleness limit | TD §13 says a data-plane heartbeat must not extend the source lease; the node does not behave that way (§11.3, C-3). |
| `max_stale_seconds` has a floor of 1800 in the control plane (`set_policies` CHECK in migration `0003_rollout.sql`, `set_policy.py`, C3 spec §8); the node enforces no floor (`envelope.rs` copies the value; `staleness.rs` uses any non-zero limit). The limit and `required_capabilities` sit outside `payload_sha256`. | `0003_rollout.sql`, `set_policy.py`, `staleness.rs`, `control.proto` | A 60 s source lease works on the node without a node change (O6); a lease change is shipped as a new generation (§10.5). |
| Native `routes` and `backends` need at least one entry: `minItems: 1` in the schema and `c.min_items("/spec/backends"\|"/spec/routes", …, 1)` in `structure.rs`, which `parse.rs` calls without any context. `CompileContext` is an empty struct whose comment says "managed and Kubernetes contexts come later". | `native-v1alpha1.schema.json`, `structure.rs`, `parse.rs`, `compile.rs` | A Gateway with no routes cannot be expressed today (§10.3, O4). |
| Any change to listener count, id, address, protocol, `http2` or listener TLS paths is `RESTART_REQUIRED` on a managed node; a managed node binds listeners only from the snapshot it has at process start. | `crates/gateway-runtime/src/restart.rs`, C2 spec §3.5 | Every change of a Gateway's listener list is restart-required (§10.2). |
| A node holds one stream per node id; a newer accepted stream for the same id ends the older with `ABORTED superseded`. Registration is per node id in `node_identities`. | C2 spec §5.2, `sessions.py`, `store/node_identities.py` | Pods that share an identity fight; pods need distinct, stable ids (§11.2, O5). |
| The node id regex is `^[a-z0-9][a-z0-9-]{0,62}$`; a certificate carries exactly one `zaaf://node/<id>` URI SAN. | C2 spec §3.2, `identity.py` | A StatefulSet pod name can be a node id; a Deployment pod name cannot be relied on (random suffix, replaced by a surge pod). |
| Source ownership is nowhere stored in the control plane: no `source_owner` column, no `source_id` in the schema. The only owner marks are the node's start mode (`--config` xor `--managed`) and `Revision.source_id` fencing (`SOURCE_CHANGED`). | `migrations/0001..0003`, `fence.rs`, `cli.rs` | §7 makes ownership explicit and enforceable without touching the database. |
| Validation of a document is the real `gatewayd check`, run as a bounded subprocess by `GatewaydRunner` (a copy per service by project convention). | `python/control-plane/src/gateway_control/validate.py` | The controller validates the same way (§4.4). |
| `gatewayd serve --managed` readiness: `GET /health/ready` is 503 `no_snapshot` until the first snapshot serves; no listener is bound before that; the bootstrap has optional `health.address`, `cache.directory` and `files`, and `additionalProperties: false`. | `docs/OPERATIONS.md`, `managed-bootstrap-v1alpha1.schema.json` | Data-plane pods get a readiness probe on `health.address`; cache directory is an `emptyDir`; an older `gatewayd` rejects a bootstrap with `source` (§11.4). |
| SIGTERM drain is 55 s plus up to 5 s; a Kubernetes default `terminationGracePeriodSeconds` of 30 s would send SIGKILL first. | `README.md`, `deploy/Dockerfile.gatewayd` | Data-plane pods set `terminationGracePeriodSeconds: 75`. |
| The example manifest uses `gateway.networking.k8s.io/v1`, `controllerName: gateway.example.org/controller`, class `rust-gateway`, namespace `gateway-system`. | `examples/kubernetes/gateway-api-demo.json` | K1 keeps these names as defaults. |
| Hosted CI exists for the other components (`.github/workflows/{rust,control-plane,plugin-server,local-console,managed-console,web,package,release,nightly}.yml`); `rust.yml` runs a matrix with `ubuntu-24.04-arm`. | `.github/workflows` | K1 adds `controller.yml` and `kubernetes.yml` and expects them to run (§18.5). |

## 3. Decisions taken in this spec

| # | Decision | Section |
|---|---|---|
| D1 | The controller is a Python process (`python/controller`, package `gateway_controller`), Python 3.12 or newer like the control plane. Owner decision. | §4 |
| D2 | The C2 session and protocol logic moves into a shared, database-free package `python/distributor-core` (`gateway_distributor`). The control plane depends on it with unchanged behavior; the controller depends on it too. | §4.3 |
| D3 | The Kubernetes API client is a small in-house asynchronous REST client over the HTTP library the control plane already pins. | §4.5 |
| D4 | One Gateway is one deployment set. The set id is a UUID derived from `(cluster_id, namespace, name)`, not the Gateway UID; the UID is recorded for diagnosis. | §7.2 |
| D5 | K1 publishes native JSON (`gateway.example.org/v1alpha1+json`) built from Gateway listeners only; routes are K2. | §10 |
| D6 | Ownership is enforced at four layers: node start mode, node bootstrap and envelope check, distributor authorization, and a class-level claim in the cluster. The control-plane database is not involved. | §7 |
| D7 | Generations are allocated by compare-and-swap in a pre-created ConfigMap (the ledger), by the leader only, before any snapshot is sent. | §8.3 |
| D8 | Only the leader serves streams; standby replicas keep warm informers and refuse `Hello` with `UNAVAILABLE not_leader`. ACK state and status therefore live in one process. A leader that is shut down gracefully releases the Lease. Owner decision. | §8.2, §8.4 |
| D9 | The source lease is `max_stale_seconds = 60` (configurable), kept alive by the controller sending messages only while its source is healthy. No node change for the lease. | §11.3 |
| D10 | K1 writes `GatewayClass` `Accepted` and `Gateway` `Accepted`/`Programmed` at set level; listener and route status are K2. | §12 |
| D11 | K1 reads only the `Secret` objects the operator names for a set (TLS certificates of that set's HTTPS listeners), by name, in the Gateway's own namespace; the values stay in memory and are never logged, stored in the ledger or reported. The controller's own TLS and CA material reach it as mounted files. | §10.6, §14 |
| D12 | K1 ships plain manifests under `deploy/kubernetes/base`; Helm is K4. | §16 |
| D13 | The data plane in K1 is a StatefulSet (stable pod names, no surge pod sharing an identity). | §11.5 |
| D14 | K1 is sequenced after E2; HTTPS listeners are supported through the secret transport of E2a, and K1's adapter is the source of the secret bytes. Owner decision. | §1.2, §10.6 |
| D15 | A new `kubernetes:<set_id>` source kind (bootstrap `source`, capability `kubernetes_source`, NACK `SOURCE_KIND_MISMATCH`) and an empty route table allowed for the Kubernetes source only. Owner decisions. | §7.3, §10.3 |

## 4. Language and runtime of the controller

### 4.1 What the controller must reuse

Two things are fixed by the plan and TD §13: the **distributor** (stream, fencing inputs, retry rules, write deadlines, status) and the **compiler/validator** (V1, Rust, the authority for what a node accepts). Today the first is Python (`gateway_control.distributor`, grpc.aio) and the second is Rust, reachable from Python only through the `gatewayd` binary (`gatewayd check`) or from Rust directly as the `gateway-config` crate.

### 4.2 Python or Rust

| Criterion | Python (decided) | Rust with kube-rs |
|---|---|---|
| Reuse of the C2 distributor | Direct, after the extraction of §4.3. The session logic (`sessions.py`, the `_connect`/`_run` loop of `server.py`) is about 800 lines with the timeouts, supersede, temporary-NACK retry and write-deadline rules already tested against a real node. | None: nothing in Rust serves the `Connect` stream. The server side would be written a second time in tonic, with the retry, supersede, heartbeat and registry-recheck rules reimplemented and kept equal to the Python one the control plane keeps running. Two distributors diverge. |
| Reuse of the V1 compiler | Through `gatewayd check`, exactly as the control plane does (bounded subprocess, JSON result). | Direct crate call (`parse_config`, `compile_config`), no process. |
| Plan and docs | PRD matrix row "Gateway API controller Python", TD §13 "Controller Python", ADR-001 "controller and Python plugin are separate processes", plan K1 files are `python/controller/...`. | Contradicts all four; needs an ADR. |
| Kubernetes client maturity | We write the few verbs we need (§4.5); kube-rs is mature, with informers, `Controller` runtime, leader election crates. | Better: reflectors, finalizers and reconcilers come from the library. |
| Memory and latency | Adequate for the preview scale; bounded by the caps of §9.3. | Smaller and faster; not needed at this scale. |
| Release surface | One more Python service with a pinned lockfile, like three that exist (control plane, plugin server, consoles). | A second Rust binary and a tonic server in the workspace. |
| Tests | pytest with a fake API server and a real `gatewayd` node, the style of `python/control-plane/tests`. | Rust integration tests; fake API server in Rust. |

**Decision (owner, 2026-12-24): Python.** The decisive point is that the only distributor that exists is Python and its behavior is the contract the Rust node was built and tested against. The cost is calling `gatewayd check` as a process and writing a small Kubernetes client; both have precedent in the repository. The controller image and the data-plane image must be built from the same commit, so that the validator and the nodes are the same build. Rust would have cost a second distributor server and an ADR (O1).

### 4.3 Extracting the distributor core (prerequisite, K1a)

The controller must not import the control-plane package: it drags `psycopg`, `fastapi`, `PyJWT` and the migration runner into a pod that has no database, and ties the controller release to the control plane's. The reusable parts are separated from the database parts as follows (names are proposals; the plan fixes them):

| New package `gateway_distributor` (`python/distributor-core`) | Stays in `gateway_control` |
|---|---|
| `identity` (`PeerIdentity`, `peer_identity`, `node_id_of`), generated `control_pb2*`, `sessions` (`Session`, `SessionRegistry`, constants, `missing_for`), the stream loop of `server.py` (`_connect`, `_run`, `_offer`, `_result`, write deadline, supersede, server options), `health` | `outbox_consumer`, `plan_cache` loaders, `rollout_monitor`, `status` (database writes), `store/*`, the host's `start`/`stop` work (`status_store.disconnect_all`, `rollouts_store.reset_gates`), Admin API, migrations |

The core talks to its host through four small interfaces, each with a trivial in-memory test double, plus start/stop hooks that stay with the host:
- `SnapshotSource.current(set_id)`: the set's view now, a `SetView` whose `desired(node_id)` is the snapshot that node should run (replaces `SetPlan.desired`). A snapshot carries the sealed pins of the secrets its revision uses, never values. Change notification runs the other way round from a subscription: the host pushes a set's new view into `SessionRegistry.offer(view)` and calls `retract(set_id, current)` when a pass replaced or dropped it, and the core asks `current` only when a stream opens, which keeps rollout logic out of the stream loop;
- `NodeRegistry.registered_set(node_id)` (the name the control plane already uses; replaces the `node_identities` lookup). A registry change reaches the core through `close_unregistered(streams, registered)`, which the host calls with the answer of its own re-check;
- `StatusSink`: `accepted` (False refuses a stream whose node was removed or moved), `sent`, `compatibility`, `held`, `result`, `closed` (replaces `StatusWriter`);
- `SourceGate`: `healthy()` and `serving()`, consulted as soon as the stream's identity is known, before the registry is asked, and on every heartbeat tick (new; always true in the control plane);
- `SecretProvider` (optional fifth interface): `open_value(set_id, pin)` and `revoked(snapshot)`. A value is opened only while a message is built. The control plane's provider opens sealed values with its key-encryption key and reads revocations from the database; the controller's hands out the values it holds (§10.6).

The core also gains one option, used only by the controller: a `Heartbeat` is sent immediately after `Hello` is accepted, not after the first 10 s (§11.3). `SetSnapshot.source_prefix` (`control-plane` by default, `kubernetes` for the controller) names the source in `Revision.source_id`; `PAYLOAD_FORMAT` stays one constant.

K1a starts after E2a has merged, so that the secret fill path of E2a is extracted once (§1.2). Rules for the extraction: the control-plane test suite (`python/control-plane/tests`) passes unchanged except imports; `control.proto` generated code has one copy in `gateway_distributor`, regenerated by one script, so `python/control-plane/scripts/gen_proto.sh` and the "Generated Python proto code is current" step of `.github/workflows/control-plane.yml` are edited in K1a. The control plane installs its third-party packages from a hash-locked `requirements.lock` and itself with `pip install --no-deps -e .`; a sibling package needs its own install step (`pip install --no-deps -e ../distributor-core`) in that workflow, in `controller.yml` and wherever the control plane is packaged, and `python/distributor-core/**` is added to the path filters of `control-plane.yml` (§18.5). If the extraction turns out larger than a refactor (the C3 rollout code is interleaved with the stream loop), the fallback is copying `sessions`/`server` into the controller package and extracting later. That fallback means two distributors, which is the reason for choosing Python in the first place, so the owner confirms it before it is used (R1, O2).

### 4.4 Validation through the V1 compiler

The controller builds a native document (§10), serialises it with the C1 canonical rule (sorted keys, compact separators, `ensure_ascii=False`, no NaN: `store/drafts.py` `canonical_bytes`), and runs `gatewayd check` on it with the Kubernetes source context (§10.3) before it allocates a generation. A document that fails `check` is never published: the previous generation stays and the Gateway status says why (§12). The runner is a bounded subprocess like `GatewaydRunner` (private 0700 temp dir, argv list, no shell, closed stdin, environment `PATH` and `LC_ALL=C`, 5 s timeout, 1 MiB output cap, at most 4 concurrent checks). The controller image therefore contains the `gatewayd` binary (the same file the data-plane image contains); the version is logged and reported in `gateway_controller_info`. The container memory budget (§9.3) includes these child processes.

### 4.5 Kubernetes client

**Working choice (D3): write a thin client** (`kube.py`, about 400 lines) on `httpx2`, which `python/control-plane` and `python/managed-console` already pin and review. It does in-cluster configuration (service account token file re-read at least every 60 s because bound tokens rotate; CA from `ca.crt`; API host from `KUBERNETES_SERVICE_HOST`/`PORT`), list with `limit` and `continue`, watch as a chunked JSON-lines stream with `allowWatchBookmarks`, `resourceVersion` and `timeoutSeconds`, get, JSON merge patch (with a `resourceVersion` precondition where §7.3 and §8.3 need one), update with `resourceVersion` precondition, and status subresource patch. Gateway API objects are untyped dictionaries in any Python client, so a generated client buys nothing for them. The official `kubernetes` package and the community asyncio port add a large generated tree to the lockfile, hold full typed objects (worse for the memory bound of §9.3) and, for the synchronous one, need threads inside an asyncio server. If the owner prefers a maintained library, `kubernetes_asyncio` is the candidate to evaluate (V9); the rest of this spec does not depend on the choice because the client is behind the interface `KubeApi` used by `watch.py`, `leader.py`, `ledger.py` and `status.py`.

### 4.6 Process and container

One asyncio process, `gateway-controller run --config FILE`; subcommands `check` (validate config and files, no network), `fence --set NAME [--epoch N]` and `takeover --class NAME` (operator actions, §7.4 and §8.3; they use the operator's kubeconfig, need the rights listed in §14, and write an audit log line with the operator identity the API reports). Image `deploy/Dockerfile.controller` (named in `PROJECT_STRUCTURE.md`): non-root uid, read-only root filesystem, `gatewayd` binary copied in like `deploy/Dockerfile.gatewayd`, base image pinned by digest, `requirements.lock` installed with `--require-hashes`. Python `>=3.12` in `pyproject.toml`, as the control plane (TD §2 says the baseline is 3.13; the repository's own services use `>=3.12`, see C-9).

## 5. Architecture and layout

```text
                 Kubernetes API server
                 |  list/watch GatewayClass, Gateway, Pod metadata
                 |  patch status; CAS on the ledger ConfigMap; Lease
        +--------v---------+                       +------------------------------+
        |  controller pods |  (2 replicas;         |  data-plane pods (StatefulSet) |
        |  informers (all) |   only the leader     |  gatewayd serve --managed       |
        |  leader: queue,  |   serves streams)     |  bootstrap.json (source:        |
        |  ledger, status, |  mTLS gRPC Connect    |   "kubernetes")                 |
        |  adapter + check |<----------------------|  per-pod identity cert          |
        |  distributor core|  Snapshot / ApplyResult  /health/ready for the kubelet   |
        +------------------+---------------------->+------------------------------+
```

**Python** (`python/controller`): `src/gateway_controller/{main,settings,kube,watch,queue,leader,ledger,ownership,reconcile,adapter,validate,distribution,status,health,metrics,logs}.py`. `main` wires everything; `settings` reads the config file; `kube` is §4.5; `watch` holds informers (§9); `queue` is the keyed queue; `leader` the Lease; `ledger` the ConfigMap CAS (§8.3); `ownership` the class claim and node authorization (§7, §11.2); `reconcile` the loop (§9.5); `adapter` Gateway to native document (§10); `validate` the `gatewayd check` runner; `distribution` the controller's implementations of the interfaces of §4.3; `status` condition writing (§12); `tls_secrets` reads the named Secrets (§10.6); `health`/`metrics`/`logs` as in C2. The plan's file list (`main, watch, queue, leader, distribution`) is a subset; `translate`, `permissions` and the route part of `status` arrive in K2/K3. Tests: `python/controller/tests/{test_watch_queue,test_leader,test_ledger,test_ownership,test_adapter,test_distribution,test_status,test_tls_secrets,test_failure_modes}.py` and `fake_kube.py`.

**Shared**: `python/distributor-core` (§4.3). **Rust**: small changes in `crates/gateway-distribution`, `crates/gateway-config` and `apps/gatewayd` (§10.3, §11.4). **Contracts**: `contracts/config/managed-bootstrap-v1alpha1.schema.json` (optional `source`), `control.proto` (comments only; the secret fields are E2a's), `contracts/config/controller-v1alpha1.schema.json` (new, the controller's config). **Deploy**: `deploy/Dockerfile.controller`, `deploy/kubernetes/base/{kustomization,namespace,controller,rbac,deployment,service,networkpolicy}.yaml` (`deployment.yaml` holds the data-plane StatefulSet; the file name is the plan's). **Tests**: `tests/kubernetes/{test_k1_lifecycle,test_k1_failover,test_k1_partition,test_k1_ownership,test_k1_rbac,test_k1_https}.py`. **CI**: `.github/workflows/controller.yml` (unit and fake API server) and `.github/workflows/kubernetes.yml` (`kind` jobs; the file name K4 lists).

## 6. Kubernetes API surface in K1

Gateway API **v1.7.0, standard channel** is the baseline (TD §2, `REFERENCES.md`); group `gateway.networking.k8s.io`, version `v1`. K1 touches only the resources below. Anything else is K2/K3 and is not watched.

| Resource | Verbs | Why | Watched |
|---|---|---|---|
| `gatewayclasses` (cluster) | get, list, watch | Find classes whose `spec.controllerName` equals ours | yes, all classes, filtered client-side |
| `gatewayclasses` named in config | patch (metadata annotation) | Class-level ownership claim (§7.3) | no |
| `gatewayclasses/status` named in config | patch | `Accepted` condition | no |
| `gateways` in `watch_namespaces` | get, list, watch | The unit of ownership | yes (only own-class objects are kept, §9.2) |
| `gateways/status` in `watch_namespaces` | patch | `Accepted`, `Programmed` at set level, including for Gateways of our class that no `sets[]` entry maps (§12) | no |
| `pods` in each data-plane namespace | get, list, watch (metadata only requested) | Authorize a node id as a live data-plane pod (§11.2) | yes, label-selected |
| `secrets` named in a set's `tls_secrets`, in the Gateway's namespace | get (and list, watch with a `metadata.name` field selector if V17 allows it) | Certificate and key of an HTTPS listener (§10.6) | one object per name, values in memory only |
| `leases` (`coordination.k8s.io/v1`), one name, controller namespace | get, update, patch | Leader election; also the API reachability probe of §11.3 | each replica reads it |
| `configmaps`, one name, controller namespace | get, update, patch | Ledger (§8.3) | read on acquiring leadership and on CAS conflict |

Not requested in K1: any `secrets` other than the named ones above, `events`, `namespaces`, `nodes`, `services`, `endpointslices`, `httproutes`, `grpcroutes`, `referencegrants`, CRDs of our own. `GatewayClass.spec.parametersRef` is not used: configuration is the controller's file (TD §13: the Gateway to set mapping is operator-owned and a route developer cannot change it). A Gateway of our class that no `sets[]` entry maps gets `Accepted=False` and no data plane (§12). `Gateway.spec.addresses` is rejected as unsupported (the service address is the operator's, ADR-007). Listener protocols other than `HTTP` and `HTTPS` are rejected in K1 (§10.1).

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

One Gateway is one set (TD §13: "satu deployment set per Gateway"). `set_id` is a UUIDv5 over the string `zaaf-gracia/kubernetes/<cluster_id>/<namespace>/<name>` in a fixed namespace UUID that the code defines; `cluster_id` is a string in the controller config (so the controller needs no access to `kube-system`). The node requires a UUID (`envelope.rs` `is_uuid`), which a Kubernetes UID also is, but TD's "Gateway UID" choice has a cost: deleting and re-creating a Gateway (routine in GitOps) changes the UID and so the `source_id`, and every node would NACK `SOURCE_CHANGED` until restarted. A stable derived id avoids that. The Gateway UID is kept in the ledger entry for diagnosis only. A re-created Gateway within the ledger retention window (§8.3) continues the same epoch and generation history, because the ledger already guarantees monotonic generations; nothing needs to bump the epoch. Working choice O10.

### 7.3 Where ownership is recorded and enforced

Ownership is checked at four layers; each alone blocks a second owner on its own path, and a test per layer proves it (§18.4).

| Layer | Record | Enforcement | Refusal the operator sees |
|---|---|---|---|
| 1. Node start | `serve --config` xor `serve --managed` (exists, C2 §3.1) | exit 2 if both or neither | process exit and journal |
| 2. Node bootstrap and envelope | new optional `/source` in the bootstrap: `"control-plane"` (default) or `"kubernetes"`; new capability `kubernetes_source` | the node accepts only snapshots whose `source_id` prefix equals its configured source, on the stream and on the cache load path; otherwise NACK `SOURCE_KIND_MISMATCH` (new code, pointer `/revision/source_id`) and nothing is applied | NACK in the distributor log and in Gateway status; node `last_apply` shows the code |
| 3. Distributor authorization | the controller accepts only node ids that are live data-plane pods of a set it owns (§11.2); the control plane's `node_identities` registry accepts only ids an admin registered | an unauthorized id gets `PERMISSION_DENIED node_not_registered` | stream refused, `stream_refused` log |
| 4. Class claim | annotation `gateway.example.org/installation: <controller-namespace>/<lease-name>` on each `GatewayClass` the controller serves | a controller that finds a class claimed by another installation does not serve it: `/health/ready` 503 `class_claimed`, metric `gateway_controller_ownership_conflicts_total`, log `class_claimed`; no status write, no stream | readiness, metric, log; the class keeps its current owner's status untouched |

Layers 1 and 2 live on the data plane and make a Kubernetes-owned node structurally unable to take configuration from a control plane (and a managed node from a controller), even when an operator points a bootstrap at the wrong endpoint or registers the same node id in two registries. Layer 3 keeps unknown or stale pods out. Layer 4 handles the one case no data-plane check sees: two controller installations with the same `controllerName` in one cluster, both writing status and both publishing to different node populations.

**How the claim is written.** The leader reads the class; if the annotation is absent it patches it with `metadata.resourceVersion` in the merge patch (a precondition: a concurrent writer gets 409), then re-reads and serves only if the stored value is its own. Two installations starting together therefore cannot both win. A claim by an installation that no longer exists is not detected: serving stays blocked until `gateway-controller takeover --class NAME` replaces the annotation (a manual step, in the runbook). The installation identity is `<controller-namespace>/<lease-name>`, so renaming either is a new installation and needs a takeover too. The claim is advisory against a hostile cluster admin (anyone who can patch the class can change it) and decisive against configuration mistakes, which is its purpose. The `patch` right on the named classes covers the whole object, `spec` included (RBAC cannot grant an annotation only); T3 lists it.

### 7.4 Conflict cases, takeover and fence

| # | Case | Result |
|---|---|---|
| S1 | Two `sets[]` entries map the same Gateway, two Gateways derive the same `set_id`, or two sets have overlapping node authorization. A node id is global to the distributor (a second stream for one id supersedes the first, whatever its namespace), so the check is **global across all namespaces**: node ids are always `<statefulset name>-<ordinal>` (no custom pattern in K1), the final `-<digits>` is unambiguous, and two sets overlap exactly when their StatefulSet names are equal, even if their namespaces differ | `gateway-controller check` and `run` exit 2 `CONFIG_INVALID` naming both entries |
| S2 | A second controller installation with our `controllerName` starts | Layer 4: it sets `class_claimed`, not ready, serves nothing; the first installation is unaffected |
| S3 | A Gateway's `spec.gatewayClassName` is changed to another controller's class, or the Gateway is deleted | The set is retired: streams close with `PERMISSION_DENIED node_not_registered`, nodes go stale after 60 s (§11.3) and answer 503 while their pods keep running (fail closed; owner-visible, O16); the ledger entry is kept for the retention window (§8.3) |
| S4 | A node bootstrap says `source: "kubernetes"` but points at a managed distributor, or the reverse | Layer 2: NACK `SOURCE_KIND_MISMATCH`; the node keeps what it ran (or serves nothing if it had nothing) |
| S5 | A control-plane admin registers the node id of a data-plane pod | Harmless by construction: the pod connects only to its configured endpoint. The control plane cannot publish to a node that is not connected to it |
| S6 | A set moves between owners (for example, from `managed` to `kubernetes`) | No live takeover. A node binds to one source at start. The move is: new bootstrap with the other `source`, node restart. This is the same rule C2 §6 (rule 2) gives for moving a node between sets |
| S7a | The ledger **entry** is deleted (or the whole ConfigMap is recreated empty) | The leader notices at its next read (§8.3, "Recovery"): a new entry is seeded above the highest epoch any connected node reports and above the wall clock, so nodes accept it with no operator action. |
| S7b | The ledger is **restored to an older state** (backup, or a GitOps tool rewrites the object) | The restored entry still holds its old epoch and an older generation, which the nodes already passed. The leader sees nodes whose reported revision is ahead of the ledger and raises the epoch automatically (§8.3, "Recovery"); the manifests also mark the object as not to be reconciled (§14). `gateway-controller fence --set NAME [--epoch N]` is the manual form |
| S8 | Operator wants to move a class between installations | `gateway-controller takeover --class NAME` (needs patch on the class), which replaces the annotation; the old installation sees it on the next sync and stops (S2's behavior). Not automatic |

### 7.5 What does not change

The control plane gains no `source_owner` column, no new endpoint and no knowledge of Kubernetes sets. That is deliberate: the plan and ADR-004 forbid dual writes, FR-23 requires Kubernetes-native to run without PostgreSQL, and a registry shared between the two systems would be exactly the coupling to avoid. Cross-system visibility belongs to U4 (§7.6) and to E7's environment mapping, where the control plane can hold a read-only reference to an externally-owned set.

### 7.6 What a console shows

K1 builds no screen. It defines the data U4 and E7 read, and the behavior the console must follow (PRD FR-25, WEB_CONSOLE_DESIGN: Kubernetes-owned resources are read-only):
- **Owner badge** per set: `file`, `managed`, `kubernetes`. For `kubernetes`, the source reference is `cluster_id`, Gateway `namespace/name`, class, and the resource version last reconciled. No edit, publish or rollback control is enabled for it; the screen says the owner and links to the manifest workflow (GitOps), and never offers an Admin API write (a control-plane write to such a set is impossible, §7.5).
- **Where the data comes from** in K1: the Gateway `status` (conditions with `observedGeneration`), the ledger ConfigMap (epoch, generation, content hash, owner, class, installation), and the controller metrics (§15). A read-only controller status endpoint is not added in K1 because an authenticated API surface is a design of its own (U4).
- **Desired versus active** is the ledger's `(epoch, generation, hash)` against each node's reported active revision; the leader keeps the latter in memory from `Hello` and `ApplyResult` and exposes it only as metrics in K1.

## 8. Controller identity, leader election and the ledger

### 8.1 Roles of a replica

All replicas run informers and keep their stores warm. Exactly one replica, the **leader**, holds the Lease and is the only one that serves streams, allocates generations, writes status, writes the class claim, and garbage-collects ledger entries. A standby accepts the TCP/TLS connection of a node and answers `Hello` with `UNAVAILABLE not_leader` (a status, not a message, so it is not contact for the node's staleness clock). A replica competes for the Lease only after its informers are synced, so a new leader never starts from empty stores. Two replicas is the supported minimum for the test (plan K1: "uji dua replica controller pada cluster test"); one replica works and has no failover.

### 8.2 Why only the leader serves

Status needs the node ACKs: `Programmed=True` is set from an `ApplyResult` (§12). ACKs arrive on the stream of whichever replica holds that stream, and the replicas share no store except the ledger. If every replica served, the leader that writes status would see only its own share of the ACKs, and `Programmed` would depend on which replica the Service routed a pod to. Keeping ACK and status state in one process removes that. It costs availability during a leader change: a node connected to the old leader must reconnect (its backoff starts at 0.5–1 s and doubles to 60 s, C2 §10) and may be routed to the standby first, which refuses.

| Option | ACK state | Failover | Cost |
|---|---|---|---|
| **A. Leader serves, standbys refuse (decided)** | one process | new leader after about 17 s on a crash and within a few seconds after a graceful stop (the Lease is released, §8.4); a node then lands on it within a few attempts (each attempt hits the standby or the leader with about equal probability with two replicas) | simplest; the lease margin of §11.3 is the thing to measure |
| B. Every replica serves, ACK state shared | per-replica node status entries read by the leader (more ConfigMap writes and RBAC) | nodes on a live replica never notice | a second shared store, TTLs, tests for skew; a replica that disagrees with the ledger must go silent (§11.3) |
| C. Leader serves, a selectorless Service points at the leader | one process | the leader updates one named EndpointSlice after acquiring the Lease; nodes find it deterministically | an extra RBAC rule on `endpointslices`, and behavior of a manually managed slice to verify (V13) |

Option A is the owner's decision (O7); B or C are the remedies if the measured failover margin of K1-3 is not enough. Because the leader is the only server and the only allocator, there is no replica that could send bytes under a generation the ledger does not hold.

### 8.3 The ledger

A ConfigMap `zaaf-gracia-ledger` in the controller namespace, **pre-created by the manifests** (so RBAC can name it and needs no `create`). One data key per set, key = `set_id`, value a JSON object:

```json
{"v":1,"owner":"kubernetes","installation":"gateway-system/zaaf-gracia-controller",
 "cluster_id":"prod-eu1","gateway":{"namespace":"gateway-system","name":"public","uid":"…"},
 "epoch":1798070400,"generation":7,"content_sha256":"<64 hex>","secrets_sha256":"<64 hex>","lease_seconds":60,
 "updated_at":"2026-12-24T10:00:00Z"}
```

- **Allocation.** When the leader's built document hashes to something other than the entry's `content_sha256`, or the digest of the secret binding differs from the entry's `secrets_sha256` (the SHA-256 of the sorted lines `secret_id version sha256` of the bundle, §10.6, so a certificate rotation is a new generation although the document bytes are equal, as E2 §9.3 requires; the entry never holds a secret value or a per-secret digest), or the configured `lease_seconds` differs from the entry's (the limit sits outside the hash, so a lease change must be a new generation to reach nodes, as C3 does for the set policy), it writes `generation + 1` and the new values with an update that carries the ConfigMap's `resourceVersion`. A conflict means another writer changed the ConfigMap (another set, or a deposed leader): re-read and decide again. The write comes **before** any snapshot is sent (write-ahead). A deposed leader cannot allocate: its update fails once the new leader has written, and it checks the Lease before each write. The leader reads the ConfigMap when it acquires leadership and after a conflict; it does not poll it.
- **Epoch.** A new entry starts at `max(Unix time in seconds, highest epoch reported by any connected node of the set + 1)`, not at 1. Epoch bumps are `+1`, so they stay far below the wall clock.
- **Recovery.** The leader keeps, in memory, the last `active_revision` each connected node reported, from its `Hello` and from every `ApplyResult` (it is the only server, §8.2). It compares that revision (same `source_id` only) with the ledger entry at three moments: on every accepted `Hello`; **after any CAS conflict**, once the entry is re-read; and **on a NACK** `EPOCH_STALE`, `GENERATION_STALE` or `GENERATION_CONFLICT` for a revision the leader itself allocated. The third and second moments catch a ledger that is reset or restored while the leader and the nodes keep running, when no node reconnects and no `Hello` arrives: the next allocation write conflicts (the object changed under the leader) or a node rejects a revision the leader thought was new. If the re-read entry is below the leader's own last write for the set (a lower epoch, or the same epoch and a lower generation), the ledger has been reset or restored; the same holds if a node's reported revision is higher than the entry's (a higher epoch, or equal with a higher generation, or equal with the same generation and a different hash). In either case the leader logs `ledger_behind_nodes` and writes a new entry with epoch `highest reported + 1` and generation 1 (a node that reports nothing falls back to the leader's own last written epoch + 1), but only if the epoch is at most one day of seconds above the current wall clock (a legitimate epoch is the clock at creation plus a few bumps; a larger value is not accepted from a node). This replaces the control plane's bounded `MAX_EPOCH_JUMP` for this source: the bound is the clock, not the distance from the current epoch, so a clock that stepped back does not make recovery impossible. If a clock stepped back by more than a day, `gateway-controller fence --set NAME --epoch N` sets the epoch explicitly. After a leader change the new leader has no in-memory revisions until nodes reconnect and report them, so the first two moments are its only data until then; a reset that happens in exactly that window is caught by the next `Hello`. A reset that no trigger has seen yet is harmless: the ledger is read only to allocate, and every allocation goes through the conflict check.
- **Size.** One ConfigMap is capped at 1 MiB; an entry is about 400 bytes, so 200 sets are about 80 KB, and the whole object is the CAS unit (allocations for different sets serialize). The controller refuses more than `max_sets` 200 sets (config error at start); recorded in R4.
- **Retention.** The leader removes the entry of a Gateway that is gone or retired after `ledger_retention` (24 h default), so a re-created Gateway within the window continues the history and a late one starts a new, higher epoch.
- **Not a custom resource.** A CRD would add an API group to install, version and conformance-test before FR-85 decides the group, and adds nothing the ConfigMap does not give. Per-set ConfigMaps would remove write contention at the cost of a `create` right (O9).
- **GitOps.** The ConfigMap is state, not configuration; a tool that applies `deploy/kubernetes/base` with replacement or pruning can reset its `data`. §14 marks the object so the common tools leave its data alone, and Recovery above is the safety net.

### 8.4 Lease

`coordination.k8s.io/v1` Lease `zaaf-gracia-controller` in the controller namespace, pre-created. Proposed timings (the usual client-go defaults; V5 checks them): lease duration 15 s, renew deadline 10 s, retry period 2 s; all configurable within bounds, and the controller refuses a config unless renew deadline + 1.2 x retry period is below the lease duration (the step that notices the deadline can start 1.2 retry periods late, and leader work must stop before the lease can be taken). Holder identity is the pod name plus a random suffix. The leader renews by update with `resourceVersion`; if it cannot renew within the renew deadline it stops leader work **before** the lease can be taken: it closes every stream, stops writes and becomes a standby (`gateway_controller_leader` becomes 0). A candidate acquires a lease that is **released** (empty `holderIdentity`, see below) at once, and otherwise only a lease that has not been renewed for a full lease duration **by its own monotonic clock** (it records when it last saw the holder or `renewTime` change; it never compares `renewTime` to its wall clock, so clock skew between nodes cannot make it take a live lease) and increments `leaseTransitions`. Worst-case leadership gap on a crash is lease duration plus retry period (about 17 s), inside the 30 s of NFR-13.

**Release on shutdown.** On SIGTERM (a rolling update, a drain, a manual delete) the leader stops taking new work, closes every stream with a graceful status, writes the pending ledger and status changes, and then clears `holderIdentity` in the Lease (the release-on-cancel behavior of the usual leader-election libraries) before it exits, all inside `terminationGracePeriodSeconds`. A standby sees the released Lease at its next retry (at most 2 s) and becomes leader without waiting for the lease duration. A crash, an OOM kill or a SIGKILL does not release the Lease and takes the 17 s path. **Effect on a rolling update.** Both controller replicas are Ready (readiness describes the process, not leadership, §15), so a rollout replaces them one after the other and the leader changes up to twice: once when the first old pod that happens to be the leader stops, and once more when the second one does. With the release each handover costs one retry period plus the nodes' reconnect (a node's first backoff is 0.5 to 1 s, and it may meet the other replica first and be refused), a few seconds in total, far below the 60 s lease; without it, each handover would cost the full 17 s and two back-to-back gaps would be possible. §14 sets `maxSurge: 1, maxUnavailable: 0` and `minReadySeconds`, so a replacement is synced before the old pod is stopped, and K1-3b measures a rollout with a connected node. The Lease is never created by the controller; a missing Lease is `lease_missing`, not ready. A test with a fake clock and a skewed `renewTime` pins the monotonic rule.

## 9. Watches, informers, queue and reconcile

### 9.1 Informers

One informer per (resource, namespace scope): `gatewayclasses` (cluster), `gateways` (per entry in `watch_namespaces`), `pods` (per data-plane namespace, `labelSelector` from the set config). Standby replicas run them too, so a new leader starts from warm stores. Each informer does the standard sequence: list with `limit=500` and `continue`, remember `metadata.resourceVersion`, watch from it with `allowWatchBookmarks=true` and `timeoutSeconds=55`, apply `ADDED`/`MODIFIED`/`DELETED`, record bookmarks' `resourceVersion`, re-watch from the last version when the server ends the watch.
- **410 Gone** (or `ERROR` event with code 410, or any watch error that is not a plain disconnect): drop the watch, **relist**, diff against the store, and enqueue the keys whose objects changed or vanished. The store is replaced atomically after the new list, so a reconcile never sees a half-relisted store. Relists are rate limited to one per 5 s per resource.
- **Disconnect or timeout**: re-watch from the last `resourceVersion` with exponential backoff and jitter (1 s doubling to 30 s, reset by a delivered event).
- **Silent stall**: each watch has a client read deadline of 65 s against the 55 s server timeout; nothing received means restart.
- **Synced** means the first list finished and the store is current; `source healthy` (§11.3) needs every informer synced.

### 9.2 What an informer stores

Only what reconcile reads, never the raw object: for a Gateway **of our own class** `metadata.{namespace,name,uid,generation,resourceVersion,deletionTimestamp}`, `spec.gatewayClassName`, `spec.listeners[].{name,port,protocol,hostname}`, `spec.addresses` presence, and `status.conditions` of our own writing; for a class `name`, `controllerName`, `generation`, annotations we own; for a pod `namespace`, `name`, `uid`, labels, `deletionTimestamp`, and nothing else (so a metadata-only list and watch suffices, V11; the trade-off is that pod phase is not available, and §11.2 does not need it). A Gateway of another class is **counted and dropped**: it never occupies a store slot, so a foreign Gateway cannot consume our cap. `managedFields`, other annotations and labels, and `status` are dropped at parse time. Free-text fields are never logged. A named TLS Secret is not kept in an informer store: it is read by §10.6, and its value is not part of any trimmed object.

### 9.3 Bounds

| Bound | Default | On exceeding |
|---|---|---|
| Own-class Gateways in the store | 500 | the excess Gateways (by creation order, newest first) get `Accepted=False` with custom reason `LimitExceeded` and no set; the source stays healthy; metric and log |
| Foreign Gateways | counted only | a gauge, no store entry, no effect on health |
| GatewayClasses | 100 | the excess classes are ignored with a log; classes are cluster-scoped and admin-created |
| Pods in the store, per data-plane namespace | 2000 (the distributor accepts at most 1000 streams); only label-selected pods are listed | informer marked `overflow`; the leader stops authorizing new node ids and reports `informer_overflow` (not ready); streams already open stay |
| Listeners per Gateway | 64 | that Gateway `Accepted=False` |
| Sets (`sets[]`) | `max_sets` 200 (§8.3) | config error at start |
| Document size | 4,194,304 bytes (node cap) | not published, status says so |
| Process memory, including up to 4 `gatewayd check` children | request 128 MiB, limit 256 MiB (proposed; measured in K1d and recorded) | the kubelet's OOM kill is the last resort; the caps above are the first |

Memory is bounded by object counts and by the trimmed objects, not by the number of events. The informers use list pagination, so a relist never holds the full raw response. Overflow never silently turns into "healthy with missing objects".

### 9.4 Queue

A keyed work queue: key = `(Gateway, namespace, name)`, `(GatewayClass, name)`, `(Pod, namespace, name)` for registry changes. Only the leader runs workers; standbys only keep stores.
- **Deduplication.** A key already waiting is not added twice; a key being processed and enqueued again runs once more afterwards, once, however many events arrived (dirty-while-processing flag).
- **One worker per key**, two workers overall.
- **Retry.** A failed reconcile re-enqueues its key with per-key exponential backoff, 1 s doubling to 300 s, with jitter (±20 %); success forgets the key. Failures that cannot heal by retry (an invalid listener) are not errors: they are status, reconciled again when the object changes.
- **Resync.** Every key is enqueued every 10 minutes (default) as a safety net, in jittered batches.
- **Coalescing.** A `GatewayClass` event enqueues the Gateways of that class; a pod event only enqueues the authorization recheck of one set.
- The queue has a hard cap (4× the own-class Gateway cap); at the cap new unique keys wait for resync and `gateway_controller_queue_dropped_total` counts it (this cannot happen below the store caps, and a test pins it).

### 9.5 Reconcile of one Gateway

Idempotent; every step reads the store, not the API, except the ledger (§8.3) and the final status patch.
1. Gateway absent from the store or `deletionTimestamp` set: retire the set (close its streams, schedule ledger retention). Done.
2. Resolve `gatewayClassName`; the class must exist, name our `controllerName` and be claimed by this installation (else ignore the Gateway: not ours, no status, no log noise at `info`).
3. Find the `sets[]` entry for the Gateway; none: status `Accepted=False` (§12), no set.
4. Check the Gateway against K1's supported surface (§10.1); collect problems per listener.
5. Build the document (§10.2), canonical bytes, SHA-256.
6. `gatewayd check`; a failure keeps the previous generation, records the first error code and pointer in status, and increments `gateway_controller_reconcile_errors_total{reason="check_failed"}`.
7. If the hash or the configured lease differs from the ledger's: allocate a generation (§8.3), then install the snapshot for the set (`SnapshotSource`), which notifies the connected streams.
8. Patch status if it differs (§12), using `resourceVersion` on the status patch and `observedGeneration` equal to the generation reconciled.
Total target, event received to snapshot written on the stream: p95 within 2 s on a healthy cluster (the C2 bound), recorded by the test; the 10 s convergence of NFR-09 is K3's measurement with routes.

## 10. K1 configuration adapter

### 10.1 What K1 supports from a Gateway

| Field | K1 behavior |
|---|---|
| `spec.gatewayClassName` | selects the controller (step 2 of §9.5) |
| `spec.listeners[]` with `protocol: HTTP`, a `port`, a `name` | mapped to a native listener (§10.2) |
| `spec.listeners[].hostname`, `allowedRoutes` | kept in the store, not used until K2 (routes) and K3 (selectors) |
| `protocol: HTTPS` with `tls.mode: Terminate` and exactly one `tls.certificateRefs` entry (group core, kind `Secret`, no `namespace` or the Gateway's own) | mapped to a native listener with `tls.certificate_ref` and `tls.private_key_ref` (§10.2, §10.6); the Secret must be one the set's `tls_secrets` names. Needs E2a (§1.2) |
| `HTTPS` with `tls.mode: Passthrough`, with `tls.options` or any client-certificate setting (fields added after v1.0, list fixed by V1), with more than one `certificateRefs` entry, with a reference into another namespace (needs `ReferenceGrant`, K3), with a Secret outside `tls_secrets`, or with a Secret that is not a valid `kubernetes.io/tls` pair; two listeners that map to one address | `Accepted=False`, `ListenersNotValid`, message naming the listener and a fixed code (`certificate_ref_unsupported`, `certificate_ref_not_permitted`, `certificate_invalid`, `secret_forbidden`, `listener_conflict`), never the Secret's content |
| `protocol: TLS`, `TCP`, `UDP`, or `HTTP` with `tls` set | `Accepted=False` at Gateway level in K1 with the unsupported reason (§12) |
| `spec.addresses` | unsupported (§6) |
| `spec.infrastructure`, `backendTLS`, `defaultScope` and other fields added after v1.0 | ignored if absent; rejected with the unsupported reason if set (list fixed by V1) |

### 10.2 Native document

```text
apiVersion gateway.example.org/v1alpha1, kind <as native schema>, metadata.name = set name
spec.listeners   one entry per supported Gateway listener: id from the listener name, address and
                 http2 from the set's `listeners[]` mapping in the controller config; protocol HTTP or
                 HTTPS; an HTTPS listener carries tls.certificate_ref and tls.private_key_ref (ids
                 of bundle entries, §10.6), never a file path or a value
spec.admin       socket_path and telemetry.metrics_address as the bootstrap's values (ignored on a
                 managed node, required by the schema; the node ignores bootstrap-owned fields,
                 C2 §3.5)
spec.backends, spec.routes   empty (§10.3)
spec.limits, spec.timeouts   the node's defaults, from the controller config's `defaults`
```

**Why a listener mapping exists.** A listener's bind address is restart-required on a node, and a Gateway listener's `port` is the Service port, not the container port. So each set's config lists `listeners: [{ "gateway_listener": "http", "address": "0.0.0.0:8080" }]`; the controller publishes that address for the Gateway listener of that name, and the data-plane `containerPort` and the Service's `targetPort` are set to match by the manifests. A Gateway listener with no mapping is `Accepted=False`. Gateway listener names (RFC 1123 labels) are lower-cased and padded to the native id pattern `^[a-z][a-z0-9-]{0,62}$`; names that do not fit are `Accepted=False`.

**What is hot-applicable.** Because of `restart.rs`, **any** change of the listener list (adding or removing a Gateway listener, changing a port mapping, an address, a protocol) is `RESTART_REQUIRED`: the running pod keeps its listeners, the node NACKs, the controller reports it (`Programmed=False`, reason `Pending`, message "restart required"), and a rolling restart of the data plane applies it. The only content of a K1 document that a running node applies without restart is `limits` and `timeouts` from the controller's `defaults`, plus the lease limit, which is outside the document. K1's hot-update mechanics (generation churn, ACK, `Programmed` after a change, no repeated generation) are therefore tested by changing `defaults` in the controller config and restarting the controller (§18.4, K1-2), not through a Gateway field. Real hot changes arrive with routes in K2. A change of an HTTPS listener's Secret (a rotation) is hot if E2a ships the certificate callback and is `RESTART_REQUIRED` otherwise (§1.2); K1-10 tests the rotation either way.

### 10.3 The empty table (owner decision O4: option a)

Native requires one route and one backend (schema `minItems: 1` and the matching checks in `structure.rs`), so a Gateway with no attached route cannot be published today. K1 needs an answer to be testable end to end. Options:

- **(a) Scope the relaxation to the Kubernetes source (decided).** `CompileContext` gains a source (standalone, managed, kubernetes); the structure check takes the context (today `parse.rs` calls `structure::check(&config)` with none, so the context is threaded through `parse_config`/`compile_config`); `gatewayd check` takes the source through a new option named `--context kubernetes` (not `--source`: `apps/gatewayd/src/cli.rs` already has a clap `ArgGroup` called `source` over `--config` and `--managed`, and a second meaning would invite mistakes), used by the controller's validator, and a managed node passes the source from its bootstrap. The call sites that parse a snapshot and need the context are `compile_bytes` in `apps/gatewayd/src/config_file.rs` (file, `check` and the managed snapshot load path) and the managed apply and cache-load paths in `apps/gatewayd/src/managed.rs`; `startup_warnings` in `crates/gateway-runtime/src/capability.rs` is where the `NO_ROUTES` warning is produced and is called from `managed.rs`. For the Kubernetes source only, `routes` and `backends` may be empty, with a `NO_ROUTES` warning. The schema file stays at `minItems: 1` for file and control-plane sources, so a schema-only validator (the web console's generated types) is unchanged and the control plane keeps rejecting an empty publish, which is a useful safety net. The cost is a compiler change with tests, and a documented fact that a schema-only validator rejects a Kubernetes-source document.
- (b) Relax `minItems` to 0 for every source. One contract, but the control plane and the console could then publish an empty configuration through a bug or a wrong click, where `check` rejects it today; a `NO_ROUTES` warning is advisory and the control plane's publish path does not say it blocks on warnings. It also changes the web console's generated types, the examples and the V1 tests.
- (c) Publish nothing until a route exists. No compiler change, but K1 cannot be tested end to end and a Gateway with no route never becomes `Programmed`.

Unmatched requests already answer 404 (FR-03 evidence), which is the correct behavior for a Gateway with no route. That the runtime prepares and serves a configuration with zero backends and zero routes is not exercised anywhere today; the first test of K1c checks it before anything else is built on it.

### 10.4 Determinism

The document is a pure function of the stores, the controller config and the mapping: listeners sorted by id, objects as sorted-key canonical JSON, no timestamps, no resource versions, no random ordering. A test builds the same inputs in shuffled order from two separate processes and asserts equal bytes. Determinism matters at failover: a new leader that rebuilds the same document finds the ledger's hash equal and allocates nothing, so a leader change does not cause a generation bump and a re-apply on every node.

### 10.5 Capabilities and the lease value

`required_capabilities` is computed by the same rules as `distributor/capabilities.py` (always `routing`, `managed`; `https_listeners`, `jwt`, ... only when the document needs them), plus `managed_staleness` (the lease is non-zero, as in C3), `kubernetes_source`, and, for a document with an HTTPS listener, `https_listeners` and `secret_bundle` (E2a). The names are checked against a real `gatewayd` binary in a test, as the control plane does; `secret_bundle` exists only on a node built with E2a, so an older data-plane image shows `incompatible` for an HTTPS Gateway and keeps serving what it had. A node that lacks one is shown `incompatible`, gets no snapshot, and the Gateway's `Programmed` message names the missing capability (the core's `missing_for` is parameterized by the snapshot's required list, as today). The lease (`max_stale_seconds`) is outside `payload_sha256`; a changed `source_lease_seconds` is shipped as a new generation with the same content (§8.3), which the node applies like any new generation and takes the new limit from.

### 10.6 TLS certificates from Kubernetes Secrets

**Which Secrets.** The set config lists `tls_secrets: ["public-tls"]`: names of Secrets in the Gateway's own namespace that a Gateway of this set may reference. The operator, not a Gateway author, decides which Secrets the data plane may receive (the same split as the address mapping, TD §13). A listener that references any other Secret is `Accepted=False` (§10.1). K1 reads each named Secret with `get`, and with a `metadata.name` field-selected watch if V17 shows the API server and RBAC allow it, else by polling `get` every `secret_poll_seconds` (default 30, minimum 5). At most `max_tls_secrets` 32 per set and 64 in the controller; a Secret over 1 MiB, or a bundle over 3 MiB, is refused before it is built (the E2 limits, so the node cannot NACK for size).

**What is read.** `type: kubernetes.io/tls` with keys `tls.crt` and `tls.key` only. The controller checks only the shape: the certificate value holds one or more PEM `CERTIFICATE` blocks, the key value holds exactly one PEM private-key block, and both are within the size limits; it does no cryptographic parsing, so no key code is added to the Python process. Whether the chain parses and the key matches the leaf is decided by the node when it prepares the listener (E2 §9.4), and a failure comes back as a NACK (`SECRET_INVALID` or `TLS_INVALID`), reported as `Programmed=False/Invalid` with the code. A failed shape check is `certificate_invalid`. Messages never carry bytes.

**What is sent.** Each Secret becomes two `SecretMaterial` entries: id `<base>-crt` and `<base>-key`, where `<base>` is `s-` plus 24 hex characters of the SHA-256 of `namespace/name` (so ids match `^[a-z][a-z0-9-]{0,62}$`, are stable, and reveal no name); `version` is 16 hex characters of the entry's SHA-256 (a changed value is a new version, an unchanged value never repeats an id and version with other content, so `SECRET_REUSED` cannot occur); `media_type` `application/x-pem-file`; `sha256` of the value. The document refers to the ids only. The bundle goes to nodes that list `secret_bundle` in `Hello` and only for documents that reference it (§11.1). The ledger holds the `secrets_sha256` binding (§8.3), nothing else.

**Where values live.** In controller memory only: no log line, metric, status field, event, ledger value, error message or exception text carries a value, a PEM line or a per-secret digest (§17 T14, K1-9). The Python process holds a value as `bytes` for as long as the Secret is current and drops the reference when the Secret changes or the set is retired; this does not give the zeroization guarantee the node has (a limit stated in R17). No core dump is wanted: the container sets `RLIMIT_CORE` to 0 and clears the dumpable flag at start.

**Changes.** A changed Secret rebuilds the bundle, so `secrets_sha256` changes and a new generation is allocated with the same document bytes. A Secret that becomes unreadable, invalid or absent after it was served leaves the last good generation in place, sets `Accepted=False` with `ListenersNotValid` and the fixed code, and allocates nothing; the data plane keeps the certificate it has. Revocation of a leaked key is therefore an operator action (replace the Secret), and the semantics of deleting a Secret to withdraw a certificate are K3's (§1.1).

## 11. Distribution to nodes

### 11.1 Stream serving

The leader embeds the distributor core (§4.3) behind mTLS on `distributor.listen.address` (default `0.0.0.0:8471` in a pod; the control plane's default is loopback). Everything C2 §5 to §7 says about streams applies unchanged: Hello checks, one in flight, the 120 s apply timeout, the temporary-NACK retry (`RELOAD_BUSY`, `PREPARE_TIMEOUT`, `NOT_READY`), heartbeats every 10 s, the 30 s idle and write deadlines, supersede, 1000 streams, the server options. K1 adds only: the snapshot a node is offered is the set's current snapshot, with its secret bundle when the document references one and the node has `secret_bundle` (E2 §9.3), (no rollout, no canary: those are C3 features and have no meaning when the Gateway is the source of truth), a first `Heartbeat` immediately after `Hello` is accepted (so a node that reconnects after a gap gets contact at once instead of after 10 s), and the `SourceGate` of §11.3. A standby, or a leader that has lost the Lease, answers `Hello` with `UNAVAILABLE not_leader`.

### 11.2 Node identity and authorization

**Identity.** Same as C2: the operator's CA issues certificates with exactly one URI SAN `zaaf://node/<node-id>`. The controller trusts one CA bundle file, `distributor.client_ca_file`. No CA in the controller and no bootstrap tokens (C2 §1; enrollment automation is outside K1).

**Node id.** The node id is the data-plane pod name, which is stable in a StatefulSet (`<name>-0`, `<name>-1`) and replaced one pod at a time without a surge pod, so two pods never hold one identity at once. The controller config validates at `check` time that `<statefulset name>-<ordinal>` matches the node-id regex (so the StatefulSet name is at most 60 characters and has no dots). Node ids are global to the distributor, so StatefulSet names must be distinct across all sets and namespaces (S1).

**Authorization** replaces `node_identities`: a TLS-authenticated node id is accepted for a set when (1) it is the set's StatefulSet name followed by `-` and digits (no other pattern in K1), (2) a Pod of that name exists in the set's data-plane namespace in the pod informer with the set's labels, and (3) `Hello.node_id` equals the certificate id, as in C2. A pod that is gone or not matching is refused with `PERMISSION_DENIED node_not_registered`, and its open stream is closed within a second of the pod's `DELETED` watch event (the registry-change notification of C2 §5.2 step 7, driven by the informer, with the 60 s periodic recheck kept). A pod that is terminating (`deletionTimestamp` set, the object still present while it drains for up to 75 s) keeps its stream until that event, so it can receive a last snapshot while it finishes in-flight requests; only the `DELETED` event revokes it. This is the answer to TD §13's "list of deployment sets and nodes from the bootstrap": a static list cannot follow pods that start and stop, so the list is the live pod set. It does not stop a stolen key and certificate of a live pod from being used elsewhere; only short certificate lifetimes do (R6).

**Issuing per-pod certificates (working choice O5).** Because a second stream for one node id supersedes the first, every data-plane pod needs its own certificate. Options: (a) a per-pod certificate issued at pod start by a provisioner that can template the pod name into the URI SAN (cert-manager's CSI driver is the candidate; V6) with short lifetimes and no key in a Secret; (b) one Secret holding a certificate and key per ordinal, mounted so that each pod sees only its own files (each pod's volume `items` map `dp-<n>` to `identity/…`, and the container mounts `subPathExpr: $(POD_NAME)`; V14), with every key present in the Secret and on the pod's node tmpfs; (c) a controller that signs per-pod CSRs (a CA in the controller; rejected for K1). **Working choice: (b) is the supported development and `kind` shape (a test CA issues `dp-0` and `dp-1`), and (a) is the documented production path once V6 is confirmed.** The consequence for NFR-13 is that a highly available data plane in K1 is as good as the issuance path: (b) supports N replicas but with all keys in one Secret, (a) needs the external component. A Deployment with one shared certificate is explicitly unsupported, and the controller says so (`node_superseded` counter and log) when it sees streams fight.

### 11.3 Source health and the 60 second lease (working choice O6)

TD §13: a Kubernetes-native snapshot has a lease of 60 s, renewed at most every 20 s only while the source is synchronized and the API reachable; when it lapses, new requests are refused and readiness drops; a data-plane heartbeat alone must not renew it. The node cannot tell a heartbeat from a snapshot for staleness: any message on an answered stream is contact (§2). So the rule is moved to the sender: **while the source is unhealthy the leader sends nothing**, no snapshot, no heartbeat, and closes every stream; it refuses new Hellos with `UNAVAILABLE source_unhealthy` (a status, not a message). While healthy it sends heartbeats every 10 s (inside the 20 s ceiling) and snapshots as they come. Each snapshot carries `max_stale_seconds = source_lease_seconds` (default 60); the node then answers 503 `config_stale` and reports not ready (`snapshot_stale`) that long after the last message. The node needs no change for this: it enforces any non-zero limit, the floor of 1800 exists only in the control plane (§2), and `managed_staleness` is already a node capability.

**Source healthy** means all of: this replica holds the Lease and its last renewal or acquisition succeeded within the last 15 s (this is also the API reachability and authentication probe: a failed Lease write or read is a failed probe); every informer is synced and has not been outside `synced` for more than 15 s (a quick relist does not flip it); the ledger was read at acquisition and every write since succeeded or conflicted cleanly; `gatewayd check` is runnable (a startup self-check and the last run's outcome); no pod informer is in `overflow`; the controller config is valid. The principle: any condition that would stop the controller from shipping a change, in particular a revocation, within its target makes the source unhealthy, because a node that cannot hear about a revocation must stop serving after the lease (fail closed). Because only the leader serves, a leader whose cache disagrees with the ledger cannot exist: it is the allocator.

**The lease margin is thin, and on a hard node loss it is expected to be breached some of the time.** The facts, all from `crates/gateway-distribution`: the idle timeout is 30 s from the last message; after a stream ends the next attempt waits `uniform(0.5·b, b)` with `b = min(60, 2^(n−1))` for the n-th consecutive failure, so 0.5 to 1 s, then 1 to 2 s, 2 to 4 s, 4 to 8 s; the channel timeout (TCP, TLS and the HTTP/2 handshake) is **15 s** (`CHANNEL_TIMEOUT`, `client.rs`); and a refusal or an `UNAVAILABLE` status on connect counts as a failed attempt, so the backoff keeps growing until a stream is stable for 60 s.

Take a hard loss of the leader's node (power, a partition), not a pod kill. The node's kernel answers nothing, no FIN or RST arrives, and the dead pod's address stays an endpoint of the Service until the node is marked NotReady and the endpoint is removed, which takes tens of seconds (a controller-manager grace period; V7 checks the `kind` value). Let T0 be the time of the last message the data-plane node received; the leader sent it at most 10 s before it was lost. The node's lease expires at T0 + 60 s, and the new leader holds the Lease by T0 + 27 s at the latest (the loss, at most 10 s after T0, plus the 17 s gap). With two endpoints picked evenly (kube-proxy iptables mode; other proxy modes change the probabilities, not the timeline):

| Event | Time after T0 | Probability |
|---|---|---|
| Idle timeout fires, the stream ends | 30 s | |
| Attempt 1 starts | 30.5 to 31 s | |
| Attempt 1 reaches the new leader; the first heartbeat is sent at once, the lease is renewed | about 31 s | 1/2 |
| Attempt 1 reaches the dead address and times out | fails at 45.5 to 46 s | 1/2 |
| Attempt 2 starts (backoff 1 to 2 s), reaches the new leader | connected at 46.5 to 48 s | 1/4 |
| Attempt 2 reaches the dead address, times out | fails at 61.5 to 63 s, **after the 60 s lease** | 1/4 |
| Attempt 3 starts (backoff 2 to 4 s), reaches the new leader | connected at 63.5 to 67 s, so 503 `config_stale` lasts about 3.5 to 7 s | 1/8 |
| Attempt 3 reaches the dead address, times out; attempt 4 starts (backoff 4 to 8 s) | fails at 78.5 to 82 s; attempt 4 at 82.5 to 90 s | 1/8 |

So with a 60 s lease and two replicas, about **one hard node loss in four** makes the data plane answer 503 `config_stale` for a few seconds, and one in eight for about 20 to 30 s. A lease of 90 s covers two dead picks (connected by 67 s) and, with no margin, a third (82.5 to 90 s); 120 s covers three with 30 s to spare. A pod kill, an OOM kill or a graceful stop on a live node gives an immediate refusal or reset, not a 15 s wait, so the node reconnects within a few seconds and the lease is not at risk; the release of §8.4 does the same for a rollout. K1-3 therefore asserts the computed timeline and records the distribution rather than asserting that the lease held (§18.4). The remedies, in order of cost: raise `source_lease_seconds` (configurable, 30 to 3600, default 60, O6), option C of §8.2 (no dead endpoint in the path), or a shorter channel timeout on the node (a node change, not in K1). The cost of a longer lease is a longer window of possibly stale configuration after a real source failure. The same applies to an API outage of about a minute or a controller restart: all data-plane pods become not ready after the lease, by design (O6, O16). Closing every stream when the source turns unhealthy forces every node into backoff growth; keeping the streams open and silent would only let the node's own 30 s idle timeout end them with the same effect, so closing is chosen to make the condition explicit. Recovery after the source returns lags by the nodes' backoff (up to 60 s).

**Revocation on a connected stream.** A change that removes access reaches connected nodes as a new snapshot in the same pipeline as any change (K3 measures NFR-09). Existing long-lived streams are not cut by a snapshot; that is a data-plane drain concern, as in TD §13 (not changed by K1).

### 11.4 Changes on the node side (small, additive)

All behind the existing contract, none touching the request path:
1. `managed-bootstrap-v1alpha1.schema.json` and `bootstrap.rs`: optional `/source` (`"control-plane"` default, `"kubernetes"`), `additionalProperties` stays false. **Upgrade order:** because the schema is closed, every older `gatewayd` rejects a bootstrap that has `source`; the data-plane image must be upgraded before the first Kubernetes install, and a node without the capability can never start with a `source` bootstrap (it fails `BOOTSTRAP_INVALID`).
2. `envelope.rs` `verify`: `source_id` must be `<source>:<set_id>` for the configured source; mismatch NACK `SOURCE_KIND_MISMATCH` (pointer `/revision/source_id`). `cache.rs` rebuilds a snapshot from the disk copy and calls the same `verify`, so the configured source is an input there too, and a cache written under another source is rejected (`cache_rejected`, reason `source`). `fence.rs` is unchanged: `SOURCE_CHANGED` still compares full ids.
3. `apps/gatewayd/src/serve.rs`: capability `kubernetes_source` appended to `CAPABILITIES` (19 entries today); managed status shows `source`; the managed node passes its source to the compile context (§10.3).
4. `control.proto`: comments only, as C2 §5.5: the `payload_format` comment stops saying the runtime IR is "K1"; `Snapshot.max_stale_seconds` says the floor of 1800 applies to the control plane and a Kubernetes-native source may use a smaller value. Generated code is regenerated for the comment change in both languages; no field changes.
5. The secret bundle, `certificate_ref`/`private_key_ref` and the `secret_bundle` capability are E2a's and are not repeated here; K1 adds no node code for them.
6. Tests: node unit tests for the envelope and the cache path, an integration test that a `source: "kubernetes"` node refuses a `control-plane:` snapshot and the reverse, and the capability parity test.
The data-plane image is built from the same Dockerfile; no new binary.

### 11.5 Data-plane shape in the cluster

`deploy/kubernetes/base/deployment.yaml` (one data plane per Gateway) is a **StatefulSet** (D13; the plan and ADR-007 say "Deployment", see C-6): stable pod names for §11.2, `podManagementPolicy: Parallel`, rolling update one pod at a time, `serviceName` a headless Service used only for the stable pod identity (not for traffic). Container args `serve --managed /etc/gateway/bootstrap.json`; bootstrap from a ConfigMap with `source: "kubernetes"`, `control_plane.endpoint` the controller's distributor Service (`https://zaaf-gracia-controller.gateway-system.svc:8471`), `server_name` equal to a SAN of the distributor certificate, `identity` files from the per-pod volume (Secret `defaultMode` 0400, so the key file has no group or world bits; the node checks this), `admin.socket_path` `/run/gateway/admin.sock` on a memory `emptyDir`, `health.address` `0.0.0.0:9091`, `cache.directory` a **subdirectory** (for example `/var/lib/gateway/managed`) below an `emptyDir` mounted at `/var/lib/gateway` (an `emptyDir` mount point is root-owned with mode 0777, while the node insists on a directory it owns with no group or world bits and creates the missing one with mode 0700, so the mount point itself must not be the cache directory), `telemetry.metrics_address` a pod address; `readinessProbe` `httpGet /health/ready` on 9091 (so a pod receives Service traffic only after it serves a snapshot), `livenessProbe` `/health/live`; `terminationGracePeriodSeconds: 75`; non-root uid 10001, read-only root filesystem, `capabilities.drop: [ALL]`, `seccompProfile: RuntimeDefault`, no host namespaces, `automountServiceAccountToken: false`, resource requests and limits. `service.yaml`: a `ClusterIP` Service for the Gateway's listener ports with `targetPort` matching the mapping (the operator changes the type for external access: provisioning is K4; a GatewayClass does not create a load balancer, plan K1). A Secret mounted with `subPathExpr` is not updated when the Secret changes, so in the development shape (b) a rotated identity certificate needs a pod restart, and the test certificates are issued with a 24 h lifetime so that no rotation falls inside a run; per-pod rotation without a restart is the provisioner path (a), after V6. Topology spread and PDB for the data plane are E9.

## 12. Status reporting

K1 writes three things, all with `observedGeneration` equal to the generation of the object it reconciled, patched with the status subresource and skipped when unchanged (so a quiet cluster produces no writes and no watch churn). Only the leader writes status. This is the minimum pulled forward from K2 (§1.1).

| Object | Condition | Meaning in K1 | Reasons (pinned-release names; custom ones marked) |
|---|---|---|---|
| `GatewayClass` | `Accepted` | `True` when the class names our `controllerName` and the installation holds the claim | `Accepted`; `False` with `InvalidParameters` if `parametersRef` is set (not supported) |
| `Gateway` | `Accepted` | `True` when the class is ours, a `sets[]` entry maps the Gateway, and every listener is supported (§10.1) | `Accepted`; `False` with `ListenersNotValid`, `UnsupportedAddress`, or a custom `NotMapped` (a Gateway of our class that no `sets[]` entry maps) or `LimitExceeded` (§9.3), with message text naming the problem without echoing user text |
| `Gateway` | `Programmed` | `True` only while at least one connected node's active revision is the **current** `(epoch, generation)`, learned from its `ApplyResult` ACK or its `Hello`; `False` with `Pending` before the first ACK or when the node NACKed `RESTART_REQUIRED`, `False` with `Invalid` after a permanent NACK of the current generation (the NACK code is in the message), `Unknown` when the source is unhealthy or no node has reported the current generation | `Programmed`, `Pending`, `Invalid`; custom `SourceUnhealthy`, `NoReadyNode` |

Rules: `Programmed=True` is never set from "the document was compiled" or "the snapshot was sent", only from a node's ACK (or the same revision reported in `Hello` after a reconnect). The ACK state is in the leader's memory. After a leader change the new leader leaves the existing condition untouched for 30 s (`ack_grace`) while nodes reconnect and report their revisions, then sets `Unknown`/`NoReadyNode` if none reports the current generation. K1 writes no `status.addresses`, no `status.listeners` (so no `attachedRoutes`, which would be false while routes are not watched) and nothing for objects of other controllers. Status writes carry `resourceVersion`; a 409 re-reads and retries once, then the key is retried by the queue. Whether the custom reasons are acceptable is V2. Listener-level conditions (`Accepted`, `Programmed`, `ResolvedRefs`, `Conflicted`) arrive with K2.

## 13. Failure modes

| Failure | Detection | Controller behavior | Data-plane effect | Recovery |
|---|---|---|---|---|
| API server unreachable at start | list fails | not ready `api_unreachable`, retry with backoff 1 s to 30 s, no stream accepted (source unhealthy) | pods that were running keep serving for up to 60 s then answer 503 `config_stale`; new pods wait with `no_snapshot` | automatic when the API returns; the stores are rebuilt by list |
| API server lost while running | watch errors, Lease renewal fails | stores keep their last state but are not trusted: source unhealthy within 15 s; the leader closes streams and stops; no message | same as above: serves up to the 60 s lease, then 503 | on recovery informers relist and the controller resumes; no snapshot is lost because the document is rebuilt from the stores |
| Gateway API CRDs not installed (`404` on the group/resource) | list returns 404 for `gatewayclasses`/`gateways`; discovery check | state `crd_missing`; **never** treated as "no Gateways" (that would retire every set); not ready with `crd_missing:<resource>`; source unhealthy; polls discovery every 30 s | lease lapses, 503 `config_stale` (fail closed) | install the CRDs; informers start; sets resume under the same epoch |
| CRD installed at an unsupported version | list or discovery shows only versions other than `v1` | `crd_version_unsupported`, same handling | same | upgrade the CRDs |
| Watch returns 410 or a bad `resourceVersion` | event or status 410 | relist, diff, enqueue changes (§9.1) | none unless the relist exceeds the 15 s grace | automatic |
| Ledger ConfigMap or Lease missing, or RBAC denies it | 404/403 on get or update | not ready `ledger_unavailable` / `lease_missing`; no generation can be allocated, so source unhealthy | lease lapses | operator fixes manifests |
| Ledger CAS conflict | 409 on update | re-read and decide again; counted | none | automatic |
| Ledger behind nodes (restored, reset by a GitOps tool), including while the leader and nodes keep running | a `Hello` or a node's last reported revision ahead of the entry; a CAS conflict whose re-read entry is below the leader's own last write; a NACK `EPOCH_STALE`, `GENERATION_STALE` or `GENERATION_CONFLICT` for a revision the leader allocated | `ledger_behind_nodes`; the leader raises the epoch (§8.3, Recovery) | none for nodes; they accept the higher epoch at any generation | automatic; `fence` for a clock beyond a day |
| Leader stopped gracefully (rolling update, drain) | SIGTERM | streams closed, pending writes flushed, Lease released (§8.4); a standby leads within about 2 s | nodes reconnect within a few seconds, far inside the lease | automatic; K1-3b |
| TLS Secret missing, unreadable, invalid or not allowed | `get` fails or the shape check fails | `Accepted=False/ListenersNotValid` with a fixed code; no generation allocated; the last good generation stays | the node keeps the certificate it has | fix the Secret; a new generation follows |
| Data-plane node restarts while no controller leads | node has no stream | none | an HTTP-only revision can start from the disk cache; a revision with an HTTPS listener cannot (secrets are never cached, E2 §9.4), so the node waits with `no_snapshot` | automatic when a leader serves |
| Leader lost or crashed | Lease expiry | a standby acquires within about 17 s, reads the ledger and rebuilds from warm stores; nodes reconnect through the Service (a standby refuses until it leads) | nodes of the old leader are silent until they reconnect; margin vs the lease measured in K1-3 | automatic; test asserts leader recovery ≤ 30 s (NFR-13) |
| Two controllers write the same Gateway | class claim differs | the second stops (§7.4 S2) | none | `takeover` or remove the duplicate |
| Data-plane pod unreachable or not ready | no stream, or Hello not received | nothing to do; `Programmed` only requires one node holding the current generation | Service excludes it by readiness | automatic |
| Node NACKs permanently | `ApplyResult` NACK, code not temporary | stays on the previous generation; `Programmed=False/Invalid` with the code if no node holds the current one | the node keeps its previous config | fix the Gateway or the mapping; a new generation retries |
| Node NACKs `RESTART_REQUIRED` (any listener change) | NACK code | reported as `Pending`, message "restart required"; no retry | node keeps old listeners | rolling restart of the data plane |
| `gatewayd check` rejects the built document, or times out, or is missing | runner result | previous generation stays; `Accepted`/`Programmed` message; counted; if the binary is missing the source is unhealthy | previous config until lease | fix the cause (a controller bug is a defect, not user input) |
| Document over 4 MiB | size check | not published | previous config | reduce the Gateway (cannot happen in K1 without routes) |
| Own-class Gateway cap exceeded | store cap | excess Gateways `Accepted=False`/`LimitExceeded`; source stays healthy | none | raise the cap or reduce scope |
| Pod informer overflow | store cap | no new node authorization; not ready `informer_overflow`; open streams stay | new pods cannot connect | raise caps or narrow the selector |
| Clock stepped back by more than a day | node epoch beyond the clock bound | `ledger_behind_nodes` is refused (out of bound), metric | nodes keep the old config and NACK `EPOCH_STALE` | `gateway-controller fence --set NAME --epoch N` |
| Controller config invalid | `check` at start | exit 2 with pointers; never starts half-configured | existing pods keep their lease then 503 | fix config |
| Memory pressure / OOM kill | kubelet | the pod restarts, the other replica takes over | as a leader loss | resource tuning |

No row has the controller keep sending messages while it cannot ship changes. That is the single rule behind the whole table.

## 14. RBAC and manifests

Manifest files: `deploy/kubernetes/base/{kustomization,namespace,controller,rbac,deployment,service,networkpolicy}.yaml`. Names below are the defaults; the sample serves one Gateway `public` in `gateway-system`.

```yaml
# rbac.yaml (excerpt). Secrets only by name, no Event, no Namespace, no cluster-wide Pod access.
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
    resources: [gateways/status]            # not name-restricted: an unmapped Gateway needs its status too
    verbs: [patch]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role                                  # one per data-plane namespace
metadata: {name: zaaf-gracia-controller-pods, namespace: gateway-system}
rules:
  - apiGroups: [""]
    resources: [pods]
    verbs: [get, list, watch]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role                                  # the controller's own namespace
metadata: {name: zaaf-gracia-controller-state, namespace: gateway-system}
rules:
  - apiGroups: [coordination.k8s.io]
    resources: [leases]
    resourceNames: [zaaf-gracia-controller]
    verbs: [get, update, patch]
  - apiGroups: [""]
    resources: [configmaps]
    resourceNames: [zaaf-gracia-ledger]
    verbs: [get, update, patch]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role                                  # one per namespace that holds a named TLS Secret
metadata: {name: zaaf-gracia-controller-tls, namespace: gateway-system}
rules:
  - apiGroups: [""]
    resources: [secrets]
    resourceNames: [public-tls]             # the names in the sets' `tls_secrets`
    verbs: [get]                            # list and watch added only if V17 allows a field-selected watch
```

Notes. (1) `patch` on named classes relies on names known to the operator, which `sets[]` and the class list already require. `gateways/status` cannot be name-restricted because an unmapped Gateway of our class must receive `Accepted=False/NotMapped`; the cost is that the controller may patch the status of any Gateway in a watched namespace, including another controller's, and the reconcile never does (step 2 of §9.5). A reviewer who prefers name-restricted patches drops `NotMapped` and gives unmapped Gateways no status; that is O12's second option. (2) `list`/`watch` cannot be restricted by `resourceNames` without a field selector, so reads of Gateways and pods are namespace-wide inside the granted namespaces; that is the reason for per-namespace Roles instead of one ClusterRole (O8). (3) The Lease and ledger are pre-created, so there is no `create`; those two rules live in a Role in the controller's own namespace, separate from the Gateway namespaces (they may differ). (4) Pod `get/list/watch` is the price of §11.2's authorization; the controller requests metadata only, but RBAC cannot enforce that, so the data-plane namespace should not hold pods whose specs carry secret literals (R12); a static node list is the alternative. The controller's other Secret-shaped inputs (the distributor server key and the client CA) are mounted files, not API reads. (5) K2 adds `httproutes`, `grpcroutes`, `services`; K3 adds `referencegrants`, `namespaces`, `secrets` (metadata first), each with its own justification. (6) `fence` needs `update` on the ledger ConfigMap, which the controller's rule already grants to its own service account; an operator running it from a workstation needs the same rule bound to their identity. `takeover` needs `patch` on the named classes. Both are audited by the API server's own audit log; the command also logs the API-reported identity. (7) A test runs the controller with exactly this RBAC and checks `auth can-i` allows `get` on the named Secret and denies every other Secret, `list` of Secrets, Events, Namespaces and cross-namespace pods. (8) The Secret rule names objects, so adding a Secret to `tls_secrets` needs a matching change to the Role; the runbook says so, and the controller reports a 403 on a named Secret as the fixed code `secret_forbidden` in the Gateway's message and in a metric, rather than failing.

**Ledger and GitOps.** The ledger and the Lease carry the annotations that the usual tools use to leave live data alone (Argo CD: a sync option not to prune or replace and `ignoreDifferences` for `data`; Flux: the "create if not present" server-side-apply policy; both to be confirmed in V15), and the runbook says that applying the base with a tool that overwrites `data` is a ledger reset, recovered by §8.3 and visible as `ledger_behind_nodes`.

`controller.yaml`: `Deployment` with 2 replicas, `RollingUpdate` with `maxSurge: 1` and `maxUnavailable: 0` and `minReadySeconds: 10` (both replicas are Ready, because standby readiness is about the process, not leadership, so a rollout proceeds normally; with this strategy a replacement is Ready and synced before an old replica is stopped, and the Lease is released on SIGTERM, §8.4, so a rollout makes at most two short leadership handovers rather than two 17 s gaps), `topologySpreadConstraints` by hostname (soft), `PodDisruptionBudget` `minAvailable: 1`, config `ConfigMap`, distributor server certificate and client CA mounted from Secrets as **volumes** (the controller never reads those through the API), the pre-created Lease and ledger `ConfigMap`, `Service` `zaaf-gracia-controller` on 8471 (gRPC, ClusterIP) and the health port 8472, container security context as for the data plane, `terminationGracePeriodSeconds: 30` (stream close, ledger and status flush and Lease release take a few seconds), resources. `networkpolicy.yaml`: ingress to the distributor port only from data-plane pods (by label) and to the health port only from the monitoring namespace; egress to DNS and the API server. If the cluster's network plugin does not enforce policy (the default `kind` one may not), the file is inert; K1 documents it and does not claim it as tested unless a job runs a plugin that enforces it (V12).

## 15. Observability

Logs: JSON lines as the control plane (`logs.py`): `controller_started`, `config_loaded`, `informer_synced{resource}`, `watch_restarted{resource,reason}`, `relist{resource,objects}`, `leader_acquired`, `leader_lost`, `class_claimed`, `reconcile{kind,namespace,name,result,duration_ms}`, `ledger_allocated{set,epoch,generation}`, `ledger_behind_nodes{trigger}`, `leader_released`, `secret_read{result}` (no name, no value), `snapshot_installed`, `source_health_changed{healthy,reasons[]}`, `stream_opened`, `stream_refused{code}`, `stream_closed{code}`, `apply_result{status,error_codes}`, `status_written`. Fields are namespaces, names, UIDs, generations, hashes (hex), counts and codes, never object bodies, snapshot payloads, certificate PEM, tokens or `ApplyError.message`.
Metrics (Prometheus text on the health port, `GET /metrics`, cluster-internal only; every label is a closed set or a configured set name, at most 200 sets, never a node id or a Gateway free-text field; the controller keeps its series under 1024 as the node does, and a test counts them with 200 sets): `gateway_controller_info{version,gatewayd_version}`, `_leader`, `_source_healthy`, `_source_unhealthy_reason{reason}`, `_informer_synced{resource}`, `_informer_objects{resource}`, `_foreign_gateways`, `_watch_restarts_total{resource,reason}`, `_relists_total{resource}`, `_queue_depth`, `_queue_retries_total`, `_queue_dropped_total`, `_reconcile_duration_seconds` (histogram), `_reconcile_errors_total{reason}`, `_ledger_cas_conflicts_total`, `_ledger_behind_nodes_total{trigger}`, `_leader_releases_total`, `_secret_reads_total{result}`, `_tls_secrets_loaded`, `_snapshots_installed_total`, `_streams_open`, `_streams_refused_total{code}`, `_apply_results_total{status,code}`, `_status_writes_total{kind,result}`, `_ownership_conflicts_total`, `_node_superseded_total`. Probes: `/health/live` 200 while the loop runs; `/health/ready` 200 when informers are synced, the claim is held (or this replica is a standby that has synced), the ledger and Lease exist and the validator is runnable, else 503 with `reasons[]` from a closed list (`api_unreachable`, `crd_missing:<resource>`, `crd_version_unsupported`, `class_claimed`, `ledger_unavailable`, `lease_missing`, `validator_unavailable`, `informer_overflow`, `config_invalid`). Controller readiness describes the process, not leadership, and never gates the data plane's readiness: the data plane's is its own `/health/ready`.

## 16. Packaging: K1 versus K4

**K1** ships what an engineer needs to run the preview and what the tests need: the controller and data-plane images (Dockerfiles), the base manifests of §14 with `kustomization.yaml` (plain `kubectl apply -k`), a sample Gateway and GatewayClass (the existing example), and a runbook `docs/runbooks/kubernetes.md` (install, certificates, per-pod identity, failure behavior, upgrade order, fence and takeover). **K4** owns Helm (`deploy/helm/`), multi-namespace install, upgrade and uninstall tests, address provisioning and the conformance harness (plan K4 files). Reason: a chart freezes values and naming before K2 and K3 add watched resources and RBAC; K1 manifests are meant to change. Working choice O14.

## 17. Security

| # | Threat | Control |
|---|---|---|
| T1 | Secrets in logs, status, metrics or errors | No object bodies logged; fixed field list (§15); status messages built from codes and field pointers, never user strings; a canary test puts a marker string in every user-controlled field of a Gateway (annotations, listener names, hostnames) and in a TLS Secret's value, and greps all log lines, metrics, statuses and the ledger (the NFR-08 evidence for the controller) |
| T2 | Controller compromise reads cluster Secrets | the controller can `get` only the Secrets named in the Role (the TLS Secrets the operator allowed, §14), never list them, and cannot read any other Secret in the cluster; its own server key and client CA are mounted files |
| T3 | Wide read or write access to the cluster | per-namespace Roles, `resourceNames` where the API allows, no cluster-wide pod or Secret access; known residuals: `patch` on a named GatewayClass covers its whole object, `gateways/status` patch is namespace-wide in watched namespaces (§14 note 1) |
| T4 | A resource author influences the data plane beyond intent | the set mapping, listener mapping and node authorization are the operator's config, not Gateway content; K1 ignores `allowedRoutes` and has no routes; a Gateway cannot change an address, a port or another set's config (the K1 slice of NFR-20) |
| T5 | A Gateway names a class of another controller, or claims ours without mapping | steps 2 and 3 of §9.5: not ours, ignored; not mapped, `Accepted=False` and no set |
| T6 | Rogue node or stolen identity | mTLS to the operator's CA, exact SAN, authorization by live pod (§11.2), one stream per id with supersede (so a stolen identity is visible as `node_superseded`), short-lived per-pod certificates where the provisioner allows (O5), certificate expiry closes the stream (C2) |
| T7 | Stale or replayed configuration | fencing on `(source_id, epoch, generation, sha)` at the node; write-ahead ledger; payload digest check |
| T8 | A controller that cannot reach the API keeps the old authority alive | source lease (§11.3): silence, then `config_stale` after the lease |
| T9 | Two controllers publish different content under one generation | a single serving leader; allocation by CAS on the ledger |
| T10 | Document injection into `gatewayd check` | argv list, no shell, private temp dir, size and time caps, output never logged |
| T11 | Denial of service through event storms or foreign objects | dedup queue, per-key backoff, store caps counting only own-class Gateways (foreign ones are counted, not stored), queue cap, relist rate limit |
| T12 | Controller image and pod hardening | non-root, read-only root, drop ALL, `RuntimeDefault` seccomp, no host namespaces, no service account token for the data plane (`automountServiceAccountToken: false`, which never calls the API) |
| T13 | Information leak about other namespaces | K1 lists only configured namespaces and writes nothing outside the set config; the existence of unauthorized targets is a K2/K3 topic and the K3 error rule applies there |
| T14 | A private key leaks from the controller or on the way | values only in memory (`RLIMIT_CORE` 0), never in a log line, metric, status, event, ledger value, error text or the per-secret digest; the only channel is the existing mTLS stream, to nodes authorized by live pod and listing `secret_bundle`; the node holds them in memory only and never caches them (E2 §9.4); the canary of T1 includes a marker inside the key value and greps every output including the ledger ConfigMap and the node's cache directory |

## 18. Testing strategy

### 18.1 Levels

1. **Unit (pytest, no network).** Queue (dedup, dirty-while-processing, per-key backoff with a fake clock, caps), informer state machine on scripted event streams, adapter and canonical bytes, determinism, ledger CAS logic, ownership checks, source-health state machine, status condition builder, config validation, redaction canary. Fast; runs on every platform.
2. **Fake API server.** An in-process asyncio HTTP server (`tests/fake_kube.py`) that implements only the verbs of §4.5 with `resourceVersion` semantics, list pagination, watch with bookmarks and timeouts, injected 410, injected disconnects and silent stalls, status subresource, update and patch preconditions (409), 403/404 injection, and a controllable clock. It is a test double for our own client, not a Kubernetes implementation, so its semantics are checked against a real API server in level 3.
3. **`kind` integration on Linux.** A real API server and real pods: controller (2 replicas) and data-plane pods (real `gatewayd` image). Used also as the contract test of the fake server: a small set of API-semantics tests runs against both.
4. **Existing suites as regression.** The control-plane and node suites run in CI as before; K1a's extraction is proven by them passing unchanged.

`envtest` (kube-apiserver and etcd binaries without nodes) is not chosen: it adds binaries and Go-oriented harness assumptions for little over `kind`, which also gives the pod and readiness behavior K1 needs. If `kind` cannot run in some environment, envtest is the fallback for the API semantics tests only (V8).

### 18.2 The plan's checkboxes, as tests

| Plan K1 checkbox | Test |
|---|---|
| enqueue deduplication | `test_watch_queue.py`: N events for one key run once; an event during processing runs once more; distinct keys are independent |
| rate-limited retry | same file: failures back off 1, 2, 4 ... 300 s with jitter bounds on the fake clock; success resets; a flood of failures does not starve other keys |
| watch 410/relist | same file against `fake_kube`: resourceVersion expiry mid-watch gives a relist, a diff, enqueues for changed and deleted keys, and the store is never half-replaced; a 410 during relist restarts the relist |
| leader failover | `test_leader.py` (fake clock, skewed `renewTime`) and `tests/kubernetes/test_k1_failover.py` (`kind`): graceful stop (Lease released), crash and hard loss of the leader, a standby holds the Lease within 20 s (within a few seconds after a graceful stop), the ledger continues, no generation repeats; K1-3b for a rolling update |
| source ownership conflict | `test_ownership.py`, `test_k1_ownership.py`: second installation does not serve (class claim, including a simultaneous start); `source: "kubernetes"` node refuses a `control-plane:` snapshot and a `control-plane` node refuses `kubernetes:`, from the stream and from the disk cache; duplicate or overlapping `sets[]` exits 2; two Gateways of different classes never share a set |
| DP Deployment and Service explicit | `test_k1_lifecycle.py`: apply `base/`, a GatewayClass creates no Service or workload, nothing outside the manifests is created |
| Kubernetes config adapter and distributor without the database | `test_adapter.py`; `test_k1_lifecycle.py` asserts the controller pod has no database setting and starts without PostgreSQL in the cluster |
| two controller replicas on a test cluster | `test_k1_failover.py` |

### 18.3 Unit and fake-server cases beyond the checkboxes

Source health: each condition of §11.3 flips health and the leader sends nothing within one tick; a relist of under 15 s does not flip it. Ledger: concurrent allocation from two writers yields distinct generations; a deposed leader's write fails; a deleted entry is reseeded above the clock and above reported epochs; a restored older entry is raised by `Hello` data; **a reset while leader and node keep running** is detected by each of the three triggers on its own (a CAS conflict whose re-read entry is below the leader's last write, a node's last reported revision above the entry, and a NACK `EPOCH_STALE`, `GENERATION_STALE` or `GENERATION_CONFLICT` for a leader-allocated revision) with no `Hello` in between; a reported epoch more than a day above the clock is refused; a lease change allocates a new generation with equal content. Leadership: a standby refuses `Hello` with `not_leader`; losing the Lease closes all streams. Authorization: pod delete closes the stream within 1 s; a certificate of a pod that does not exist is refused; `Hello.node_id` mismatch; a StatefulSet name that breaks the node-id regex fails `check`; **two sets whose StatefulSets have the same name in different namespaces fail `check`** (`test_ownership.py`: node ids are global, S1), as do two Gateways mapped to one set and two entries for one Gateway; a terminating pod keeps its stream until its `DELETED` event. TLS Secrets: shape checks (one key, PEM blocks, sizes), a name outside `tls_secrets`, a 403, a Secret in another namespace, two HTTPS listeners on one address, `secrets_sha256` changes on rotation and not otherwise, ids and versions are stable for equal content, and a value never appears in any output (canary). Caps: 501 own-class Gateways give `LimitExceeded` for the excess and a healthy source; 10,000 foreign Gateways change nothing but a gauge. Status: `Programmed` only after ACK (or `Hello`) of the current generation; quiet cluster writes nothing; two reconciles are idempotent; `observedGeneration` follows; new leader holds the old condition for the grace. CRD missing is not an empty list. Redaction canary. Config schema negative tests. Series count under 1024 with 200 sets.

### 18.4 `kind` scenarios (`tests/kubernetes/`)

The data plane in these tests is a StatefulSet with the test-CA per-ordinal identities of O5(b); the test certificates are valid for 24 h, so no identity rotation falls inside a run (a `subPathExpr` mount does not receive updates, §11.5).
- **K1-1 lifecycle.** Install `base/`; GatewayClass `Accepted`; Gateway `Accepted`; the data-plane pod becomes ready only after the ACK; `Programmed=True`; a request to the mapped listener answers 404 (empty table); the controller has no PostgreSQL. Run once with the pod's stream landing on each replica (force the first connection to the standby by stopping the leader's readiness for the node's first attempt, or by repeating until both orders have occurred), to show a node that first meets the standby ends on the leader and `Programmed` is still `True`.
- **K1-2 change.** Edit `defaults` in the controller config and restart the controller: a new generation is allocated, ACKed and `Programmed` stays `True` with the new generation; no generation repeats across the restart. Add a Gateway listener: the node NACKs `RESTART_REQUIRED`, status says so, a rolling restart of the StatefulSet applies it.
- **K1-3 failover.** Graceful: delete the leader pod; the Lease is released and a standby holds it within 5 s, and in any case within 20 s (NFR-13 asks 30 s). Crash: `kubectl delete pod --grace-period=0 --force` on the leader; a standby holds the Lease within 20 s. **Hard loss:** pause or stop the `kind` worker container that runs the leader (the address then stops answering; V7 confirms that a stopped container behaves as a silent address, not a refusal) and record, from the node's connection log, T0, the attempts, which of them hit the dead address, and the time of the first message on the new stream. The test asserts what is deterministic and does not assert the dice: (1) the new leader holds the Lease by T0 + 27 s; (2) the node's attempts follow its contract (the first at T0 + 30.5 to 31 s, each dead attempt ending 15 s after it started, the next one after the backoff of §11.3), so the reconnect time is at most `T0 + 31 + 15k + (2^(k+1) − 2) + 2` seconds for k dead picks (without the tolerance: 48 s for k = 1, 67 s for k = 2, 90 s for k = 3); (3) a run with k ≤ 1 shows no `config_stale`, a run with k ≥ 2 shows 503 `config_stale` from T0 + 60 s that ends at the first message of the new stream, and in no run does the node serve beyond its lease; (4) the data plane is ready again without a restart. The distribution of k and the stale seconds over the repetitions (at least 8 hard-loss runs in the nightly job, one in the per-change job) is recorded with hardware and versions; a breach of the 60 s lease is an expected, documented outcome (about one run in four, §11.3), not a test failure. Delete a data-plane pod and assert reconnect and readiness.
- **K1-3b rollout.** `kubectl rollout restart` of the controller Deployment with one connected node and a published Gateway: assert no `config_stale` at any point, `Programmed` stays `True` (or returns within `ack_grace` of the new leader), no generation repeats, every old leader released the Lease (`leader_released`), and record the longest interval without a serving leader.
- **K1-4 partition.** Block the controller pods' route to the API server with a firewall rule on the `kind` node (`iptables`; stopping the API server container is not enough, because the kubelet restarts the static pod within seconds), assert source unhealthy, streams closed, the data plane answers 503 `config_stale` after the lease, and returns to ready after the rule is removed, with no new generation needed.
- **K1-5 CRD removal.** Deleting a CRD deletes its objects, so the stores receive `DELETED` events for every Gateway. Assert `crd_missing`, that no empty configuration is published and no ledger entry is dropped (the entries stay for the 24 h retention, §8.3), that the lease lapses and the data plane answers 503 `config_stale`; then reinstall the CRD, re-apply the Gateway within the retention window and assert that the epoch continues and no generation repeats.
- **K1-6 ownership.** Second controller installation in another namespace (class claim, also started simultaneously with the first); node with the wrong source; the ledger entry deleted and restored to an older value while a node runs (S7a, S7b).
- **K1-7 RBAC.** Only the shipped rules; negative `can-i`.
- **K1-8 limits.** 10,000 synthetic Gateways of a foreign class and 2000 foreign pods in the namespace but outside the label selector: stores stay under the memory limit and health is unchanged; 501 own-class Gateways: `LimitExceeded`. Memory is measured with the `gatewayd check` children running.
- **K1-9 canary.** Marker strings in Gateway fields and inside a TLS Secret's key value never appear in logs, metrics, status, the ledger, the controller's or a node's output, or the node's cache directory.
- **K1-10 HTTPS.** With E2a in the data-plane image: a TLS Secret named in `tls_secrets` and a Gateway with an HTTPS listener give `Accepted=True` and, after the ACK, `Programmed=True`; a TLS handshake to the mapped listener presents the Secret's certificate; the pod's cache directory holds no secret; a node restarted while the controller is stopped waits with `no_snapshot` for an HTTPS revision and serves an HTTP-only one from cache. Rotate the Secret: a new generation with equal document bytes is allocated and ACKed; the new certificate is served after a hot apply, or after `RESTART_REQUIRED` and a rolling restart, as E2a ships (§1.2). A reference to a Secret outside `tls_secrets`, to another namespace, or to an invalid Secret gives `Accepted=False/ListenersNotValid` and keeps the previous generation. An image without `secret_bundle` shows the node `incompatible` and keeps its old configuration.

### 18.5 Environment and evidence

`controller.yml` runs levels 1, 2 and 4 on `ubuntu-24.04`; its path filters are `python/controller/**`, `python/distributor-core/**`, `contracts/proto/**`, `contracts/config/**`, the Rust paths that change in §11.4 and the workflow itself, and it installs the core as a sibling package after the hash-locked requirements (§4.3). `control-plane.yml` gains `python/distributor-core/**` in its path filters and the same install step, because K1a changes what the control plane imports. `kubernetes.yml` runs the `kind` scenarios on `ubuntu-24.04` (Docker is on the runner image); an `ubuntu-24.04-arm` leg, as `rust.yml` already uses, covers NFR-07 for the controller and data-plane images if the `kind` node images allow it (V7). The Definition of Done requires these jobs green on Linux. Local runs on a developer machine with Docker are a supplement and are recorded under `docs/evidence/` with commands, versions and commit (the style of `docs/evidence/console-u3-managed/`), not a replacement. A missing prerequisite fails the run; nothing is skipped silently. The `NetworkPolicy` file is covered only by a job that installs a network plugin that enforces it (V12); otherwise it is documented and not claimed.

## 19. Requirements traceability

| Requirement | K1 contribution | Test / evidence | Remaining and matrix row |
|---|---|---|---|
| FR-20 (controller handles GatewayClass, Gateway, HTTPRoute, GRPCRoute, Service, Secret, ReferenceGrant) | GatewayClass and Gateway; controller and data-plane lifecycle; `Pod` metadata for authorization; the TLS `Secret` an HTTPS listener names, same namespace and operator-allowed only | §18.2, K1-1, K1-10 | the other kinds, and Secrets beyond the named ones: K2, K3. Matrix row FR-20 already lists K1, K2 |
| FR-05 (downstream HTTPS, ALPN, certificate change) | a Kubernetes-owned HTTPS listener with a certificate from a Secret, rotation by new generation | K1-10 | contribution only: the node-side evidence is M1's and E2a's; no matrix row change |
| FR-21 (attachment, cross-namespace permission, revocation) | none | n/a | K2, K3 |
| FR-22 (status and `observedGeneration` separate accepted, valid, active) | `Accepted`, `Programmed` at set level, ACK-based; `observedGeneration`; no invented status | `test_status.py`, K1-1 | listener and route status: K2. The matrix row lists K2 only; K1 is added to it (§25) |
| FR-23 (K8s-native source of truth, no CP database, no dual edit) | no PostgreSQL; ownership at four layers; duplicate ownership refused | `test_ownership.py`, K1-6, K1-1 | route source: K2. Row lists K1, K2 |
| FR-47 (controller failover, no stale generation, no revived revoked access) | Lease, ledger write-ahead, one serving leader; no generation repeats | K1-3, `test_ledger.py` | HA of the data plane: E9; distributor HA of the control plane: E9. Row lists K1 |
| FR-25 (K8s read-only in the console) | defines the read-only data and the owner badge contract (§7.6) | none in K1 | U4 |
| FR-41/NFR-15 (source owner per environment, no cross-environment leaks) | owner recorded and enforced per set; a Secret reaches only the nodes of its own set, never another environment | `test_k1_ownership.py` | E7 promotion artifacts |
| FR-64 (Ingress controller profile) | only the Gateway-independent parts: class ownership, namespace RBAC, API outage and pod authorization handling | K1-4, K1-7 | Ingress itself: R3. Row lists R3, K1, K3 |
| NFR-07 (Linux amd64/arm64 build and smoke) | controller and data-plane images and the `kind` suite are Linux; amd64 required, arm64 where V7 allows | §18.5 | release packaging |
| NFR-08 (no credential or personal data in logs/metrics) | redaction canary T1/K1-9 for the controller | `test_k1_*` canary | row lists V7, H1; K1 is added |
| NFR-09 (converge 10 s, revoke 5 s) | pipeline and p95 2 s bound for the change-to-snapshot leg; no route revocation yet | K1 latency test | K3 measurement; row lists K3 only |
| NFR-13 (controller leader recovery ≤ 30 s) | Lease timings (§8.4) and the hard-loss measurement | K1-3 | with the E9 profile; row lists E9, C3, H1, so K1 is added |
| NFR-17 (provider event storm, API outage, expiry) | queue, relist, source lease behaviors for the K1 resources | K1-4, K1-5, `test_failure_modes.py` | R3 resources, K3; K1 is added |
| NFR-20 (hostile labels, namespace isolation) | the K1 slice: T4, T13, no cross-namespace effect | `test_k1_rbac.py` | R-scope |
| ACCEPTANCE_MATRIX rows that list K1 today: FR-20, FR-23, FR-47, FR-64 | evidence above; the FR-23 row requires "duplicate source ownership ditolak" | | |

ADR-004 says every adapter produces the same versioned runtime IR. K1 emits the native document (D5), and the new ADR of §25 states that and names K2 as the switch to `gateway.runtime/v1alpha1+json`, so ADR-004 is not left contradicted.

## 20. Conflicts between documents and code

| # | Conflict | Resolution |
|---|---|---|
| C-1 | The plan calls the C2 distributor a "library" usable "tanpa repository PostgreSQL"; the code is a database-bound service (`Distributor(settings)`). | §4.3: extract a core; K1a. |
| C-2 | `control.proto` says the runtime IR format is for K1; the plan builds the IR in K2 and TD §4 says "M1 hanya menghasilkan subset forward". | K1 sends native JSON; comment corrected; IR with K2. |
| C-3 | TD §13 says a heartbeat must not extend the lease; the node and `managed.md` say any message is contact. | Moved to the sender (§11.3): no messages while unhealthy. No node change. |
| C-4 | TD §13 lease 60 s versus C3's floor of 1800 s for `max_stale_seconds` and the proto comment "at least 1800". | The floor is a control-plane rule (`set_policies` CHECK, `set_policy.py`). The node accepts any value; the proto comment is clarified. K8s sets must not reuse `set_policies`. |
| C-5 | TD §13 says the mapping is by "Gateway UID" and nodes come from "a list in the bootstrap". UIDs change on re-creation; a list cannot follow pods. | §7.2 stable derived id; §11.2 live pod authorization. |
| C-6 | PRD/TD/plan/ADR-007 say "DP Deployment"; C2 allows one stream per node id and a Deployment's random pod names plus rolling surge make identities unstable. | §11.5: a StatefulSet in K1; ADR-007 gets a pointer in the new ADR (O5). |
| C-7 | Native schema needs ≥ 1 route and ≥ 1 backend; a Gateway with none must be representable. | §10.3, O4. |
| C-8 | `docs/PROJECT_STRUCTURE.md` lists `.github/workflows/python.yml`; the repository has one workflow per component and the plan names `kubernetes.yml`. | K1 adds `controller.yml` and `kubernetes.yml`. |
| C-9 | TD §2 baseline is CPython 3.13; `pyproject.toml` of the control plane says `>=3.12`. | Controller follows the repository (`>=3.12`), CI pins the interpreter. |
| C-10 | The plan's K1 file list omits the shared core, the ledger, the class claim, the adapter and the node changes; the plan puts the partition test in K3 and status in K2. | §1.1 and §25 list the moves and the plan edits. |
| C-11 | `ACCEPTANCE_MATRIX` FR-23 says "duplicate source ownership ditolak" without saying where. | §7.3 defines four layers and the tests. |
| C-12 | `README.md` says a ConfigMap-volume config symlink swap needs a restart for `gatewayd`; irrelevant for managed pods (the bootstrap is read at start and snapshots are not files), but easy to misapply. | Documented in the runbook: the data-plane bootstrap is not hot-reloaded. |
| C-13 | ADR-004 says every adapter emits the same runtime IR. | §19 last paragraph: K1 native, K2 IR. |
| C-14 | The plan puts TLS Secret handling in K3; E2 §9.5 notes that a K1 rule of no Secret reads would have forced mounted files, and leaves the choice between filling `Snapshot.secrets` and mounting files to K1. | Owner decision O13: HTTPS is in K1 through E2a, D11 is replaced (named Secrets only, §10.6), and the E2 sentence is updated when K1 is implemented (§25). |
| C-15 | E2a fills `Snapshot.secrets` from control-plane tables that do not exist in Kubernetes-native mode; E2 §17 gives that mode no credential sets. | K1's adapter supplies the `SecretMaterial` list through `SnapshotSource` (§4.3, §10.6); E2b to E2d are not K1 prerequisites (§1.2). |

## 21. Decomposition

Four parts, in this order; each ends green and independently reviewable.

| Part | Delivers | Tests | Depends on |
|---|---|---|---|
| **K1a: distributor core extraction** | `python/distributor-core`, the four interfaces and the optional `SecretProvider` (a snapshot carries sealed pins; the provider opens them when a message is built), the push model of change notification, control plane switched to it, shared generated proto (`gen_proto.sh` and the CI drift step edited), the immediate-first-heartbeat option, nothing user-visible | the whole control-plane suite unchanged; unit tests of the core with in-memory doubles | main with E2a merged |
| **K1b: controller skeleton** | `python/controller` (`kube`, `watch`, `queue`, `leader`, `settings`, `health`, `metrics`, `logs`), `fake_kube`, config schema, Dockerfile, `controller.yml` | `test_watch_queue`, `test_leader`, fake-server cases | none (parallel to K1a) |
| **K1c: ownership, ledger, adapter and node changes** | `ledger`, `ownership`, `adapter`, `tls_secrets`, `validate`, `distribution`, `status`, `reconcile`; node `source`, `kubernetes_source`, `SOURCE_KIND_MISMATCH`, cache path; the empty-table compiler change (O4); proto comments | `test_ledger`, `test_ownership`, `test_adapter`, `test_tls_secrets`, `test_distribution`, `test_status`, `test_failure_modes`, node tests | K1a, K1b, E2a |
| **K1d: manifests, `kind` suite, runbook** | `deploy/kubernetes/base`, `Dockerfile.controller`, `tests/kubernetes/*`, `kubernetes.yml`, `docs/runbooks/kubernetes.md`, recorded measurements, plan and matrix updates | §18.4 scenarios including K1-3b and K1-10 | K1c |

K1 as a whole starts after E2 (§1.2); K1b may run in parallel with E2a. After K1a nothing changes for users; after K1c a controller and a node can interoperate in tests; after K1d an operator can install the preview. K2 starts when K1c is merged (it needs the adapter and ledger), not when K1d is.

## 22. Risks

| # | Risk | Mitigation |
|---|---|---|
| R1 | The extraction in K1a is larger than expected because C3's rollout logic is interleaved with the stream loop | Time-box it; the fallback (a copy) needs the owner's confirmation because it recreates two distributors; the control-plane suite is the safety net |
| R2 | A Python Kubernetes client we write has subtle watch bugs | Contract tests against a real API server in `kind` (§18.1); fallback to a maintained library behind `KubeApi` (V9) |
| R3 | Standbys refusing `Hello` lengthens failover for nodes that land on them | Measured in K1-3; options B and C in §8.2; the lease value is configurable |
| R4 | One ConfigMap ledger limits the set count and rewrites itself per generation | `max_sets` 200; measured in K1d; per-set ConfigMaps if it bites (O9) |
| R5 | HTTPS in K1 depends on E2a, which is specified but not built, and on its rotation outcome (hot callback or restart) | K1 is sequenced after E2 (O13); K1b is independent; K1-10 runs against whichever rotation E2a ships; if E2a slips, shipping K1c with HTTPS listeners `Accepted=False` and the Secret slice after it is a fallback that needs the owner's confirmation |
| R6 | A stolen per-pod certificate impersonates a live pod; option (b) keeps all keys in one Secret | Short lifetimes where the provisioner allows (O5), supersede visibility, a CA scoped per cluster; a stronger bind (certificate to pod UID) is later work |
| R7 | The 60 s lease is breached by about one hard node loss in four with two replicas: the node's 15 s connect timeout and backoff to a dead endpoint put the reconnect at 62 to 63 s when two picks in a row are dead (§11.3) | Recorded, not asserted, in K1-3; `source_lease_seconds` 90 to 120 s, option C of §8.2, or a shorter node connect timeout later; documented in the runbook |
| R8 | A silent API stall keeps the source "healthy" up to the 65 s read deadline, longer than the lease | The Lease renewal (every 2–10 s) is the probe and fails when the API stalls; the residual for a watch that stalls while Lease writes work is stated as a known limit |
| R9 | The compiler change of O4 touches V1 | Scoped to the Kubernetes source (decided, O4) so file and managed sources keep rejecting empty tables; tests in K1c |
| R10 | Gateway API v1.7.0 details (reasons, fields, validating policies) differ from what is assumed here | V1 to V4 before the plan is written |
| R11 | A ledger reset by a GitOps tool or a restore | Recovery from `Hello` (§8.3), annotations on the object, `fence` for the clock case |
| R12 | Pod read access exposes pod specs, which can carry secret literals, to the controller | Namespace-scoped, read-only, metadata requested; keep secret literals out of the data-plane namespace; a static list is the alternative |
| R13 | Two installations or a hand-edited annotation defeats the class claim; a claim of a dead installation blocks serving until `takeover` | Advisory by design (§7.3); data-plane layers 2 and 3 remain; runbook step |
| R14 | Memory of informers and `gatewayd check` children in large clusters | Trimmed objects, own-class store, caps, overflow behavior; measured in K1-8 |
| R15 | A hard-lost leader's node leaves a dead endpoint in the Service for tens of seconds, and each attempt that reaches it costs the 15 s channel timeout and a backoff step | Part of the K1-3 hard-loss measurement and of R7; option C removes it |
| R16 | E2a may ship without the certificate callback (E2 O1), so a certificate rotation needs a rolling restart of the data plane | Reported as `Pending`/"restart required"; K1-10 covers both outcomes; the runbook says which applies |
| R17 | The controller process holds TLS private keys in Python memory, with no zeroization and no `mlock` | Named Secrets only; `RLIMIT_CORE` 0, read-only root, `RuntimeDefault` seccomp; runbook says to disable swap or encrypt it; the residual is accepted for the preview and stated in the preview's feature matrix |

## 23. Decisions for the owner

O1, O3, O4, O7 and O13 are **decided** by the owner (2026-12-24) and the rest of this spec is written on them. The other items are **working choices**: the spec assumes them, and each states what changes if the owner chooses otherwise.

| # | Decision | Options | Status, choice and consequence |
|---|---|---|---|
| O1 | Language of the controller | Python (reuses the only distributor that exists); Rust with kube-rs | **Decided (owner): Python.** Consequence: a second Python service and a `gatewayd` binary inside the controller image (built from the same commit as the data plane). Rust would need a second distributor server and an ADR. |
| O2 | How the controller reuses the distributor | Extract `python/distributor-core` (K1a); import the control-plane package; copy and diverge; share a node registry with the control plane | **Working choice: extract.** Consequence: K1a edits the shipped control plane and its CI (proto generation, drift check); the fallback copy needs the owner's confirmation because it creates two distributors. No registry sharing in K1. |
| O3 | Wire identity of the Kubernetes source | New `kubernetes:<set_id>` source kind with a bootstrap `source` field, capability and NACK code; or reuse `control-plane:<set_id>` and change nothing on the node | **Decided (owner): new source kind** (reusing the prefix defeats the ownership refusal FR-23 asks for). Consequence: a node change and an upgrade order (the data-plane image first, because the bootstrap schema is closed). |
| O4 | An empty route table | (a) Relax `routes`/`backends` minimum for the Kubernetes source only, through a compiler context; (b) relax for every source; (c) publish only when a route exists | **Decided (owner): (a).** Consequence: a V1 compiler change (context threaded through parse and check), a documented fact that a schema-only validator rejects a Kubernetes-source document, and the control plane keeps rejecting empty publishes. (b) is simpler but lets the control plane and console publish an empty configuration; (c) makes K1 untestable end to end. |
| O5 | Data-plane workload and per-pod identity | StatefulSet with per-ordinal certificates in one Secret (dev and `kind`), per-pod provisioner path (production, after V6); Deployment with a static node list; controller-issued certificates | **Working choice: StatefulSet; per-ordinal Secret for dev/`kind`, a per-pod provisioner as the documented path.** Consequence: ADR-007's "Deployment" wording changes to StatefulSet; a highly available data plane in K1 is only as good as the issuance path (all keys in one Secret in the dev shape); a Deployment with one shared certificate is unsupported. |
| O6 | The source lease | 60 s via `max_stale_seconds`, sender-side rule, configurable; or a longer default (90–120 s); or change the node so heartbeats do not count | **Working choice: sender-side rule, 60 s default (TD/NFR-17), measured on a hard loss in K1-3.** Consequence: an API outage, a controller restart or a failover that lasts about a minute turns every data-plane pod unready (503 `config_stale`) by design; and with two replicas about one hard node loss in four breaches 60 s by a few seconds, because of the node's 15 s connect timeout and backoff (§11.3). The remedy is a default of 90 s (two dead picks) or 120 s (three), or option C of §8.2; a longer lease trades fewer outage windows for a longer window of possibly stale configuration. No node change. |
| O7 | Who serves streams | (A) leader only, standbys refuse; (B) every replica serves with ACK state shared; (C) leader only plus a leader-pointing Service | **Decided (owner): A.** Consequence: failover for nodes takes the Lease gap (about 17 s on a crash, a few seconds after a graceful stop because the Lease is released) plus reconnect attempts that may first meet the standby; status and ACK state stay in one process. B or C only if K1-3 shows the margin is not enough. |
| O8 | Default RBAC scope | Per-namespace Roles plus a small ClusterRole for classes; or one cluster-wide ClusterRole | **Working choice: per-namespace.** Consequence: one Role and binding per watched namespace and per data-plane namespace. The residual that a Role on `gateways/status` is namespace-wide (it cannot be restricted to names without dropping `NotMapped`) is O12's second option and T3. |
| O9 | Ledger store | One pre-created ConfigMap; a custom resource; one ConfigMap per set (needs `create`); create the ConfigMap at runtime | **Working choice: one pre-created ConfigMap.** Consequence: 200-set cap and whole-object rewrite per generation; a GitOps tool can reset it, which recovery (§8.3) and annotations mitigate. |
| O10 | Set identity and epoch | Stable id derived from `(cluster_id, namespace, name)`, epoch seeded from the clock, automatic recovery from node `Hello` data; or the Gateway UID as id with epoch bump on re-creation | **Working choice: stable id, clock-seeded epoch, automatic recovery.** Consequence: re-created Gateways continue the same history within 24 h; a clock stepped back by more than a day needs the manual `fence --epoch`. |
| O11 | Test infrastructure and CI | `kind` plus a fake API server, CI-run, local runs as a supplement; or add envtest | **Working choice: `kind` plus fake server, executed by `controller.yml` and `kubernetes.yml` on Linux.** Consequence: CI runtime for `kind`; arm64 only where the node images allow it; `NetworkPolicy` is claimed only with an enforcing plugin. |
| O12 | Status in K1 | Write `GatewayClass` `Accepted` and Gateway `Accepted`/`Programmed` at set level, including `NotMapped` for unmapped Gateways (needs `gateways/status` patch in the watched namespaces); or the same without `NotMapped` and with name-restricted patches; or defer all status to K2 | **Working choice: write them, including `NotMapped`.** Consequence: this moves part of K2 into K1; the controller may patch the status of any Gateway in a watched namespace (it never does for other controllers' Gateways); an ownership conflict and an unsupported listener are visible in K1. |
| O13 | HTTPS in K1 and the order against E2 | (a) HTTPS from K1 through the secret transport of E2a, K1 sequenced after E2; (b) reject HTTPS in K1 until K3; (c) map operator-mounted certificate files from the Gateway | **Decided (owner): (a).** Consequence: K1 reads the named TLS Secrets (D11, O17); the core and the adapter carry a secret bundle; K1a starts after E2a, K1c and K1d wait for it; K1-10 and the canary cover it; the preview serves HTTPS listeners with certificates that live in controller memory (R17); the sentence of E2 §9.5 about K1 is updated (§25). |
| O14 | Packaging in K1 | Plain base manifests (Helm in K4); or Helm now | **Working choice: plain manifests.** Consequence: no chart to keep in sync while K2 and K3 add resources and RBAC. |
| O15 | Supported Kubernetes versions | A window (for example the three newest minor versions at plan time) verified in `kind`; or one pinned version | **Working choice: a window of three minors, pinned in the workflow,** chosen when V3 is verified. Consequence: CI cost per version. |
| O16 | Availability policy of the fail-closed lease and of retired sets | 60 s fail-closed lease for every set and 503 for a deleted or re-classed Gateway while its pods keep running; or no lease (a Kubernetes source never goes stale) | **Working choice: fail closed.** Consequence: a deleted Gateway turns its data plane into 503 within a minute (S3), which is the intent (revocation must not depend on a node hearing about it) and overlaps K3's deletion semantics; an outage of the controller or API of about a minute is a traffic outage. |
| O17 | How the controller reads TLS Secrets | (a) `get` on Secrets named per set (`tls_secrets`), RBAC by `resourceNames`, polling or a field-selected watch; (b) `get`, `list` and `watch` on all Secrets of the watched namespaces; (c) no API read: the Secrets are mounted into the controller pod as files | **Working choice: (a).** Consequence: adding a Secret to a set needs a Role change and a config change; the controller cannot list Secrets; (b) is simpler and exposes every Secret in the namespace to a controller compromise; (c) needs a controller restart per new Secret and mounts every key into the controller pod. |

## 24. Pre-coding verification

**Repository facts, as of d0163b6** (`main`):
- No `python/controller`, `deploy/kubernetes` or `tests/kubernetes` exist; the C2 distributor modules and their database imports; `Distributor(settings)` and its `start` hooks; `SetSnapshot.message()` hard-codes `control-plane:`.
- The node envelope accepts only the native payload format and `control-plane:<set_id>` source ids, and the cache load path re-verifies through it; `snapshot_id` and UUID rules; the digest rule.
- Any message resets staleness; the node does not enforce the 1800 floor; the floor is a `set_policies` CHECK in migration 0003; `managed_staleness` and the 19-entry capability list in `serve.rs`.
- Native schema `minItems: 1` for `routes`, `backends` and the matching checks in `structure.rs` called from `parse.rs` without context; `CompileContext` is an empty struct; no `runtime_ir.rs`; listener fields; `restart.rs` makes every listener change restart-required; the managed bootstrap has optional `cache`, `files`, `health` and a closed schema.
- `control.proto` messages and comments; migrations 0001 to 0003 and no source-owner column; `canonical_bytes`; `GatewaydRunner` limits; control-plane dependency pins (`httpx2`, `grpcio`, `protobuf`); the node's reconnect backoff, idle timeout (30 s) and channel timeout (15 s, `client.rs`); the first heartbeat is sent after 10 s in `server.py` today; the `ArgGroup` named `source` in `apps/gatewayd/src/cli.rs`; `compile_bytes` in `apps/gatewayd/src/config_file.rs`; `SECRETS_UNSUPPORTED` in `envelope.rs`; the listener `tls` schema has file paths only.
- Documents: plan K1 to K4 and §1 dependency notes; PRD FR-20 to FR-25, FR-47, NFR-07 to NFR-09, NFR-13; TD §13; acceptance rows and which rows list K1; ADR-004, ADR-005, ADR-007; the example manifest's names; the graceful shutdown of 55 s plus 5 s; the repository's hosted workflows, including an arm64 runner in `rust.yml`.

**Open verification items (V1 to V18), resolved before the implementation plan is written** (the table says what depends on each):

| # | Check | Depends on it |
|---|---|---|
| V1 | Gateway API **v1.7.0** standard channel: that it exists as pinned; the exact `GatewayClass`/`Gateway` fields, the condition types and reasons for `Accepted`, `Programmed` (and listener reasons `PortUnavailable`, `UnsupportedProtocol`), whether `status.supportedFeatures` is required on `GatewayClass`, which spec fields are new since v1.0 (`infrastructure`, `backendTLS`, `defaultScope`) and what the CRDs and any bundled validating policies require of installers | §10.1, §12 |
| V2 | Whether implementation-defined condition reasons (the custom `NotMapped`, `LimitExceeded`, `SourceUnhealthy`, `NoReadyNode`) are allowed and whether conformance checks them; the official reason for "Gateway names an unsupported or unmapped configuration" | §12 |
| V3 | Supported Kubernetes versions of Gateway API v1.7.0 and the version window for O15; deprecations in the `coordination.k8s.io/v1` Lease and watch semantics (bookmarks, watch-list streaming) in those versions | §8.4, §9.1, O15 |
| V4 | The standard-channel list of kinds in v1.7.0 (that `GRPCRoute` and `HTTPRoute` are `v1` standard) for the K2 boundary, and whether a Gateway can be `Accepted` with zero routes without further condition rules | §6 |
| V5 | Lease defaults commonly used for leader election (15 s, 10 s, 2 s) and `leaseTransitions` behavior | §8.4 |
| V6 | cert-manager's CSI driver: whether a per-pod certificate with `zaaf://node/<pod-name>` as a URI SAN can be produced (attribute names, pod variable templating), certificate lifetime, and the key never stored in a Secret | O5, §11.2 |
| V7 | `kind` current stable version and node images for the version window, arm64 support, Docker on Linux runners; how to cut the controller's route to the API server on a `kind` node (`iptables`) for K1-4 | §18.4, §18.5 |
| V8 | Whether envtest binaries are usable from Python without Go, if the fallback is wanted | §18.1 |
| V9 | `kubernetes_asyncio` (or another asyncio client): pinned release, hash-pinnable wheels, watch bookmark and 410 behavior, memory per object; and `httpx2` streaming reads (`aiter_lines` or equivalent), TLS client config from a CA file, and per-request timeouts for a long watch | §4.5, R2 |
| V10 | Pod Security Standards "restricted" profile for the controller and data-plane pods; that `emptyDir` with `medium: Memory` plus `readOnlyRootFilesystem` is accepted with uid 10001 | §11.5, §14 |
| V11 | Whether the API server answers list and watch with `PartialObjectMetadata` for pods and whether `sendInitialEvents` watch-list is available in the version window | §9.2 |
| V12 | `NetworkPolicy` enforcement of the `kind` default network plugin; which plugin a policy-testing job needs | §14, §18.5 |
| V13 | A selectorless Service with a manually managed EndpointSlice pointing at the leader: required labels, `managed-by`, propagation delay | O7 option C |
| V14 | `subPathExpr` with a Secret volume whose `items` map keys to nested paths, so each StatefulSet pod mounts only its own ordinal's files | §11.2, O5(b) |
| V15 | The annotations or policies by which Argo CD and Flux leave a live object's `data` unreconciled | §14 |
| V16 | That a JSON merge patch carrying `metadata.resourceVersion` acts as a precondition on a `GatewayClass` custom resource | §7.3 |
| V17 | Whether RBAC `resourceNames` lets a service account `list` and `watch` one Secret when the request carries `fieldSelector=metadata.name=<name>` while an unrestricted list is denied; otherwise polling `get` | §6, §10.6, §14, O17 |
| V18 | E2a as merged: the capability name `secret_bundle`, the NACK codes, the field names `certificate_ref` and `private_key_ref`, the `SecretMaterial` fields and `media_type` values, and whether rotation is hot (`certificate_callback`) or `RESTART_REQUIRED` (E2 O1); K1 follows the merged code, not the text of this spec | §1.2, §10.6, K1-10 |

## 25. Out of scope and definition of done

**Out of scope for K1**, beyond §1: route translation and status of any kind below Gateway level; weighted backends and filters; `Service`, EndpointSlice, headless and `ExternalName` handling; `ReferenceGrant`; Secret handling beyond the named TLS Secrets, `TLS` passthrough and client-certificate settings on listeners; `Gateway.spec.addresses` and Service provisioning; a CA or enrollment in the controller; changes to the control plane or its console; HPA, PDB for the data plane, topology spread; Helm; multi-cluster or multi-controller coordination beyond the class claim; native policy CRDs; Ingress; any claim of Gateway API conformance or of NFR-09 compliance.

**K1 is done when K1a to K1d are each done and:**
- the plan's K1 checkboxes have passing tests with no skip for a missing dependency (deduplication, rate-limited retry, 410 relist, leader failover, ownership conflict; explicit data-plane workload and Service; adapter and distributor without a database; two replicas on a `kind` cluster);
- the control-plane suite passes unchanged after K1a;
- `controller.yml` and `kubernetes.yml` are green on Linux, and the `kind` scenarios of §18.4 pass there, with local runs recorded under `docs/evidence/` as a supplement;
- a controller running under exactly the shipped RBAC works, and `can-i` denies Secrets, Events, Namespaces and cross-namespace pod reads;
- the redaction canary finds no marker in any log line, metric, status, ledger value or node cache file, including a marker inside a TLS Secret's key;
- an HTTPS listener from a named Secret is `Programmed` and serves its certificate, and a rotation is applied as E2a ships it (K1-10);
- a rolling update of the controller shows no `config_stale` and releases the Lease at each handover (K1-3b);
- a node of one source kind refuses the other kind's snapshots, in both directions, on the stream and from the disk cache;
- measured numbers are recorded, pass or fail, with hardware and versions: change-to-snapshot p95, leader recovery time, the distribution of reconnect times and stale seconds on a hard node loss, longest leaderless interval in a rollout, controller memory with the synthetic load of K1-8;
- the documentation changes below are made and the branch passes review.

**Documentation and plan changes that accompany K1:** `docs/IMPLEMENTATION_PLAN.md` K1 (file list, decomposition, checkbox evidence; the K3 partition-lease checkbox and the K2 set-level status noted as started in K1; "DP Deployment" becomes a StatefulSet), `docs/PROJECT_STRUCTURE.md` (new packages, manifests, workflows), `docs/TECHNICAL_DESIGN.md` §13 (stable set id, live pod authorization, the sender-side lease, the ledger, the StatefulSet) and §4 (K1 emits native JSON), `docs/ACCEPTANCE_MATRIX.md` rows FR-20, FR-22 (add K1), FR-23, FR-47, NFR-08 (add K1), NFR-13 (add K1), NFR-17 (add K1); K1 is a contribution only, with no matrix row change, for FR-05, FR-25, FR-41/NFR-15, NFR-07, NFR-09 and NFR-20 (§19), and FR-64 keeps R3, K1, K3; `docs/OPERATIONS.md` (managed node `source`, `kubernetes_source`, `SOURCE_KIND_MISMATCH`, the empty-table warning), `docs/runbooks/kubernetes.md` (new), `docs/runbooks/managed.md` (the staleness limit text mentions the Kubernetes source), `docs/adr/DECISIONS.md` (a new ADR for the controller's language, the shared distributor core, the ownership layers, the ledger and the StatefulSet, stating that K1 emits native JSON and K2 switches to the runtime IR; ADR-004 and ADR-007 gain pointers), `2026-12-24-credentials-e2-design.md` §9.5 and §17 (K1 reads named Kubernetes Secrets and fills the bundle itself), `README.md` status table, `examples/kubernetes/README.md`, `docs/DOCUMENTATION_CHANGELOG.md`.
