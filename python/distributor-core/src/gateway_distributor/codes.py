"""Codes the core and its hosts must agree on, in a module of their own so that a host's pure logic can
import them without loading the stream server (gRPC, protobuf, certificates)."""

from __future__ import annotations

# Decision D3 of the C2 design: a snapshot that the node NACKed only with these codes is sent again on
# the same stream. They are gatewayd's managed apply outcomes `Busy`, `Timeout` and `NotReady`
# (`apps/gatewayd/src/managed.rs`); every other code is permanent, `INTERNAL` and `SHUTTING_DOWN`
# included. The control plane's `plan.classify` imports this set for its "do not halt" rule, so there
# is one definition. `CREDENTIALS_PENDING` is the node's answer to a configuration that declares a key set it
# does not hold yet: the host's lane sends the set, and the configuration is offered again.
TEMPORARY_NACK_CODES = frozenset({"RELOAD_BUSY", "PREPARE_TIMEOUT", "NOT_READY", "CREDENTIALS_PENDING"})
