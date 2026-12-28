"""The distributor (C2 spec §7): `gateway-control distributor --config FILE`.

One mTLS gRPC `ConfigurationService.Connect` stream per node. The node is identified by its client
certificate's `zaaf://node/<id>` SAN and scoped by `node_identities`; it receives the newest snapshot
of its deployment set, one unacknowledged snapshot at a time, and answers with ACK or NACK.
"""

from gateway_distributor import PAYLOAD_FORMAT

__all__ = ["PAYLOAD_FORMAT"]
