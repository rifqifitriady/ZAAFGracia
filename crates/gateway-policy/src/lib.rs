//! Native request policies for ZAAF Gracia: RS256 JWT validation against a
//! cached JWKS, and per-node token-bucket rate limits. No Pingora, network
//! or filesystem code lives here: callers pass in request facts, the current
//! time and fetched JWKS bytes, and get a typed decision back.

mod rate_limit;

pub use rate_limit::{Admission, MAX_TRACKED_KEYS, RateLimiter};
