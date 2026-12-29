# Runbook: operate the Kubernetes controller

`gateway-controller` serves the Gateways named in its configuration to data-plane nodes (`gatewayd serve --managed` with `"source": "kubernetes"`).
This runbook covers what an operator creates by hand in K1c, how to read the status, and the two recovery actions. Manifests and the `kind` suite are K1d.

## 1. What you create

- A namespace for the controller and the data plane (`gateway-system` below), the ConfigMap `zaaf-gracia-ledger` (empty `data`), the Lease `zaaf-gracia-controller`, and the Gateway API CRDs (v1.7.0).
- A GatewayClass whose `spec.controllerName` is `gateway.example.org/controller`. The controller adds the annotation `gateway.example.org/installation: gateway-system/zaaf-gracia-controller` at its first reconcile.
- A StatefulSet per set (its pods are named `<statefulset>-<ordinal>`; the name has at most 60 characters, which leaves room for a two-digit ordinal, so a set has at most 100 pods) with the labels the configuration names, whose pods run `gatewayd serve --managed BOOTSTRAP`. The node certificate has exactly one URI SAN `zaaf://node/<pod name>`. The bootstrap has `"source": "kubernetes"` and the controller's distributor address.
- A writable `/tmp` for the controller (an `emptyDir` when the root file system is read-only): it writes each document there for `gatewayd check`.
- The Gateway, and one `kubernetes.io/tls` Secret for each certificate its HTTPS listeners name, with the keys `tls.crt` and `tls.key` only. A Gateway may name only the Secrets that its set lists in `tls_secrets`.

## 2. Reading the status

| Condition | Meaning |
|---|---|
| `Accepted=True` | the Gateway was turned into a document that `gatewayd check` accepts |
| `Accepted=False`, `ListenersNotValid` | a listener has a problem; the message names the listener and the code (`certificate_invalid`, `secret_forbidden`, `listener_unmapped`, `listener_conflict`, ...) |
| `Accepted=False`, `Pending`, message `not mapped` | no `sets[]` entry names this Gateway |
| `Accepted=False`, `Pending`, message `limit exceeded` | more Gateways of the class than the controller serves |
| `Accepted=False`, `InvalidParameters` | the Gateway uses a field the source does not carry (the message says `field_unsupported`) |
| `Programmed=True` | a node of the set acknowledged the current revision |
| `Programmed=False`, `Pending` | the revision is installed and no node has applied it yet: no node has ever connected, a connected node has not applied it, lacks a capability (the message names it) or needs a restart. Right after a leader change the controller leaves the condition alone for 30 s |
| `Programmed=Unknown`, `Pending`, message `no ready node` | the Gateway was programmed before and no connected node has reported the current generation |
| `Programmed=False`, `Invalid` | the Gateway is not accepted, the node check refused the document, or a node refused the revision; the previous configuration stays in place |
| `Programmed=Unknown`, `Pending`, message `source unhealthy` | the controller's source is not healthy (Lease, informers, ledger or the `gatewayd` check program), so it sends nothing |

Every reason is one the Gateway API defines; where it has none for the situation the controller uses `Pending` and starts the message with the situation. Readiness (`/health/ready`) lists `class_claimed`, `ledger_unavailable` and `validator_unavailable` when the controller cannot serve for those reasons.

## 3. Another installation holds the class

If the class carries the annotation of another installation, the controller serves nothing of it and reports `class_claimed`. To move the class on purpose, run
`gateway-controller takeover --config FILE --class NAME`; it prints the previous holder. Stop the other installation first: two controllers on one class would each refuse the other's nodes. When the claim turns foreign, the controller closes the streams of that class's sets at once.

## 4. A node is ahead of the ledger

The ledger holds the highest `(epoch, generation)` the controller gave out. If it is lost or restored from an older copy, a node can report a higher revision. The controller notices at the node's Hello, at a conflict on the ledger write or at a `EPOCH_STALE`, `GENERATION_STALE` or `GENERATION_CONFLICT` NACK of a revision it allocated, and recovers on its own by allocating above the highest revision any node reported, as long as the new epoch is at most one day of seconds above the wall clock (beyond that it refuses, logs `ledger_refused` and retries, and only `fence` settles it). A node that reports an epoch more than a day above the clock is counted and logged (`ledger_epoch_refused`) but not remembered, so the set is served again once that node is gone. To do it by hand:

```bash
gateway-controller fence --config controller.json --set gateway-system/public --epoch 1900000000
```

`--epoch` must be above the ledger's current value. The next revision of that set is generation 2 of the new epoch. A running leader meets the fence at its next ledger write or at the resync (10 minutes by default); restart the leader to apply it at once.

## 5. Replacing a set's Secrets

Update the Secret. The controller reads each named Secret every `secrets.poll_seconds` (30 s by default) and sends a new revision when a certificate or key changed; the node applies it without a restart. A Secret that is missing, has other keys or is not a certificate and key pair makes the listener invalid (`certificate_invalid`) and the previous configuration stays in place.
