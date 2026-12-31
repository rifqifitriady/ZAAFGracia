// Generates src/contract/native-config.ts from the shared native config schema.
// Usage: node scripts/gen-types.mjs          (write)
//        node scripts/gen-types.mjs --check  (fail if the committed file is stale)
import { readFileSync, writeFileSync, existsSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { compile } from 'json-schema-to-typescript';

const here = dirname(fileURLToPath(import.meta.url));
const appRoot = resolve(here, '..');
const schemaPath = resolve(appRoot, '../../contracts/config/native-v1alpha1.schema.json');
const outPath = resolve(appRoot, 'src/contract/native-config.ts');

const schema = JSON.parse(readFileSync(schemaPath, 'utf8'));
// Stable, readable type names. These titles exist only for code generation.
delete schema.title;
delete schema.$id;
const defs = schema.$defs;
defs.policy.oneOf[0].title = 'LocalRateLimitPolicy';
defs.policy.oneOf[1].title = 'JwtPolicy';
defs.policy.oneOf[2].title = 'IpAccessPolicy';
defs.policy.oneOf[3].title = 'CorsPolicy';
// The E2b1 branches are found by their `kind`, not by their position in the list.
const policyBranch = (kind) => defs.policy.oneOf.find((branch) => branch.properties?.kind?.const === kind);
const authorization = policyBranch('authorization');
authorization.title = 'AuthorizationPolicy';
// "require, deny or both" is an anyOf: enforced by Ajv and Rust, left out of the generated type so
// AuthorizationPolicy stays a plain interface (and a misspelled key is a type error).
delete authorization.anyOf;
// `require` and `deny` hold the same rule. They are written out in the branch, not shared through a
// $ref, so that an error under them keeps its `oneOf` branch and the console can tell whose it is
// (an ip_access policy also has a `deny`).
authorization.properties.require.title = 'AuthorizationRequire';
authorization.properties.deny.title = 'AuthorizationDeny';
defs.claimMatch.title = 'ClaimMatch';
policyBranch('jwt').properties.identity.title = 'JwtIdentity';
// An API key policy and the key sets a document declares.
const apiKey = policyBranch('api_key');
apiKey.title = 'ApiKeyPolicy';
apiKey.properties.identity.title = 'ApiKeyIdentity';
defs.credentialSet.title = 'CredentialSet';
// A client_cert policy: the same treatment. "Exactly one key" per row is a oneOf (Ajv and Rust enforce
// it), and maxItems would make the generator write every length as a tuple.
const clientCert = policyBranch('client_cert');
clientCert.title = 'ClientCertPolicy';
clientCert.properties.mappings.items.title = 'CertMapping';
clientCert.properties.revoked.items.title = 'CertRevocation';
clientCert.properties.identity.title = 'ClientCertIdentity';
// "rows or a key set, never both" is a oneOf of required clauses: enforced by Ajv and Rust, left out
// of the generated type so ClientCertPolicy stays a plain interface (no index signature).
delete clientCert.oneOf;
delete clientCert.properties.mappings.items.oneOf;
delete clientCert.properties.revoked.items.oneOf;
delete clientCert.properties.mappings.maxItems;
delete clientCert.properties.revoked.maxItems;
delete clientCert.properties.mappings.items.properties.scopes.maxItems;
delete clientCert.properties.mappings.items.properties.roles.maxItems;
// "allow, deny or both" is an anyOf, like health's below: enforced by Ajv and Rust,
// left out of the generated type so IpAccessPolicy stays a plain interface.
delete defs.policy.oneOf[2].anyOf;
// A plugin is a Lua bundle or a Python plugin server entry, told apart by `kind`.
defs.plugin.oneOf[0].title = 'LuaPlugin';
defs.plugin.oneOf[1].title = 'PythonPlugin';
defs.pluginServer.properties.circuit.title = 'PluginCircuit';
defs.backend.properties.endpoints.items.title = 'Endpoint';
defs.backend.properties.tls.title = 'BackendTls';
defs.backend.properties.health.title = 'BackendHealth';
defs.backend.properties.health.properties.active.title = 'ActiveHealth';
defs.backend.properties.health.properties.active.properties.expected_status.title = 'ExpectedStatus';
defs.backend.properties.health.properties.passive.title = 'PassiveHealth';
// "active, passive or both" is an anyOf of two required clauses. Ajv (schemaCheck.ts)
// and the Rust parser enforce it; generated from it, BackendHealth would become an
// intersection with an index signature, so it is left out of the types only.
delete defs.backend.properties.health.anyOf;
defs.listener.properties.tls.title = 'ListenerTls';
// "the file pair or the reference pair, never mixed" is a oneOf of required clauses: enforced by
// Ajv (schemaCheck.ts) and Rust, left out of the generated type so ListenerTls stays a plain
// interface (every field optional), like the health and ip_access ones above.
delete defs.listener.properties.tls.oneOf;
defs.listener.properties.client_ip.title = 'ClientIp';
// "a CA file or a CA reference, never both" is a oneOf of required clauses: enforced by Ajv and Rust,
// left out of the generated type so ClientAuth stays a plain interface (a misspelled key is a type error).
defs.listener.properties.client_auth.title = 'ClientAuth';
delete defs.listener.properties.client_auth.oneOf;
defs.route.properties.matches.items.title = 'RouteMatch';
defs.route.properties.matches.items.properties.path.title = 'PathMatch';
defs.route.properties.matches.items.properties.headers.items.title = 'HeaderMatch';
defs.route.properties.matches.items.properties.query_params.items.title = 'QueryParamMatch';
defs.routeFilter.title = 'RouteFilter';
// A filter is a oneOf; each branch needs a name of its own. "Some operation is present" is an
// anyOf of required clauses, enforced by Ajv and Rust and left out of the generated types, like
// the health and ip_access ones above.
const filterBranches = defs.routeFilter.oneOf;
filterBranches[0].title = 'UrlRewriteFilter';
filterBranches[0].properties.path.title = 'PathRewrite';
filterBranches[1].title = 'RequestHeaderModifier';
filterBranches[2].title = 'ResponseHeaderModifier';
filterBranches[3].title = 'QueryModifier';
for (const branch of filterBranches) delete branch.anyOf;
// maxItems would make json-schema-to-typescript write every length from 0 to 16 as a tuple.
// Ajv (schemaCheck.ts) and Rust enforce the bounds; the types use plain arrays.
delete defs.route.properties.filters.maxItems;
delete schema.properties.spec.properties.credential_sets.maxItems;
for (const branch of filterBranches.slice(1)) {
  for (const list of ['set', 'add', 'remove']) delete branch.properties[list].maxItems;
}
defs.requestHeaderChange.title = 'RequestHeaderChange';
defs.responseHeaderChange.title = 'ResponseHeaderChange';
defs.queryChange.title = 'QueryChange';
defs.headerValue.title = 'HeaderValue';
defs.route.properties.action.title = 'ForwardAction';
defs.route.properties.action.properties.backend_refs.items.title = 'BackendRef';

// Drafts may be temporarily empty (e.g. after deleting the last route). Emit plain
// arrays instead of non-empty tuples; the Ajv schema check still enforces minItems.
function stripMinItems(node) {
  if (Array.isArray(node)) node.forEach(stripMinItems);
  else if (node && typeof node === 'object') {
    delete node.minItems;
    Object.values(node).forEach(stripMinItems);
  }
}
stripMinItems(schema);

const banner =
  '// GENERATED by scripts/gen-types.mjs from contracts/config/native-v1alpha1.schema.json.\n' +
  '// Do not edit by hand. Run `pnpm gen:types` after changing the schema.\n';

const body = await compile(schema, 'GatewayConfig', {
  bannerComment: '',
  additionalProperties: false,
  unreachableDefinitions: true,
  format: true,
  style: { singleQuote: true, printWidth: 100 },
});
const output = banner + body;

if (process.argv.includes('--check')) {
  const current = existsSync(outPath) ? readFileSync(outPath, 'utf8') : '';
  if (current !== output) {
    console.error('src/contract/native-config.ts is stale. Run `pnpm gen:types` and commit the result.');
    process.exit(1);
  }
  console.log('Contract types are up to date.');
} else {
  writeFileSync(outPath, output);
  console.log(`Wrote ${outPath}`);
}
