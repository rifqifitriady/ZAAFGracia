# Matriks penerimaan dan keterlacakan

Status: parser/compiler/matcher offline dan CLI F0/V1 telah diimplementasikan; eksperimen F1 telah lulus wire probes lokal. Requirement runtime produksi, web console, ekstensi dan Kubernetes tetap belum diimplementasikan/belum diuji. Pembaruan 12 Desember 2026 menelusurkan PRD v0.4 (85 FR + 21 NFR), 44 task; BC-03/04 dan sebagian BC-07 sudah dipromosikan ke FR/task, sisanya tetap studi. Seluruh perluasan masih belum diimplementasikan. Tabel ini adalah kontrak penerimaan untuk engineer dan reviewer. Hasil pemeriksaan dokumen/kontrak tidak boleh digunakan sebagai bukti runtime lulus.

## Kebutuhan fungsional

| Requirement | Task | Bukti minimum |
|---|---|---|
| FR-01 | F0, V2, V8 | Binary Linux berjalan dari file tanpa proses Python, DB atau Kubernetes |
| FR-02 | V1 | Lulus pengujian statis lokal: unknown/duplicate field, duplicate ID, dangling backend → error code dan pointer; exit 1 |
| FR-03 | V1, V2 | Exact/prefix, hostname/method, /api vs /apix, tie-break, unmatched 404 |
| FR-04 | F1, V2, V3 | HTTP echo, multi-value headers, body/query, trailer dan reset stream |
| FR-05 | F1, V3 | HTTPS/ALPN, hostname salah gagal, certificate rotation sesuai capability |
| FR-06 | V4 | JWT valid/invalid signature/issuer/aud/exp/nbf/alg, none/key confusion, token type/ID/refresh rejection, skew, unknown kid dan JWKS outage/revocation limits |
| FR-07 | V4, V6 | Refill r/burst B, concurrent token bucket, 429, clock monotonic, B+r×durasi dan state tidak reset pada reload identik; scope per-node |
| FR-08 | V5 | Lua add-header berhasil; mutation terlarang, loop, memory dan state leakage ditolak |
| FR-09 | V6 | 100 reload; snapshot marker tidak bercampur; invalid reload mempertahankan active revision |
| FR-10 | V6, V7 | Unix health/status, safe metrics/log, active generation dan last apply error |
| FR-11 | F1, V3, V6 | Chunk SSE segera diterima, WebSocket dua arah, drain deadline dan stream retention |
| FR-12 | F1, V3 | Seluruh bentuk gRPC streaming, non-OK trailer, deadline dan cancellation |
| FR-13 | V2, V7 | Pool reuse, round-robin, connect/header/idle/total timeout dan overload behavior |
| FR-14 | V1 | Explain offline lulus test route/no-match dan tidak membuka upstream; kesetaraan dengan runtime produksi menunggu V2 |
| FR-15 | C1, C3 | Draft/publish/rollback, concurrent publication, audit dan revision generation |
| FR-16 | C2 | mTLS authorization, hash/capability validation, ACK after activation, NACK safe error |
| FR-17 | C2, C3 | Node convergence inventory, disconnect, reconnect, freshness dan restart |
| FR-18 | C1, C2 | Role restrictions, set scope, enrollment, cert rotation dan audit |
| FR-19 | C4 | UDS, deadline/cancel, bounded queue, process crash dan fail-open restrictions. Bukti: klien (C4b) `crates/gateway-runtime/tests/python_plugin.rs` dan `tests/integration/test_python_plugin.py` dengan fake server; server nyata (C4c) `python/plugin-server/tests/`, `tests/integration/test_python_plugin_real.py`, `python/plugin-server/tests/test_linux_boundary.py` dan `deploy/tests/plugin-smoke.sh` (dua yang terakhir butuh Linux). Managed (C4d): `tests/integration/test_python_plugin_managed.py` (fake control plane dan control plane nyata) dan `tests/integration/test_distribution.py` (`PATH_NOT_ALLOWED` untuk socket). Skrip profil `tests/performance/plugin_profile.py` ada tetapi belum dijalankan di VM lab; run Linux sudah lulus di CI pada commit `a1b38cc` (`plugin-smoke.sh` dan `plugin-managed-smoke.sh` pada workflow Package, amd64 dan arm64; `test_linux_boundary.py` pada workflow plugin-server, amd64 saja; rinciannya di `docs/evidence/python-plugin-c4d/README.md`), tetapi profil latensi per arsitektur di VM lab belum tercatat dan soak 24 jam belum ada: bukti belum lengkap |
| FR-20 | K1, K2 | Controller owns class, translates route/service/secret dan memakai native DP |
| FR-21 | K2, K3 | allowedRoutes, grant lifecycle, partial invalidation dan deletion tanpa izin stale |
| FR-22 | K2 | observedGeneration dan conditions sesuai event-to-ACK lifecycle; tidak menciptakan status ReferenceGrant |
| FR-23 | K1, K2 | K8s-native berjalan tanpa PostgreSQL CP; duplicate source ownership ditolak |
| FR-24 | K4 | CRD+suite release sama; report profile lengkap, Extended matrix, limitations |
| FR-25 | U1, U2, U3, U4 | Browser CRUD draft, Rust validate/explain, conflict/stale/partial/ACK dan K8s read-only; tanpa fake apply |
| FR-26 | U1 | Screenshot browser dengan font DT Flow aktual/fallback; token/komponen ungu konsisten dan responsive; PNG konsep tidak dihitung |
| FR-27 | V2, V3, V7, C1, U2 | GET/POST/PUT/PATCH/DELETE/HEAD/OPTIONS, upstream status preservation, no content HEAD/204/304; gateway code/request ID, auth challenge, Problem Details admin dan gRPC trailer/status |
| FR-28 | E1 | Preflight allowed/denied, credentials+origin, Vary, expose/max-age, error response CORS, auth request aktual tetap berjalan. **Bukti E1a:** unit `crates/gateway-config/src/cors.rs`, `crates/gateway-runtime/src/cors.rs`; E2E `tests/integration/test_cors.py` (preflight 204 tidak diteruskan, preflight ditolak 403 tanpa header CORS, origin dengan credentials, `Vary: Origin` termasuk error, expose/max-age, CORS pada 401/403/413/429/502/503, preflight tidak mengotorisasi request aktual); console `PolicyEditorPage.test.tsx` |
| FR-29 | E1 | Path/query/header/version tests, original/effective auth resource, CRLF/protected mutation, duplicate/encoded values dan response streaming. **Bukti E1b:** unit `crates/gateway-config/tests/{effective,compile,parse,path,protected}.rs` dan `crates/gateway-runtime/src/rewrite.rs`; E2E `tests/integration/test_route_filters.py` (`test_prefix_and_full_path_rewrite`, `test_query_modifier`, `test_request_header_modifier`, `test_response_header_modifier`, `test_rewrite_is_not_rerouted_and_keeps_the_matched_routes_auth`, `test_protected_and_framing_headers_reach_upstream_unchanged`, `test_duplicate_query_and_header_values_are_deterministic`, `test_encoded_path_bytes_are_kept_and_never_decoded`, `test_response_modifier_keeps_sse_and_chunked_streaming`, `test_routes_without_filters_are_unchanged`) dan `tests/integration/test_version_routing.py`; console `filtersForm.test.ts`, `RouteEditorPage.test.tsx`, `ExplainPage.test.tsx`; Playwright `console.spec.ts` dan `local-console.spec.ts` (E1b). Dijalankan lokal 2026-12-16, bukan CI: Rust 725, E2E 231, vitest 770 |
| FR-30 | V2, V3, V7 | Oversize target/header/body streamed, byte cap tanpa unbounded buffer, 413/414/431 atau safe termination sesudah committed |
| FR-31 | E2 | Header key creation sekali tampil, verifier protected, tenant scope/expiry/rotate/revoke, propagation/freshness dan canary redaction |
| FR-32 | V4, C1, E2 | JWT V4, opaque introspection active/inactive/outage/cache bound; admin OIDC terpisah, ID/refresh token bukan API credential |
| FR-33 | E2 | Missing scope/role/claim deny, valid identity allow, precedence, spoofed identity header dan cross-tenant restriction. **Bukti E2b1 (identity JWT):** unit `crates/gateway-policy/src/{identity,authorization}.rs`, `crates/gateway-policy/tests/identity.rs`, `crates/gateway-config/tests/authorization.rs`, `crates/gateway-runtime/src/identity_headers.rs`; paritas schema dan parser `contracts/config/test-vectors/identity-config-parity-v1.json`; E2E `tests/integration/test_authorization.py` (require, deny, scope, role, tenant, claim, consumer, deny menang, 403 tidak memakai token rate limit), `tests/integration/test_identity_headers.py` (header `x-zaaf-auth*` dari klien dibuang dalam semua ejaan, forward dari identity, plugin Lua tidak melihatnya). Sumber identity lain mengikuti di E2b2 dan E2c |
| FR-34 | E1 | IPv4/IPv6/CIDR, deny precedence dan trusted proxy chain; client spoof tidak memengaruhi authorization. **Bukti E1a:** unit `crates/gateway-config/src/cidr.rs`, `crates/gateway-runtime/src/client_ip.rs`; E2E `tests/integration/test_ip_access.py` (IPv4, IPv6, deny precedence, allow kosong, interseksi), `tests/integration/test_client_ip.py` (trusted chain, mode `Forwarded`, fallback dihitung, spoof dari peer tidak dipercaya, fallback paksa ditolak setiap policy `ip_access`, rate-limit key); console `ListenerEditorPage.test.tsx` |
| FR-35 | E2, V3 | Client CA/chain/expiry/mapping, wrong cert rejection, rotation, revocation/freshness dan long-lived connection behavior. **Bukti E2d-1 (pemetaan statis):** spike O1 dan O2 `crates/gateway-runtime/tests/client_auth_spike.rs` (store verifikasi per koneksi, hot reload CA, purpose klien, depth, tanpa resumption); unit dan integrasi `crates/gateway-policy/src/client_cert.rs`, `crates/gateway-policy/tests/client_cert.rs`, `crates/gateway-runtime/tests/client_auth.rs`; paritas schema dan parser `contracts/config/test-vectors/client-auth-config-parity-v1.json`; E2E `tests/integration/test_client_cert.py` (CA salah, kedaluwarsa, belum berlaku, EKU hanya server, depth, pemetaan per jenis, ambigu, tidak terpetakan, revocation sertifikat dan kunci pada koneksi keep-alive, kedaluwarsa pada koneksi hidup, CA dicabut lalu request berikutnya ditolak (juga pada route yang tidak memasang policy, dan koneksi ditutup), resumption ditolak pada TLS 1.2 dan 1.3, hot reload CA, restart untuk mode dan depth, cache tidak dipakai). Revocation terdistribusi dengan batas propagasi spec 5.3 menunggu E2d-2 (setelah E2b2). |
| FR-36 | E3 | Probe/half-open cap, fail/eject/recover, flapping/slow backend, all unavailable 503 dan zero implicit POST replay. **Bukti E3:** unit `crates/gateway-runtime/src/health/{state,select,registry,probe}.rs`, `crates/gateway-runtime/tests/health.rs`; E2E `tests/integration/test_upstream_health.py` (half-open storm, flapping, slow probe, batas 64 probe, failover backend, 503 `no_healthy_upstream`, tanpa replay POST/PATCH) |
| FR-37 | E4 | GET/HEAD/conditional subset, no cross-user cache leak, byte/entry/TTL cap, invalidation, private/no-store/Vary dan stream bypass. **Bukti E4a (sebagian; baris tetap sebagian sampai E4b):** unit `crates/gateway-runtime/src/cache/{key,eligibility,admission,store,route,hooks,admin}.rs`, `crates/gateway-config/tests/response_cache.rs`, `crates/gateway-telemetry/src/metrics.rs` dan `apps/gatewayd/src/admin.rs` (flush, status); kontrak Pingora `crates/gateway-runtime/tests/cache_contract.rs`; kapabilitas `python/control-plane/tests/{test_outbox_consumer,test_distributor}.py`; konsol `apps/web-console/src/pages/policies/responseCachePolicy.test.ts`; E2E `tests/integration/test_response_cache.py` (hit dan miss, `HEAD` dari `GET` yang tersimpan, `Vary`, revalidasi dan 304, request ber-identitas dan header di luar daftar tertutup yang dilewati, header penerusan yang dibuang gateway, kredensial di query, jawaban non-publik yang tidak disimpan, alamat pemanggil tidak dikirim ke upstream, `Host` ganda, nilai `Vary` non-UTF-8, daftar operator, kelas `Accept-Encoding` dan jawaban yang tidak bisa didekode pemanggil, 304 yang dinilai setelah response header modifier, entri lama yang dihapus oleh jawaban `no-store` dan dipertahankan saat 5xx, stampede, body di atas batas, pembatalan klien, batas byte dan entri, flush dan pembacaan `Content-Length` yang ketat, flush yang bersaing dengan fill, reload dan ubah ukuran store tanpa restart, hit tetap tunduk pada `ip_access`, rate limit, JWT dan CORS, HTTP/2, `explain`, tidak ada rahasia di log, metrik dan status untuk setiap alasan); managed `tests/integration/test_distribution.py` (snapshot dengan store, ubah ukuran dan tanpa store, semua diterapkan tanpa restart; flush di node managed); soak `tests/performance/cache_soak.py`. Dijalankan lokal di macOS (build debug): E2E 62 kasus lulus, test managed lulus dengan PostgreSQL lokal, soak 40 detik dan 70 detik tanpa kegagalan. Di CI Linux amd64 dan arm64 semua workflow lulus pada commit `e7d61f7`, termasuk E2E, test overhead entri dan soak cache pada job Package beserta pemeriksaan rss dan fd. **Belum ada:** partisi principal/tenant (E4b), angka performa NFR-12 (benchmark `tests/performance/cache_hit_miss.py` belum dijalankan; pengukuran performa ditunda, jadi tidak ada angka latensi atau throughput) dan soak 24 jam. |
| FR-38 | V7, H1, U4 | Prometheus/log/OTel opt-in export fixtures, bounded labels/queue, collector outage, source/time-window/freshness/no-data dan safe correlation |
| FR-39 | E5 | Supported OpenAPI subset, no arbitrary remote refs, hostile/deep schema caps, draft+diff+Rust check, opt-in request validation budget |
| FR-40 | V8, C3 | Reproducible curl/Postman/Next.js-backend/IdP/collector guide; gateway tidak menjalankan backend code atau SQL |
| FR-41 | E7, U3, U4 | Dev/staging/prod isolation, scoped RBAC/deployment sets/secret refs, no request-controlled admin environment, K8s source owner |
| FR-42 | E7, C1, C3 | Artifact+mapping+approval hash, preflight/capability, stale target412, concurrent promotion, audit/canary/partial ACK dan rollback generation baru tanpa secret/counter copy |
| FR-43 | E8, E2 | Consumer identity→versioned subscription→route/method/environment plan; overlap rejected, authorization independent, credential rotation preserves consumer |
| FR-44 | E8, E9 | Atomic day/month quota lintas ≥3 DP, lost ACK dedup, UTC rollover/plan update/revoke, durable/fenced store failover, 429 exhausted vs503 unavailable, no speculative permit |
| FR-45 | V4, V6, E8, E9 | Initial/cap B, refill r, concurrency, B+r×elapsed, reload identical/state reset rules; shared scope same after replica scale/restart; no quota reset via key rotation |
| FR-46 | E9, V6, C2, C3 | ≥2 DP failure domains, LB readiness/warm-up, crash/node loss, rolling/drain, stale snapshot/secret reject, long stream outcome recorded |
| FR-47 | E9, C1, C2, C3, K1 | CP/distributor/controller failover, publisher transaction+epoch/lease fencing, PostgreSQL backup/restore/failover, no stale generation/revoked permission revival |
| FR-48 | E9, E8 | HPA metrics/min-max/stabilization, no data/capacity/flapping, 2→4 load step, scale-down/drain, external VM scaler enrollment/register/revoke, quota unchanged |
| FR-49 | E10, E2 | Trusted request-bound IAM identity/assertion and principal policy deny, spoof/replay rejection, scoped SDK outbound SigV4 credential expiry; no arbitrary native IAM equivalence claim |
| FR-50 | E10, V4 | Cognito access-token profile issuer/kid/exp/token_use/client_id/scopes/aud rules, wrong pool/client/type, key rotation/outage; JWT generic checks preserved |
| FR-51 | E10 | Pinned Lambda event/response subset and SQS SendMessage sandbox fixtures, body/binary/cookies/error/timeout/credential scope; no ambiguous write retries |
| FR-52 | E10, V7 | Pinned CloudWatch collector/exporter fixture/live sink, scoped role, queue/batch/retry/drop, PII canary, traffic independent of exporter outage |
| FR-53 | E11, E5 | OpenAPI export provenance/unsupported/redaction, pinned reproducible TS/Python SDK, compile/typecheck/interop/errors/auth/cancel, no default write retry |
| FR-54 | E12, H1 | WAF engine/rules version gate, block/detect/fail policy, attack and false-positive suite, budget/crash/update/rollback; no DDoS claim |
| FR-55 | E12, E1 | JSON template/body/decompression/output/framing bounds, invalid input/cancel, protected resource constraints, streaming protocols rejected for unsupported body mode |
| FR-56 | E13, E7, E9, H1 | Dedicated tenant provisioning/enrollment/upgrade/rollback/backup/secret rotations, failure isolation and hosted operating runbook; self-host unaffected |
| FR-57 | E13, E8 | Durable meter/outbox/dedup/reconcile, late/corrected events and rate versions, tenant isolation and shadow billing export; quota/sample metrics not invoice |
| FR-58 | R8, U1, U3, U4 | Exact group/submenu, deep links/shared IDs, RBAC, source read-only, missing capability/empty/loading/error/stale, keyboard/reflow dan no fake apply |
| FR-59 | R1, R4, V3, V6 | Bind collision/restart-required, trusted/untrusted PROXY/Forwarded, malformed/oversize preface, IPv4/IPv6 dan independent admin listener |
| FR-60 | R1, R4, V1, K2 | Rule grammar/complexity/regex caps, deterministic tie-break, raw encoding parity, precedence per adapter dan no I/O pada explain |
| FR-61 | R1, R2, R3 | Event storm/reorder/duplicates/watch gap/relist, namespace collision, stale expiry, conflicting owner dan revoked dependency bersamaan invalid object |
| FR-62 | R1, V6 | Atomic rename/partial write/delete/symlink escape, rapid saves, invalid last-good, startup bootstrap vs runtime lease dan active revision |
| FR-63 | R2 | Unlabeled container not exposed, Docker vs Swarm service labels, health/network/port selection, stop/delete/reconnect, hostile labels dan API permission boundary |
| FR-64 | R3, K1, K3 | IngressClass/default handling, path-element prefix, EndpointSlice readiness/deletion, TLS secret rotation, namespace scope, unsupported annotation dan truthful LB status |
| FR-65 | R3, R6, K2, K4 | Pinned CRD+suite/channel, status unsupported feature, permissions/revocation, weighted backend and L4 route tests sesuai profile; no inferred conformance |
| FR-66 | R2, R3 | Ledger available/planned/unsupported per adapter, allowlisted endpoints/credentials/watch consistency, malformed data, TTL/revocation, privilege and network egress tests |
| FR-67 | R4, E3, V7 | Weighted distribution confidence/tolerance, healthy-only selection, P2C/latency sampling, endpoint churn dan no starvation/metric cardinality |
| FR-68 | R4, E3 | Tamper/expiry/cookie flags, route/env isolation, churn/dead node fallback, hash stability dan no arbitrary destination injection |
| FR-69 | R4, E3, E9 | Graph cycle/size reject, primary vs shadow isolation, secret/body caps/sampling, canary weights, healthy failover dan no duplicated POST side effects |
| FR-70 | R4, R8, E1, V5 | Chain reference/cycle/order, required policy bypass attempts, phase/protocol mismatch, version hash/rollback dan explain-to-runtime parity |
| FR-71 | R4, E1, E12 | Open redirect/CRLF, bodyless/HEAD/204/304, compression/decompression caps, Vary/framing, streaming/cancel dan safe error rendering |
| FR-72 | R4, E2 | Allow/deny/redirect semantics, malicious header/cookie, endpoint SSRF, request/response caps, cancel/outage fail-closed dan no raw token logging |
| FR-73 | R5, E9, V3 | Mock CA challenge/renew/expiry/domain proof, issuer failover/lease fencing, secret-store permissions, cert-manager Secret rotation dan no order storm |
| FR-74 | R5, E2 | SVID wrong trust domain/expiry/rotation, fixed daemon socket, OCSP good/revoked/unknown/freshness dan safe fallback/rejection sesuai profile |
| FR-75 | R4, R5, V2, V3 | Wrong SNI/CA rejection, client cert rotate/pool partition, h2c explicit trust, timeout/resource bounds dan no route-selected SSRF |
| FR-76 | R6, V6, E9 | Byte integrity/full-duplex/half-close, no-SNI/unknown/ECH diagnostics, TLS pass/terminate, PROXY trust, session caps/timeouts, drain dan invalid L7 policy binding |
| FR-77 | R6, E9 | Datagram integrity/loss/reorder accounting, NAT/tuple reuse/idle expiry, spoof/amplification controls, max sessions/bytes dan shutdown cleanup |
| FR-78 | R7, R5, E9 | Feasibility report, h3 client/ALPN/Alt-Svc/port collision, address validation/0-RTT policy, reset/drain, TLS boundary dan bounded memory/CPU |
| FR-79 | R7, E1, V3 | Generated browser client unary/server-stream, grpc status/trailers/text base64/error/cancel, CORS and metadata sanitization; unsupported bidi explicit |
| FR-80 | R4, E3, E8 | Attempt caps/cancellation/budget, safe pre-commit failure retry, no POST/PATCH replay, no streaming replay dan exactly one quota admission per original request |
| FR-81 | R8, U4, V7 | Graph/source/active-vs-desired consistency, no data/stale/partial cases, safe raw-config redaction, read permissions dan route decision parity |
| FR-82 | R3, R8, E5 | Representative source fixtures, annotation/regex/priority/TLS mismatch, script/path/remote-ref rejection, secret redaction dan no apply without Rust check/review |
| FR-83 | R4, E2, H1 | TLS-only Basic, strong-hash/secret handling, digest nonce/replay/algorithm gate, brute-force cap, 401 challenge dan no credential leakage |
| FR-84 | R8, E7, E11 | Bundle digest/signature/trust failure, dependent route impact, source/approval/ETag ownership, static dry-run no side effects dan unsupported migration ledger |
| FR-85 | R3, K2, K3, K4 | Schema/version/attachment conflicts, allowed scope/grant/revoke, stale observedGeneration, unsupported extension status dan standard Core claims remain separate |

## Kebutuhan nonfungsional

| Requirement | Task | Pengukuran / bukti |
|---|---|---|
| NFR-01 | V8 | Rekaman uji lima pengguna, keberhasilan ≥4/5 dan waktu ≤10 menit setelah prasyarat |
| NFR-02 | V7, H1 | Lab 4 vCPU/4 GiB, 1.000 req/s, 15 menit; successful throughput/error dan internal p99 stage |
| NFR-03 | V7, H1 | RSS ≤512 MiB pada profil baseline dan rincian koneksi/route |
| NFR-04 | V6 | Traffic 100 req/s saat 100 reload, request marker konsisten |
| NFR-05 | C3 | CP mati 30 menit, route statis dan freshness JWT/secret diuji terpisah |
| NFR-06 | V6, V8 | SIGTERM; drain ≤60 detik; systemd termination margin 75 detik |
| NFR-07 | F0, V8 | CI build dan smoke test Linux amd64/arm64 |
| NFR-08 | V7, H1 | Canary credential tidak muncul pada logs/metrics/apply error |
| NFR-09 | K3 | Watch-to-active convergence/revocation dalam batas target lab yang sehat |
| NFR-10 | H1 | 24-hour mixed workload dengan analisis tren RSS/fd/queue |
| NFR-11 | U1, U2, U3, U4, R8 | Automated + manual keyboard/screen reader/contrast/zoom/reflow audit terhadap target WCAG 2.2 AA; DT Flow/fallback dan reduced motion; semua alur yang dirilis |
| NFR-12 | E1, E2, E3, E4, E5, E7, E8, E9, E10, E11, E12, E13, R1, R2, R3, R4, R5, R6, R7, R8, V7, H1 | Resource/outage/isolation/security/performance gate tiap ekstensi; benchmark profil tersendiri dan evidence mentah |
| NFR-13 | E9, C3, H1 | Failure timeline ≥2 DP/2 domains/survivor headroom; eligible-LB recovery ≤30s and subsequent60s gateway error<0.1%; CP/controller recovery target measured, transition losses reported |
| NFR-14 | E8, E9, H1 | ≥3 DP/N1000/concurrency500/2000 attempts max1000 permits, durable/fenced failover/partition/lost ACK, rotation/reload/scale and UTC-window tests; no strict label on async lost-write store |
| NFR-15 | E7, E8, U3, U4 | Cross-environment secret/counter/source isolation, target preflight/approval/hash/ETag, tamper/no-role/mixed-capability/K8s-owner cases and truthful partial ACK |
| NFR-16 | E9, E8, V7 | 2→4 replica eligible ≤120s after observed metric with ready capacity, min/max/stabilization/flapping/missing metrics, scale-down streams and cluster quota invariance |
| NFR-17 | R1, R2, R3, K3 | Storm/relist/out-of-order/full-resync, API/socket outage, denied/deleted endpoint plus invalid unrelated object, expiry readiness dan active-stream revocation policy; bukan jaminan ketika partition |
| NFR-18 | R5, E9, H1 | Mock CA/external issuer dengan3 replicas/issuer failover; single fenced committer, bounded duplicate-order reconciliation, race rotation/restart, restricted storage dan no live CA write diperlukan untuk doc check |
| NFR-19 | R4, R6, R7, V7, H1 | Session/datagram/body/regex/queue/CPU/FD/memory limits, protocol-correct cancellation/drain, overload isolation dan architecture-specific binary/TLS/dependency evidence |
| NFR-20 | R1, R2, R3, R4, R5, R8, H1 | Hostile labels/KV/HTTP payloads, SSRF/socket RBAC, cross-provider/namespace refs, cert-domain injection, auth identity spoof, redacted dashboard dan protocol-policy bypass |
| NFR-21 | R3, R8, K4 | Native-vs-Ingress-vs-Gateway fixtures, migration diff/report, Extended/Experimental/channel evidence, upstream version pin dan no false conformance/OSS entitlement claim |

## Backlog dan status bukti

BC IDs dipertahankan: BC-03→FR-54/E12, BC-04→FR-43/44/45/E8, lifecycle/hosted BC-07→FR-41/42/56/57/E7/E13. Sisa BC-01/02/05/06/08 dan developer portal tetap E6. Kelulusan studi E6 tidak membuktikan dukungan runtime.

U1–U4, E1–E13 dan R1–R8 seluruhnya planned. BC-01 edge Basic/Digest kini FR-83/R4 dan BC-05 gRPC-Web subset kini FR-79/R7; general legacy/mediation tetap E6. BC-09–14 menambah discovery APIM/graph/events/AI/plugin ABI pada E6; bukan fitur runtime. F0/F1/V1 lokal tetap 39 Rust tests dan 14 wire probes pada laporan historis; tidak ada klaim feature baru sudah diuji runtime dalam pembaruan dokumentasi ini.

Bukti U3-managed, bagian a (U3m-a, console server + OIDC + view managed read-only; FR-25, FR-41, FR-58, NFR-08, NFR-11): `python/managed-console/tests` (unit, fake IdP dan fake control plane; real-stack `ZAAF_MANAGED_REAL=1`), `apps/web-console` Vitest, Playwright `test:e2e:managed-fake` (empat lebar, axe WCAG 2.2 AA, tanpa pelanggaran CSP) dan `test:e2e:managed` (stack nyata), screenshot dan perintah di `docs/evidence/console-u3-managed/README.md`. Rollback, publish immediate, kebijakan rollout dan step-up dibuat di U3m-c, lihat baris bagian c.

Bukti U3-managed, bagian b (U3m-b, edit, validate, diff dan publish canary; FR-25, FR-41, FR-58, NFR-08, NFR-11): `python/managed-console/tests` (allow-list, body guard, CSRF, mutasi tidak pernah diulang; real-stack `ZAAF_MANAGED_REAL=1`), `contracts/diff/golden.json` (Vitest dan `python/local-console/tests/test_diff_golden.py`), `apps/web-console` Vitest, `apps/web-console/scripts/test_managed_fake_stack.py`, Playwright `test:e2e:managed-fake` (halaman dan dialog pada empat lebar; skenario konflik, outcome-unknown dan matriks role pada 1440 px saja) dan `test:e2e:managed` (stack nyata), screenshot dan pengukuran R13 di `docs/evidence/console-u3-managed/README.md`. Bagian itu dibuat di U3m-c, lihat baris berikutnya.

Bukti U3-managed, bagian c (U3m-c, operasi rollout dan step-up; FR-25, FR-41, FR-58, NFR-08, NFR-11): `python/managed-console/tests` (settings, sesi, alur step-up, enforcement per route, `test_real_fleet.py` dan `test_real_operations.py` dengan `ZAAF_MANAGED_REAL=1`), `apps/web-console` Vitest (`opsFlow`, `stepUp`, dialog, editor kebijakan, polling halted), Playwright `test:e2e:managed-fake` (`operations.spec.ts`, empat lebar; satu skenario step-up kedaluwarsa pada 1440 px saja) dan `test:e2e:managed` (`operations.spec.ts`: NACK halt, force promote, rollback, kebijakan, matriks role, node `gatewayd` asli), screenshot di `docs/evidence/console-u3-managed/`. Semua uji itu dijalankan di macOS saja (node `gatewayd` asli dari build debug lama; stack nyata pada satu lebar; rangkaian stack nyata terakhir tercatat dijalankan sekitar 2264d73, bukan pada commit terakhir, dan spec serta skrip stack-nya diubah sesudahnya; lihat README bukti); Linux/systemd tidak dilibatkan, dan IdP-nya IdP palsu. Tetap planned: uji aksesibilitas manual NFR-11 (protokol ada di README bukti, belum dijalankan oleh seseorang), step-up terhadap IdP sungguhan (`auth_time` dan `max_age=0` belum diuji) dan konfirmasi ketik untuk rollback (belum diputuskan).

## Pemeriksaan paket desain yang dapat dijalankan sekarang

`python3 tools/check_blueprint.py` memeriksa seluruh vocabulary JSON Schema yang dipakai paket ini, config fixtures, manifest/plugin config, referensi lokal, keterlacakan requirement/task, serta negative mutations. Pemeriksa bukan validator universal seluruh JSON Schema dan bukan pengganti compiler Rust.

Protobuf dapat dikompilasi menjadi descriptor dengan protoc. JSON Kubernetes diperiksa sintaks dan konsistensi referensi lokal; server-side validation/conformance membutuhkan cluster dan controller yang diimplementasikan. Lua example belum dinyatakan lulus execution/budget test sebelum host V5 ada.

Laporan `artifacts/blueprint-validation.json` membedakan pemeriksaan paket yang lulus dari pengujian runtime yang belum dijalankan.
