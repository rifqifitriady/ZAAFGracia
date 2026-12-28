/**
 * True when a request header name, after ASCII lower-casing and with every `_` read as `-`, is
 * `x-zaaf-auth` or starts with `x-zaaf-auth-`. Mirrors `is_reserved_identity_header` in
 * `crates/gateway-config/src/protected.rs`: the gateway sets these headers itself, so no filter or
 * plugin may name one in any spelling.
 */
export function isReservedIdentityHeader(name: string): boolean {
  const normalised = name.toLowerCase().replaceAll('_', '-');
  return normalised === 'x-zaaf-auth' || normalised.startsWith('x-zaaf-auth-');
}
