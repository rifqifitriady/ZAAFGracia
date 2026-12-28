# E2b1 spike: Pingora header facts

This slice has one spike. It checks three facts about the pinned Pingora (0.9.1) that the identity header strip stands on. It checks behaviour only; no timing is taken.

| Fact | Test in `crates/gateway-runtime/tests/identity_header_spike.rs` |
|---|---|
| Names are lower-cased when stored, so `X-Zaaf-Auth-Consumer` and `x-zaaf-auth-consumer` are one key, while `x_zaaf_auth_consumer` is a different key. | `case_variants_are_one_key_and_the_underscore_variant_is_another` |
| `remove_header` removes every value of a name, and the HTTP/1 wire form of the request no longer contains the name in any case. | `remove_header_drops_every_value_and_the_wire_form_loses_the_name` |

If a fact fails against the pinned version, stop: the strip is designed around all three (case variants are one key, underscore variants are not, removal removes every value) and its design changes before it is written.

Over HTTP/2 the client's names arrive lower-case. The end-to-end identity header test sends one h2c request through the strip.

## Performance budgets: not measured, deferred

The budgets of spec section 13 for this slice are **not measured** and no number is recorded anywhere in this slice:

| Budget (spec section 13) | Status |
|---|---|
| JWT with identity extraction: at most +10 us p99 over today's validation | not measured |
| `authorization` evaluation: at most 5 us p99 for at most 10 conditions | not measured |
| Header strip with normalisation: at most 2 us p99 on a request with 30 headers | not measured |
| 1,000 requests per second for 15 minutes with every new step enabled, on the lab profile | not measured |

They are deferred until the baseline run that spec section 13 puts in the first task of E2b2. The code of this slice is written to keep the work per request small (the strip allocates nothing when no reserved header is present, the evaluator allocates nothing, the identity is a few `Arc` clones), but that is a design intent, not a measurement. Whoever runs the baseline fills in a table here with the date, the machine and the commit.
