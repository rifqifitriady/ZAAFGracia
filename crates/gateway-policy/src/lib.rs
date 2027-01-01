//! Native request policies for ZAAF Gracia: RS256 JWT validation against a
//! cached JWKS, and per-node token-bucket rate limits. No Pingora, network
//! or filesystem code lives here: callers pass in request facts, the current
//! time and fetched JWKS bytes, and get a typed decision back.

pub mod api_key;
mod authorization;
pub mod base32;
mod client_cert;
pub mod credential_set;
mod decision;
mod identity;
mod introspection;
mod jwks;
mod jwt;
mod policy_set;
mod rate_limit;
pub mod registry;

pub use authorization::Authorization;
pub use client_cert::{
    ClientCertEvidence, ClientCertInfo, ClientCertReason, ClientCertRules, MAX_SANS, SetFailure,
    TrustStamp,
};
pub use decision::{KeyReason, Rejection};
pub use identity::{
    AuthMethod, Identity, IdentityInvalid, IdentityRules, MAX_VALUE_BYTES, MAX_VALUES,
    is_consumer_id, is_slug,
};
pub use introspection::{
    Bearer, Cached, InFlight, Introspection, MAX_CACHE_BYTES, MAX_RESPONSE_BYTES,
    MAX_TOKEN_BYTES as MAX_INTROSPECTION_TOKEN_BYTES, Permit, ResponseError,
    SKEW as INTROSPECTION_SKEW, Settings as IntrospectionSettings, TokenHash, TokenRefusal,
    Verdict, opaque_bearer,
};
pub use jwks::{
    EARLY_REFRESH_INTERVAL, JwksCache, JwksError, KeySet, MAX_JWKS_BYTES, MAX_JWKS_ENTRIES,
};
pub use jwt::{
    Claims, JwtError, JwtRules, MAX_TOKEN_BYTES, Verified, bearer_token, validate,
    validate_verified,
};
pub use policy_set::{
    Attempt, CredentialStatus, Evaluation, JwksSource, KeyHeader, Now, PolicySet, RequestFacts,
    StateReset, UNREADABLE_BEARER, authorization_text, policy_fingerprint,
};
pub use rate_limit::{Admission, MAX_TRACKED_KEYS, RateLimiter};
