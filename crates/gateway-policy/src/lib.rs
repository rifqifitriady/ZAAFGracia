//! Native request policies for ZAAF Gracia: RS256 JWT validation against a
//! cached JWKS, and per-node token-bucket rate limits. No Pingora, network
//! or filesystem code lives here: callers pass in request facts, the current
//! time and fetched JWKS bytes, and get a typed decision back.

mod decision;
mod jwks;
mod jwt;
mod policy_set;
mod rate_limit;

pub use decision::{Identity, Rejection};
pub use jwks::{
    EARLY_REFRESH_INTERVAL, JwksCache, JwksError, KeySet, MAX_JWKS_BYTES, MAX_JWKS_ENTRIES,
};
pub use jwt::{Claims, JwtError, JwtRules, MAX_TOKEN_BYTES, bearer_token, validate};
pub use policy_set::{JwksSource, Now, PolicySet, RequestFacts, StateReset, policy_fingerprint};
pub use rate_limit::{Admission, MAX_TRACKED_KEYS, RateLimiter};
