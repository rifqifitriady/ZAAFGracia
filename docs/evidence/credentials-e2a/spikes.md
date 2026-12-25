# E2a pre-coding spikes

Each section records one open item of the E2 spec (section 22), what was run, what happened, and the consequence for the plan. Results are copied as printed.

## S1: certificate callback with a swappable certificate (O1, O14)

- Command: `cargo test --locked -p gateway-runtime --test cert_callback`
- Versions: Pingora 0.9.1, openssl 0.10.82 (from `Cargo.lock`), OpenSSL 3.6.2 7 Apr 2026 (macOS host, Homebrew OpenSSL, `OPENSSL_NO_VENDOR=1`)
- Result: PASS
- Output: `test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.03s` (repeated eight more times, all 3 passed)
- What the three tests show: the callback ran once per full handshake on an acceptor that has no certificate (O14); a certificate cell swapped by `ArcSwap` between two handshakes was served to the second one (O1); a callback that sets no certificate fails the handshake; twenty concurrent handshakes against a cell that is swapped in a loop each saw one whole certificate.
- Not covered here: Linux, and the BoringSSL or rustls Pingora backends (the repository builds Pingora with the OpenSSL backend only).
- Consequence: PASS: Task 9 builds the callback path (hot rotation). FAIL: Task 9 builds the fallback path (restart on every certificate change), and the feature matrix says "listener certificate rotation: rolling restart".
