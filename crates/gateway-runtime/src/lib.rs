//! Runtime side of the ZAAF Gracia data plane: immutable snapshots, the
//! capability gate for `serve`, and the Pingora request path.

mod capability;
mod snapshot;
mod weighted;

pub use capability::{
    CAPABILITY_UNAVAILABLE, NOT_ENFORCED, startup_warnings, unavailable_capabilities,
};
pub use snapshot::{ENDPOINT_UNRESOLVED, Snapshot, SnapshotStore, StaleGeneration, Upstream};
pub use weighted::WeightedCursor;
