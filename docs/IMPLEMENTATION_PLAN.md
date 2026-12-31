# Rencana implementasi bertahap API Gateway MVP

**Pembaruan 12 Desember 2026 / PRD v0.4:** 85 FR + 21 NFR, 44 task. R1–R8 menambah Reverse Proxy & Ingress Controller; belum implementasi runtime. Riwayat v0.3: Task E7/E8/E9 memprioritaskan environment/promotion, usage plans/quota/burst dan HA/autoscale; E10–E13 adalah integrasi opt-in bertahap. Semua task tambahan masih planned.

**Goal:** menghasilkan gateway standalone VM yang berguna, lalu mengembangkan pengelolaan Python dan integrasi Kubernetes tanpa mengganti core Rust.

**Architecture:** satu data plane Pingora dengan config compiler, native policy, bounded Lua executor, dan immutable snapshot. Python CP dan controller adalah adapter sumber konfigurasi yang terpisah; plugin Python merupakan proses opsional tersendiri.

**Tech stack:** F0 mengunci Rust 1.99.1, Pingora 0.9.1/OpenSSL dan mlua 0.12.3/Lua 5.4. Python 3.13, FastAPI, grpc.aio, PostgreSQL 17 dan Gateway API v1.7.0 tetap baseline rencana. Console direncanakan React/TypeScript/Vite, tema ungu/lavender dan DT Flow sesuai [design system](ui/DESIGN_SYSTEM.md).

## Global constraints

- Standalone M1 tidak memerlukan Python, database, atau Kubernetes.
- Linux amd64/arm64 adalah target deployment; snapshot atomicity hanya per node.
- Source ownership satu deployment set adalah file, managed CP, atau Kubernetes-native.
- Tidak mengaktifkan retry, full-body plugin, distributed quota, atau public untrusted plugin pada M1.
- JSON/proto/schema dan error code adalah kontrak versioned; lockfile Rust/native baseline sudah ada. Ekstensi baru belum ada pada schema: ubah schema/IR/capability, validator, serializer dan test dalam task yang sama; jangan hanya menambah kontrol UI.
- Command dan test F0/F1/V1 telah diimplementasikan dan diuji lokal sesuai laporan artifacts/implementation. Command task berikutnya tetap target verifikasi setelah implementasi. Build/test Linux kedua arsitektur masih menunggu eksekusi CI.
- Tidak melakukan commit/push/deploy sebagai bagian penyusunan dokumen ini. Pesan commit di bawah hanya breakpoint yang disarankan untuk implementasi.

## 1. Urutan dan dependensi

```text
F0 → F1 → V1 → V2 → V3 → V4 → V5 → V6 → V7 → V8 → M1 release
                                                   │
                                                   ├→ C1 → C2 → C3 → C4 → M2 release
                                                   │                │
                                                   └──────────────→ K1 → K2 → K3 → K4 → M3/M4
                                                                                       ↓
                                                                                      H1 → v1.0
```

Workstream UI: `V1 → U1 → U2`; `U3` memerlukan V6 untuk local apply atau C1–C3 untuk managed; `U4` memerlukan C2/C3 dan K2/K3 sesuai view. U1/U2 tidak menunggu seluruh M1 selesai. Tranche M1.1 `V2–V7 → E1/E3`; M2-extension `V4/V6/C1–C3 → E2`, `E1/V7 → E4`, `U2/V1 → E5`. E1/E2/E3/E4/E5 tetap opt-in dan bukan gate release M1. E6 tetap studi sisa backlog; BC-03/04 dan lifecycle/hosted sebagian BC-07 sekarang memiliki requirement E7–E13; BC-09–14 menambah discovery APIM/catalog/flows/graph/events/AI/plugin ABI pada E6. Urutan baru: `C1–C3 + U3 → E7 → E8` (E8 juga E2/V4/V7); `V6/V7 + C2/C3 + K3 bila K8s → E9`; `E2/E7 → E10`; `E5 → E11`; `E1/V3/V7 → E12`; `H1/E7/E8/E9 → E13`. E9 HA tanpa kuota tidak menunggu E8; klaim HA+strict quota wajib menguji keduanya.

Dependency yang mengikat: K1 memakai library distributor C2 dan compiler V1, tetapi tidak memakai database C1 saat runtime K8s-native. C4 plugin Python bukan prasyarat controller. K4 full conformance bukan syarat menerbitkan v0.3 preview, tetapi wajib untuk klaim profil di v0.4. Menambah paralelisme tim tidak menghapus dependency tersebut.

## 2. Milestone M0 — buktikan fondasi

### F0 — workspace dan dependency baseline

**Files:** root `Cargo.toml`, `Cargo.lock`, `rust-toolchain.toml`; manifest/lib entrypoint kelima crate dan binary pada PROJECT_STRUCTURE; `artifacts/dependency-baseline.json`; `.github/workflows/rust.yml`.

**Consumes:** kontrak config/proto dan baseline teknologi. **Produces:** workspace yang terkompilasi, executable minimal untuk version/help, dependency lock yang dapat diulang. Tidak ada command serve palsu yang mengaku proxy sudah tersedia.

- [x] Resolve exact supported patch Pingora dari baseline 0.9.0; baca advisories, catat keputusan, native OpenSSL version, toolchain dan MSRV yang benar-benar diuji.
- [x] Buat workspace dan binary CLI hanya untuk command yang sudah diimplementasikan; crate dependency mengikuti arah pada desain.
- [x] Tambahkan test `gatewayd --version` dan `--help`; test exit code unknown command adalah 2.
- [ ] Jalankan `cargo fmt --all -- --check`, `cargo check --workspace --locked`, dan `cargo test --workspace --locked` pada Linux amd64/arm64.
- [x] Simpan hasil dependency baseline dan breakpoint `build: establish reproducible Rust workspace`.

**Bukti lokal:** Rust 1.99.1 macOS arm64; workspace test dan Clippy lulus. Toolchain exact dan dependency baseline sudah dicatat. Verifikasi native Linux amd64/arm64 tetap gate yang belum dijalankan.

**Gate:** build bersih dengan lockfile; tidak mengaktifkan dua backend TLS sekaligus. Bila dependency tak dapat diresolve, revisi baseline dengan bukti sebelum F1.

### F1 — integration spike Pingora + streaming + Lua

**Files:** `experiments/pingora-spike/src/main.rs`, `experiments/pingora-spike/Cargo.toml`, `experiments/pingora-spike/README.md`, `tests/protocol/spike_probe.py`, `artifacts/spike-results.json`.

**Consumes:** toolchain F0. **Produces:** keputusan proceed/adjust pada Pingora, callback ordering yang diverifikasi, dan biaya Lua executor awal.

- [x] Buat echo HTTP, gRPC bidi, WebSocket dan SSE fixtures lokal; marker setiap chunk memiliki sequence dan timestamp.
- [x] Implementasikan proxy minimal memakai trait dari source release yang dipin; pertahankan multi-value header, trailer dan reset stream.
- [x] Hubungkan Lua pada dedicated bounded executor; loop tak berujung dihentikan instruction budget tanpa menahan endpoint yang tidak memakai plugin.
- [x] Jalankan `python3 tests/protocol/spike_probe.py --gateway http://127.0.0.1:8080 --output artifacts/spike-results.json`.
- [x] Simpan bukti handshake, TLS validation, streaming per chunk, cancellation dan shutdown; breakpoint `test: prove Pingora protocol and Lua integration`.

**Gate:** semua skenario correctness lulus sebelum membuat janji protokol M1. Jika ada kebutuhan wajib tidak terpenuhi, evaluasi adapter/perbaikan atau ADR fondasi; jangan menutup kegagalan dengan scope marketing yang lebih luas.

## 3. Milestone M1 — standalone VM

### V1 — parser, compiler dan route explain

**Files:** `crates/gateway-config/src/{lib,model,error,parse,compile,route,runtime_ir}.rs`, `crates/gateway-config/tests/{validation,routing}.rs`, `apps/gatewayd/src/cli.rs`.

**Consumes:** JSON Schema dan contoh standalone. **Produces:** `parse_config`, `compile_config`, `select_route`, `RequestMeta::new`, `CompileContext::standalone`, serta command check/explain sesuai TECHNICAL_DESIGN.

- [x] Tambahkan red tests untuk unknown field, duplicate key/ID, backend hilang, method mismatch dan boundary PathPrefix.
- [x] Implementasikan strict parse dan compiler referensi; serialisasi error menggunakan code+JSON pointer tanpa nilai sensitif.
- [x] Implementasikan index exact/segment-prefix dan deterministic tie-break native; host matching mengabaikan port sesuai aturan yang didokumentasikan.
- [x] Jalankan `cargo test -p gateway-config --locked` dan `cargo run -p gatewayd -- check --config examples/standalone/gateway.json --output json`.
- [x] Verifikasi `explain` untuk `/api/orders` memilih `echo-route`, `/apix` tidak memilih route, tanpa upstream I/O; breakpoint `feat: add strict config compiler and route explain`.

Contoh test lengkap yang menjadi kontrak task ini:

```rust
use gateway_config::{compile_config, parse_config, select_route, CompileContext, RequestMeta};

#[test]
fn path_prefix_obeys_segment_boundary() {
    let native = parse_config(include_bytes!("../../../examples/standalone/gateway.json")).unwrap();
    let compiled = compile_config(native, &CompileContext::standalone()).unwrap();
    let matching = RequestMeta::new("api.localhost", "GET", "/api/orders").unwrap();
    let other = RequestMeta::new("api.localhost", "GET", "/apix").unwrap();
    assert_eq!(select_route(&compiled, &matching).map(|r| r.id.as_str()), Some("echo-route"));
    assert!(select_route(&compiled, &other).is_none());
}
```

### V2 — proxy forwarding dan upstream lifecycle

**Files:** `crates/gateway-runtime/src/{lib,proxy,context,upstream}.rs`, `apps/gatewayd/src/{main,lifecycle}.rs`, `tests/integration/test_proxy.py`.

**Consumes:** CompiledConfig V1. **Produces:** `GatewayProxy` adapter Pingora dan `gatewayd serve`.

- [ ] Tulis E2E untuk 200 echo, 404 unmatched, 502 upstream reset, 504 timeout dan dua upstream round-robin.
- [ ] Wire listener, pool reuse, typed RequestContext dan monotonic timeout; forwarded identity hanya dari trusted proxy setting.
- [ ] Pastikan body dan duplicate header tidak kehilangan nilai; tidak ada blocking file I/O pada hot path.
- [ ] Jalankan `python3 -m pytest tests/integration/test_proxy.py -q` dengan binary hasil build release.
- [ ] Periksa jumlah koneksi upstream untuk membuktikan reuse; breakpoint `feat: implement standalone proxy and upstream pools`.

### V3 — TLS dan protokol streaming

**Files:** `crates/gateway-runtime/src/tls.rs`, `tests/protocol/{test_tls,test_http2,test_grpc,test_websocket,test_sse}.py`, `tests/protocol/fixtures/`.

**Consumes:** proxy V2 dan spike F1. **Produces:** HTTPS, ALPN, upstream verification dan protokol M1 yang teruji.

- [ ] Buat CA/cert test sementara; cert hostname salah harus gagal dan tidak fallback ke insecure.
- [ ] Uji gRPC unary/client/server/bidi, trailer error non-OK, cancellation dan deadline.
- [ ] Uji SSE chunk diterima sebelum upstream menutup response; WebSocket echo dua arah tetap bekerja di bawah drain.
- [ ] Jalankan `python3 -m pytest tests/protocol -q` dan `cargo test -p gateway-runtime --locked`.
- [ ] Simpan matriks kemampuan dan breakpoint `feat: verify TLS and streaming protocols`.

### V4 — JWT dan local rate limit

**Files:** `crates/gateway-policy/src/{lib,identity,jwt,jwks,rate_limit,decision}.rs`, `crates/gateway-policy/tests/{jwt,jwks_outage,token_bucket}.rs`, `tests/integration/test_policy.py`.

**Consumes:** RequestMeta dan policy bindings. **Produces:** identity tervalidasi, native Decision dan shared policy state per node.

- [ ] Buat JWKS fixture dengan RS256 valid, wrong issuer/audience, expired, nbf, unknown kid dan refresh failure.
- [ ] Implementasikan trusted fetch, singleflight dan freshness 300/900 detik dengan clock test; gunakan crypto library terawat, tanpa crypto buatan sendiri.
- [ ] Implementasikan token bucket monotonic dengan refill rate r/burst B eksplisit, initial B/cap B, biaya satu request, batas keyed-state serta eviction; claim key hanya setelah JWT valid. Test burst B lalu 429, refill terkendali, batas B+r×durasi, negative/overflow config dan reload identik. Limiter lokal tidak diklaim quota cluster.
- [ ] Tambahkan negative JWT alg none/key confusion, signature palsu, wrong token type, ID/refresh token dan skew/exp boundary; issuer/key source tidak boleh berasal dari token. Dokumentasikan batas revocation JWKS.
- [ ] Uji 401/403 sesuai policy, 429 hanya saat token habis, dan concurrency bucket atomik; `cargo test -p gateway-policy --locked`.
- [ ] Jalankan E2E policy dan breakpoint `feat: enforce JWT and per-node rate limits`.

### V5 — executor Lua dan SDK header-only

**Files:** `crates/gateway-lua/src/{lib,manifest,executor,capability,output}.rs`, `crates/gateway-lua/tests/{budgets,isolation,mutations}.rs`, `tests/integration/test_lua.py`.

**Consumes:** manifest/schema dan contoh add-header. **Produces:** execute typed PluginInput/PluginBudget → PluginOutput atau PluginError, melalui bounded executor.

- [ ] Tulis test loop, rekursi, memory pressure, forbidden library, cross-invocation global dan queue saturation.
- [ ] Implementasikan loading saat prepare, environment baru, instruction/deadline/memory budget dan shutdown pool.
- [ ] Validasi seluruh header mutation; tolak protected header dan CR/LF; tidak membuka host network call.
- [ ] `cargo test -p gateway-lua --locked`; `python3 -m pytest tests/integration/test_lua.py -q`.
- [ ] Buktikan gateway tanpa binding Lua tetap melayani trafik saat executor penuh; breakpoint `feat: add bounded Lua header plugins`.

### V6 — atomic reload dan admin Unix socket

**Files:** `crates/gateway-runtime/src/snapshot.rs`, `apps/gatewayd/src/admin.rs`, `tests/integration/{test_reload,test_admin,test_drain}.py`.

**Consumes:** prepare/activate dengan resource dari V2–V5. **Produces:** SnapshotStore, local admin endpoints, CLI reload/status.

- [ ] Uji 100 reload sambil mengirim request dengan revision marker; tidak boleh terjadi campuran route/policy.
- [ ] Implementasikan prepare-before-publish, generation local monoton dan last_apply_error; invalid reload tidak mengubah active snapshot.
- [ ] Uji listener address change mendapat RESTART_REQUIRED, root/plugin path confinement dan socket permissions.
- [ ] Uji state limit tetap hidup pada policy fingerprint yang tidak berubah; stream retention maksimal tiga generation dan drain 60 detik.
- [ ] Jalankan `python3 -m pytest tests/integration/test_reload.py tests/integration/test_admin.py tests/integration/test_drain.py -q`; breakpoint `feat: add atomic reload and local administration`.

### V7 — observability dan resource protection

**Files:** `crates/gateway-telemetry/src/{lib,metrics,logs,redaction}.rs`, `tests/integration/{test_telemetry,test_overload}.py`, `tests/performance/baseline.py`.

**Consumes:** RequestContext, active revision dan typed error. **Produces:** bounded metrics/log export, live/ready, overload behavior dan hasil lab.

- [ ] Tambahkan canary credential pada header/query/body; test memastikan tidak masuk log, metric label atau apply error.
- [ ] Implementasikan metrics route-ID, stage latency, pool/queue, auth/plugin/limit failure dan active generation.
- [ ] Uji max_in_flight, bounded queue, client lambat, upstream lambat dan collector/log destination failure.
- [ ] Jalankan E2E dan baseline 1.000 req/s/15 menit pada hardware NFR; simpan raw results, environment dan versi.
- [ ] Bandingkan terhadap target NFR, dokumentasikan kegagalan tanpa menyembunyikan error; breakpoint `feat: expose safe telemetry and overload controls`.

### V8 — packaging VM dan release v0.1

**Files:** `deploy/vm/{install.sh,uninstall.sh,gatewayd.service}`, `deploy/Dockerfile.gatewayd`, `.github/workflows/release.yml`, `docs/runbooks/{vm,upgrade,rollback}.md`.

**Consumes:** binary dan hasil pengujian V1–V7. **Produces:** artefak Linux amd64/arm64, checksum/SBOM, systemd/container instructions.

- [ ] Implementasikan install user/directories/ownership; cek config sebelum start, tanpa root pada proses gateway.
- [ ] Uji clean install, restart, reload, SIGTERM/drain, binary rollback dan uninstall yang mempertahankan data pengguna default.
- [ ] Jalankan protocol+integration suite pada kedua arsitektur dan uji usability lima pengguna.
- [ ] Terbitkan release checklist, known limits dan performance envelope; breakpoint `release: package standalone MVP`.

## 4. Milestone M2 — managed mode Python

### C1 — CP domain, autentikasi dan revision store

**Files:** `python/control-plane/pyproject.toml`, source CP sesuai PROJECT_STRUCTURE, migrasi awal, `python/control-plane/tests/{test_rbac,test_drafts,test_publication}.py`.

**Consumes:** native schema dan helper validator Rust. **Produces:** Admin API draft/validate/publish contract dengan OIDC/RBAC dan transaksi revision/audit/outbox.

- [x] Tulis integration tests pada PostgreSQL nyata sementara: editor tidak bisa publish, concurrent publish memakai If-Match memberi satu sukses dan satu 412; konflik domain source ownership tetap 409. **Bukti:** `python/control-plane/tests/test_publication.py` (`test_an_editor_cannot_publish`, `test_racing_publishes_have_one_winner_and_no_gap`, `test_simultaneous_publishes_give_one_201`) dan `test_rbac.py`; test source ownership dipindah ke C2 menurut spec C1 §13 dan dijalankan di sana: `test_fencing.py::test_the_first_snapshot_is_applied_and_served` menegaskan 409 `MANAGED_MODE` untuk `POST /v1/reload` pada node managed.
- [x] Implementasikan `validate_draft(draft_id: str) -> ValidationResult` dan `publish_draft(draft_id: str, expected_generation: int, actor: Actor) -> Rollout` dengan validation content hash. **Bukti:** diimplementasikan sebagai endpoint Admin API (satu draft per set, publish mengembalikan revisi; rollout menyusul di C3) di `python/control-plane/src/gateway_control/validate.py` dan `publish.py`, menurut spec C1 §13; diuji di `test_validate.py`, `test_publication.py` (validasi terikat pada isi dan versi `gatewayd`) dan `test_drafts.py`.
- [x] Validator helper memakai stdin/stdout JSON, ukuran payload dan deadline; jangan membentuk shell command dari isi config. **Bukti:** `gatewayd check` dijalankan sebagai subproses tanpa shell dengan file sementara privat (bukan stdin, karena `check` hanya membaca `--config`; spec C1 §13), batas ukuran output, timeout, paling banyak empat pemeriksaan bersamaan dan pembersihan direktori sementara; `python/control-plane/tests/test_validate.py`.
- [x] `python3 -m pytest python/control-plane/tests -q`; uji crash di sekitar commit/outbox. **Bukti:** workflow `control-plane` pada PostgreSQL 17; crash di sekitar commit: `test_publication.py::test_a_publish_whose_backend_dies_publishes_nothing`, `test_a_failure_before_commit_leaves_no_revision_outbox_row_or_notification` dan `test_counts_stay_equal_after_a_stress_run_with_crashes`; outbox: `test_outbox.py`.
- [x] Breakpoint `feat: add managed configuration API and revision store`. **Bukti:** PR #18 (`Merge pull request #18: C1 control plane foundation`).

### C2 — mTLS snapshot distribution dan node enrollment

**Files:** `crates/gateway-runtime/src/distribution.rs`, `python/control-plane/src/gateway_control/distribution.py`, generated proto, `tests/integration/{test_distribution,test_fencing}.py`.

**Consumes:** control.proto, prepared snapshot V6 dan outbox C1. **Produces:** DP-initiated stream, enrollment, ACK/NACK dan convergence state.

- [x] Test unauthorized deployment set, invalid cert, wrong hash, replay generation, duplicate same revision dan same-generation-different-hash. **Bukti:** `python/control-plane/tests/test_distributor.py` (`test_certificates_outside_the_ca_or_validity_fail_the_handshake`, `test_refusals_end_the_rpc_with_the_spec_status`, `test_a_revision_of_another_set_is_never_recorded_for_this_one`) dan `tests/integration/test_fencing.py` (`test_fencing_rules_against_the_active_revision`, `test_a_duplicate_is_acked_without_a_reload`, `test_envelope_failures_are_nacked`); aturan envelope dan fence juga diuji unit di `crates/gateway-distribution/src/{envelope,fence,client}.rs`.
- [x] Implementasikan Hello → Snapshot → ApplyResult; validate scope dari certificate identity; ACK sesudah aktivasi. **Bukti:** `crates/gateway-distribution/src/client.rs`, `python/control-plane/src/gateway_control/distributor/`; `tests/integration/test_fencing.py::test_hello_then_the_first_snapshot_and_an_ack_only_once_serving`, `tests/integration/test_distribution.py::test_publish_reaches_three_nodes_within_two_seconds_and_traffic_switches` dan `test_a_node_moved_to_another_set_is_closed` di `test_distributor.py`.
- [x] Implementasikan reconnect/backoff, newest-full-snapshot delivery dan epoch fencing yang tidak dapat diubah sendiri oleh DP. **Bukti:** `crates/gateway-distribution/src/{backoff,fence}.rs`; `tests/integration/test_distribution.py::test_a_lost_distributor_keeps_the_node_serving_and_it_catches_up_with_the_newest`, `tests/integration/test_fencing.py::test_a_fence_moves_every_connected_node_to_the_new_epoch` dan `test_distributor.py::test_one_snapshot_in_flight_and_only_the_newest_waiting_one_is_sent`.
- [x] Jalankan E2E distribution+fencing dan uji mixed capability; breakpoint `feat: synchronize authenticated data-plane snapshots`. **Bukti:** `tests/integration/test_distribution.py` dan `test_fencing.py` (workflow `control-plane`), `test_distribution.py::test_mixed_capabilities`; PR #21 (`Merge pull request #21: C2 mTLS snapshot distribution`).

### C3 — rollout, outage, rollback dan secrets

**Files:** `python/control-plane/src/gateway_control/publish.py`, `tests/integration/{test_rollout,test_cp_outage,test_secret_bootstrap}.py`, `docs/runbooks/managed.md`.

**Consumes:** C2. **Produces:** canary rollout, node generation inventory, rollback generation baru dan policy staleness.

- [x] Uji canary NACK tidak lanjut ke semua node; node yang belum siap tidak masuk trafik.
- [x] Matikan CP 30 menit; uji static route dan credential freshness secara terpisah dengan clock-controlled tests.
- [x] Restart DP ketika CP putus, dengan dan tanpa mounted secret bootstrap (identity dan file TLS); readiness harus sesuai kontrak, tidak menyajikan listener TLS palsu.
- [x] Uji rollback konten lama memakai generation baru; jalankan E2E dan breakpoint `feat: harden managed rollout and offline behavior`.

### C4 — Python external plugin opt-in

**Dekomposisi (spec `docs/design/specs/2026-12-16-python-plugin-c4-design.md` §18):** C4a kontrak, konfigurasi dan tooling statis (plugin.proto + `proto-gen`, schema `plugin_servers`, compile, `check`/`explain`, capability `python_plugins` di control plane); C4b klien runtime Rust; C4c plugin server, SDK dan packaging; C4d integrasi managed dan profil. C4b (klien runtime Rust, handshake, circuit breaker, validasi output, telemetri, reload, `check --probe-plugins`) selesai. C4c (plugin server, SDK, loader, limits, watchdog, unit systemd, `install.sh --with-python-plugins`, runbook, E2E dengan server nyata) ditulis; C4d (integrasi managed, `PATH_NOT_ALLOWED`, profil latensi dan bukti Linux) ditulis; C4e (pool worker) belum.

**Files:** `python/plugin-server/pyproject.toml`, source plugin server sesuai PROJECT_STRUCTURE, `crates/gateway-runtime/src/python_plugin.rs`, `tests/integration/test_python_plugin.py`.

**Consumes:** plugin.proto dan header mutation validator V5. **Produces:** before_upstream RPC bounded dengan fail policy.

- [x] Test deadline, queue saturation, malformed output, protected header, plugin crash dan cancelled work.
- [x] Implementasikan UDS transport, persistent connection, max payload/in-flight/queue.
- [x] Plugin process tidak mendapat CP credential: user `gateway-plugin` terpisah, unit ber-hardening (`InaccessiblePaths`, tanpa capability, `AF_UNIX` saja) dan test batas credential (`python/plugin-server/tests/test_linux_boundary.py`, `deploy/tests/plugin-smoke.sh`) ada pada C4c; kedua test itu lulus di runner Linux pada commit `a1b38cc` (boundary test sebagai root, amd64; `plugin-smoke.sh` amd64 dan arm64). **Bukti:** `docs/evidence/python-plugin-c4d/README.md`.
- [x] Uji fail-open hanya untuk optional enrichment; default fail-closed; CPU-heavy process termination terdokumentasi (`docs/runbooks/python-plugins.md`: watchdog 10 s membunuh dan me-restart server yang loop-nya terblokir).
- [ ] Jalankan E2E dan simpan p95/p99 profil plugin terpisah; breakpoint `feat: add optional external Python plugins`.

## 5. Milestone M3–M4 — Kubernetes Gateway API

### K1 — controller foundation dan source ownership

**Files:** `python/controller/pyproject.toml`, `python/controller/src/gateway_controller/{main,watch,queue,leader,distribution}.py`, `deploy/kubernetes/base/{deployment,service,rbac,controller}.yaml`, `python/controller/tests/test_watch_queue.py`.

**Consumes:** distributor C2 tanpa repository PostgreSQL; deployment set eksklusif. **Produces:** controller pre-provisioned, scoped RBAC, Lease leader election dan watch/relist.

- [ ] Uji enqueue deduplication, rate-limited retry, watch 410/relist, leader failover dan source ownership conflict.
- [ ] Buat DP Deployment dan Service eksplisit; jangan menganggap GatewayClass otomatis menyediakan load balancer.
- [x] Implementasikan Kubernetes config adapter (listener saja; route menyusul di K2) dan distributor tanpa CP database dependency. **Bukti:** K1c, `docs/evidence/kubernetes-k1c/README.md` (adapter listener, ledger, distributor dan status terhadap fake API server dan `gatewayd` nyata di macOS; belum terhadap API server nyata).
- [x] K1a: ekstrak inti distributor ke `python/distributor-core` (`gateway_distributor`); suite control plane lulus tanpa perubahan selain import; kode proto satu salinan; `control-plane.yml` hijau di Linux. **Bukti:** PR 35 (merge 3532837); `control-plane.yml` lulus di Linux pada main (commit 3532837 dan 63b1b5a, 28 Desember 2026).
- [ ] `python3 -m pytest python/controller/tests -q`; uji dua replica controller pada cluster test; breakpoint `feat: establish Kubernetes controller lifecycle`.

**Bukti K1c (ownership, ledger, adapter, node):** `gatewayd` menerima `source: "kubernetes"` pada bootstrap, menolak snapshot dari sumber lain dengan `SOURCE_KIND_MISMATCH` dan melaporkan `secret_bundle` dan `kubernetes_source`; `gatewayd check --context kubernetes` menerima tabel route kosong; inti distributor membaca gerbang sumber sebelum setiap tawaran, pengiriman dan pengiriman ulang. Controller menambah `service`, `ownership`, `adapter`, `validate`, `tls_secrets`, `ledger`, `distribution`, `status` dan `reconcile`, serta perintah `fence` dan `takeover`; lock `requirements*.lock` memuat paket inti distributor dan `deploy/Dockerfile.controller` membawa `gatewayd`. Hanya kotak "Kubernetes config adapter dan distributor" dicentang (adapter listener, ledger, distributor dan status terbukti terhadap fake API server dan `gatewayd` nyata di macOS; 509 test controller lulus pada 30 Desember 2026, tiga dari empat run penuh tanpa kegagalan, dan 63 test inti distributor lulus, satu gagal karena lingkungan, lihat catatan bukti). Kotak uji (termasuk source ownership conflict), kotak Deployment dan Service eksplisit serta uji dua replica pada cluster test tetap terbuka: sisanya ada di K1d, dan uji ownership belum dijalankan terhadap API server nyata. Belum dijalankan: CI Linux untuk workflow baru, build dan pemindaian image, API server nyata. Tidak ada uji beban atau benchmark; anggaran sumber daya tidak diukur. Runbook: `docs/runbooks/kubernetes.md`; keputusan: ADR-024.

**Bukti K1b (kerangka controller):** paket `python/controller` (settings, klien Kubernetes, informer, antrean, leader election, health, metrik), `contracts/config/controller-v1alpha1.schema.json`, `deploy/Dockerfile.controller` dan `.github/workflows/controller.yml`; 173 test lulus di macOS (Python 3.12) terhadap fake API server (`python/controller/tests/fake_kube.py`), catatan di `docs/evidence/kubernetes-k1b/README.md`. Kontrak konfigurasi `controller-v1alpha1` hanya memuat kunci yang dipakai K1b; image runtime hanya berisi paket dari `requirements-runtime.lock` dan dipindai di CI. Job `controller` lulus di CI Linux pada run pertama; pemindaian image gagal pada temuan base image (libc dan paket login) dan diperbaiki dengan `apt-get upgrade` di tahap akhir Dockerfile, belum dijalankan ulang. Belum dijalankan: pemindaian image yang lulus serta `kind`. Checkbox di atas tetap terbuka: deduplication, retry, 410/relist dan leader failover baru terbukti terhadap fake server; source ownership conflict dan adapter ada di K1c, dua replica pada cluster test di K1d.

### K2 — HTTPRoute/GRPCRoute translation dan status

**Files:** `python/controller/src/gateway_controller/{translate,reconcile,status}.py`, `crates/gateway-config/src/runtime_ir.rs`, `tests/kubernetes/{test_http_route,test_grpc_route,test_status}.py`.

**Consumes:** GatewayClass/Gateway/route+Service resources; runtime IR V1. **Produces:** deterministic runtime config dan truthful conditions.

- [ ] Test controllerName, listener attachment/hostname intersection, route precedence, weighted backend refs, same-namespace Service dan partial invalid rule.
- [ ] Test unsupported field/filter dinyatakan melalui status yang benar; runtime action error/redirect ditambahkan bersama schema serializer dan uji.
- [ ] Programmed hanya sesudah ACK pada resource relevan; status observedGeneration tidak tertinggal atau menyatakan config aktif sebelum waktunya.
- [ ] `python3 -m pytest tests/kubernetes/test_http_route.py tests/kubernetes/test_grpc_route.py tests/kubernetes/test_status.py -q`; breakpoint `feat: translate Gateway API HTTP and gRPC routes`.

### K3 — permission, deletion dan secret rotation

**Files:** `python/controller/src/gateway_controller/permissions.py`, `tests/kubernetes/{test_reference_grant,test_deletion,test_tls_secret}.py`.

**Consumes:** ReferenceGrant, allowedRoutes, namespace changes, TLS Secret watch. **Produces:** runtime graph yang menolak unauthorized ref dan tidak mempertahankan revoked access.

- [ ] Test referensi lintas namespace ditolak sebelum grant, diizinkan sesudah grant, diblokir kembali sesudah grant dihapus.
- [ ] Sertakan route lain invalid ketika grant dicabut; pastikan rollback whole-config tidak membuat izin lama tetap berlaku.
- [ ] Test Secret rotation, Secret deletion, Service deletion, dangling refs dan tidak bocor target existence pada error unauthorized.
- [ ] Uji DP/API partition: lease K8s 60 detik kedaluwarsa tanpa pembaruan sumber yang sehat; heartbeat biasa tidak memperpanjangnya. Jalankan E2E dan ukur convergence NFR-09 pada lingkungan sehat; breakpoint `feat: enforce Kubernetes reference permissions and revocation`.

**Release v0.3:** preview dapat dirilis setelah K1–K3 dengan feature matrix yang membatasi klaim. Jangan menyebut conformant sebelum K4 selesai.

### K4 — conformance profile dan packaging Kubernetes

**Files:** `tests/kubernetes/conformance/`, `docs/compatibility/gateway-api-v1.7.0.md`, `deploy/helm/`, `.github/workflows/kubernetes.yml`.

**Consumes:** release CRD dan suite conformance yang sama, evidence K1–K3. **Produces:** report reproducible untuk profil Core yang benar-benar selesai.

- [ ] Pin checkout upstream v1.7.0 dan buat feature ledger dari suite release tersebut, termasuk semua Core feature profil yang ditargetkan; tidak menganggap daftar awal preview mencakup semuanya.
- [ ] Tambahkan behavior dan provisioning Service/address yang diperlukan suite; setiap gap menjadi testcase konkret sebelum label conformant diberikan.
- [ ] Jalankan upstream conformance harness dengan GatewayClass implementasi; simpan report, versi image, manifest, cluster version dan raw results.
- [ ] Extended feature yang diklaim harus memiliki suite lulus; unsupported profile tidak disebut didukung.
- [ ] Buat Helm packaging, uji install/upgrade/uninstall dan multi-namespace scenarios; breakpoint `release: verify Gateway API profile and Kubernetes packaging`.

## 6. Stabilisasi menuju v1.0

### H1 — bukti operasional dan keamanan

**Files:** `tests/performance/`, `tests/security/`, `docs/runbooks/`, `.github/workflows/release.yml`, `artifacts/release-evidence.json`.

**Consumes:** semua evidence release yang disertakan. **Produces:** scope stabil yang dapat diaudit.

- [ ] Jalankan malformed framing, JWT confusion, SSRF/DNS, header mutation, secret redaction, dependency scan dan package integrity checks.
- [ ] Jalankan 24-hour mixed workload soak: reload, stream, CP reconnect, plugin failure dan limit state; periksa tren RSS/fd/queue.
- [ ] Uji binary upgrade/rollback, schema compatibility, backup/restore CP dan kehilangan node/controller.
- [ ] Validasi NFR dan known limits; semua klaim performa mencantumkan workload/hardware/version.
- [ ] Breakpoint `release: establish stable operational and security evidence`.

## 7. Workstream UI — desain yang sudah ditentukan pengguna

Semua checkbox di sini belum selesai. Acuan wajib: [spesifikasi UI/UX](ui/WEB_CONSOLE_DESIGN.md), [design system](ui/DESIGN_SYSTEM.md), [konsep v2](ui/concepts/zaaf-gracia-routes-purple-v2.png). PNG bukan test aplikasi.

### U1 — browser prototype dan design system

**Files target:** `apps/web-console/{package.json,src/,tests/}`, font mapping dan token CSS; file implementasi tersebut belum dibuat. **Consumes:** V1 fixture dan desain v2. **Produces:** prototype browser berlabel contoh, tanpa backend palsu.

- [ ] Buat app shell/sidebar, ringkasan konfigurasi, tabel/detail/editor route, upstream/policy draft, filter dan search.
- [ ] Gunakan DT Flow 400/500/600/700 pada browser lokal; cek font benar-benar terpakai dan fallback. Bundling webfont hanya setelah aset distribusi tersedia; tanpa font tetap usable.
- [ ] Buat empty/loading/error/disconnected/invalid/unsaved states, keyboard/focus/dialog, zoom, reduced motion dan responsive 1440/1024/768/390.
- [ ] Jalankan browser interaction tests, automated accessibility serta audit manual NFR-11; Apply tidak menyatakan berhasil pada prototype.

### U2 — local Python adapter ke validator Rust

**Files target:** `python/local-console/`, `apps/web-console/src/{api,forms,explain}/`, `tests/integration/test_local_console.py`. **Depends:** U1+V1; tidak memerlukan managed CP atau PostgreSQL.

- [ ] API same-origin untuk context/draft/validate/explain/diff, version token dan konflik revision; gunakan kontrak CLI yang benar-benar tersedia.
- [ ] Bounded temporary regular file, argv invocation tanpa shell, timeout/output cap dan cleanup; stdin helper hanya bila ditambah dan diuji terpisah.
- [ ] Petakan code/pointer Rust ke field, batalkan hasil lama setelah draft berubah, tampilkan explain sebagai routing statis tanpa network/plugin execution.
- [ ] Uji input invalid, payload besar, command-injection strings, process timeout/crash, concurrent edits dan redaction; bind loopback secara default.

### U3 — integrasi apply dan managed administration

**Depends:** U2+V6 untuk local; tambah C1–C3 untuk managed. **Produces:** draft→validate content hash→diff→apply→ACK, sesuai backend yang tersedia.

- [ ] Pisahkan active/desired/draft; pending/partial/NACK/stale dan konflik revision tidak ditampilkan sebagai sukses.
- [ ] Terapkan admin auth/RBAC/CSRF, audit dan cookie policy; larang token admin di localStorage dan raw secret di tabel/log.
- [ ] Managed dibagi menurut `docs/design/specs/2026-12-16-console-u3-managed-design.md`: **U3m-a** console server + OIDC + view read-only (sets, fleet state, revisions, rollouts, policy, nodes, activity, My access), **U3m-b** editor + validate + diff + publish (selesai), **U3m-c** rollback, publish immediate ("Skip canary"), halt, promote, kebijakan rollout dan step-up (buat set sudah ada di U3m-b; kode dan uji otomatisnya ada, uji aksesibilitas manual NFR-11 belum dijalankan, jadi kotak ini belum dicentang). C3b bukan dependensi.
- [ ] E2E publish/rollback/authz serta restart/outage; screenshot nyata dan bukti browser disimpan terpisah dari konsep.

### U4 — managed dan Kubernetes operational views

**Depends:** U3+C2/C3; view K8s memerlukan K2/K3. **Produces:** node inventory, source provenance dan telemetry yang nyata.

- [ ] Tampilkan observed/active revision, ACK/NACK, source owner, freshness, granularity telemetry dan no-data. (Panel per-set — state fleet, rollout, node — dibuat di U3m, bukan U4; U4 menambah inventory lintas set, K8s dan telemetry.)
- [ ] View node lintas deployment set (fleet-wide `/nodes`); C3 hanya menyediakan `GET /deployment-sets/{id}/nodes` per set.
- [ ] Resource Kubernetes read-only; jangan mengubah source of truth melalui form CP. Tampilkan namespace/name/UID/generation dan conditions yang benar.
- [ ] Uji no permission, deleted resource, stale event, multi-node partial apply, telemetry outage dan responsive/a11y pada view tersebut.

### U5 — Traffic Map: keterbacaan, grup client dan beban trafik

**Depends:** U3 (Traffic Map, live traffic V7); U5c memerlukan gate capability C2/C3; U5d memerlukan V7. **Produces:** peta yang tetap terbaca dengan banyak koneksi, tabel topologi, grafik beban mingguan dan grup client.

Rancangan: `docs/design/specs/2026-12-29-traffic-map-design.md` (diterima 29 Desember 2026; U5a dan U5b sudah diimplementasikan, U5c sampai U5d belum).

- [x] U5a: jarak kolom 120 px (melebar sampai 240 px), grup listener HTTPS / HTTP / gRPC, tabel topologi berkelompok per listener dengan pencarian dan seleksi yang tersambung ke peta. **Bukti:** tabel topologi, grup listener dan jarak kolom diuji di `apps/web-console/src/pages/traffic/TopologyTable.test.tsx`, `UpstreamCards.test.tsx`, `TrafficMapPage.test.tsx`, `apps/web-console/src/traffic/layout.test.ts` dan `topology.test.ts`; vitest, tsc dan eslint hijau pada run lokal (29 Desember 2026). Playwright belum dijalankan.
- [x] U5b: riwayat beban per jam di console lokal (35 hari, hanya id route dan jumlah) dan grafik hari × jam (rata-rata 35 hari, request atau error rate, filter route). **Bukti:** riwayat dan endpoint diuji di `python/local-console/tests/test_history.py`, `test_history_recorder.py` dan `test_api_history.py`; kartu dan datanya di `apps/web-console/src/traffic/heatmap.test.ts`, `historyFixture.test.ts`, `useTrafficHistory.test.tsx`, `TrafficLoadCard.test.tsx` dan `apps/web-console/src/pages/traffic/TrafficMapPage.test.tsx`, `TrafficMapPage.managed.test.tsx`; pytest console lokal, vitest, typecheck dan eslint hijau pada run lokal penuh (29 Desember 2026). Playwright dijalankan di CI pada PR.
- [ ] U5c: field `clients` pada route (web, mobile, application, partner), capability `route_clients`, multi-select di editor route dan grup client pada peta.
- [ ] U5d: kelas client teramati dari User-Agent (perkiraan, bukan kontrol keamanan), metrik `client_requests_total{route,client_class}` dan angka live per grup client.

## 8. Tranche ekstensi dari analisis materi unggahan

Semua task berikut **planned**, terpisah dari scope M1. Capability flags membuat unsupported config ditolak; tidak ada fallback keamanan diam-diam. NFR-12 berlaku pada setiap task. [Analisis gap](CAPABILITY_GAP_ANALYSIS.md) menjelaskan asal dan batasnya.

### E1 — CORS, transformasi deklaratif, versi dan IP policy

**Target:** M1.1. **Depends:** V2/V3/V4/V6/V7. **Files target:** config model/schema/IR, native policy/runtime adapters, integration CORS/transform/IP tests dan form UI bila tersedia.

- [x] Definisikan typed rules/order: route match→bounded rewrite→auth resource context→policy→upstream; simpan original/effective metadata untuk diagnosis aman. Ambiguous auth/rewrite configuration ditolak. **Bukti E1b:** unit `crates/gateway-config/tests/{parse,compile,effective,routing,path,protected}.rs` (model `filters`, satu `url_rewrite` per rute, `replace_prefix_match` hanya dengan PathPrefix, nama header terlindungi ditolak), `crates/gateway-runtime/src/rewrite.rs`, `crates/gateway-telemetry/src/logs.rs` (`original_path`, `effective_path`, `effective_host`); E2E `tests/integration/test_route_filters.py::test_rewrite_is_not_rerouted_and_keeps_the_matched_routes_auth`; CLI `apps/gatewayd/tests/config_cli.rs` (`explain_shows_the_rewrite_of_a_route_with_filters`). Urutan: rewrite dihitung sebelum JWT dan rate limit tetapi tidak ada routing ulang, sehingga policy yang berjalan selalu milik rute yang cocok (spec E1 §5.6, §7).
- [x] Uji credentialed CORS tanpa wildcard, Vary Origin, allowed/disallowed preflight dan CORS pada reject responses; tidak menganggap preflight auth bypass untuk request aktual. **Bukti E1a:** unit `crates/gateway-config/src/cors.rs`, `crates/gateway-runtime/src/cors.rs`, `crates/gateway-config/tests/{parse,compile,routing}.rs`; E2E `tests/integration/test_cors.py`; CLI `apps/gatewayd/tests/config_cli.rs` (`explain_answers_a_cors_preflight_like_the_runtime`). Urutan: `ip_access` dan preflight CORS dijalankan sesudah route match dan sebelum auth; keduanya tidak mengubah path, jadi konteks auth tidak berubah (spec E1 §7).
- [x] Uji version header/path selection, duplicate header/query, encoding, protected-header/CRLF, response header limits dan backward compatibility. **Bukti E1b:** E2E `tests/integration/test_version_routing.py` (setiap baris spec E1 §6), `tests/integration/test_route_filters.py` (`test_duplicate_query_and_header_values_are_deterministic`, `test_encoded_path_bytes_are_kept_and_never_decoded`, `test_protected_and_framing_headers_reach_upstream_unchanged`, `test_response_header_modifier`, `test_response_modifier_keeps_sse_and_chunked_streaming`, `test_routes_without_filters_are_unchanged`); unit `crates/gateway-config/tests/parse.rs` (16 operasi) dan `crates/gateway-config/tests/compile.rs` (16 KiB) dan vektor bersama `contracts/config/test-vectors/url-rewrite-v1.json`; `test_proxy.py`, `test_policy.py` dan `test_upstream_retry.py` tidak berubah. **Verifikasi lokal 2026-12-16 (bukan CI):** `cargo test --workspace` 725 lulus, `tests/integration` 231 lulus, vitest 770 lulus, local-console 723, control-plane 706, Playwright console 271 lulus (9 dilewati) dan local-console 9 lulus.
- [x] Uji IPv4/IPv6, deny precedence dan spoofed forwarding chain; hanya trusted peers boleh memengaruhi client IP. **Bukti E1a:** unit `crates/gateway-config/src/cidr.rs`, `crates/gateway-runtime/src/client_ip.rs`; E2E `tests/integration/test_client_ip.py`, `tests/integration/test_ip_access.py`, kasus reload di `tests/integration/test_reload.py`.

### E2 — API credential lifecycle dan identity integrations

**Target:** M2-extension. **Depends:** V3/V4/V6+ C1–C3 untuk managed lifecycle. **Files target:** gateway-policy credential/introspection/authz, runtime client-TLS, CP credential metadata/secret provider dan tests.

- [ ] Threat model dan kontrak secret terpisah dari config publik; raw API key hanya creation response, verifier/storage aman, scope/expiry/overlap rotate/revoke dengan propagasi terukur. **E2b2:** key sets, consumer, kredensial dan kanal kredensial ke node sudah ada dan diuji (lihat `docs/evidence/credentials-e2b2/README.md`); kotak ini tetap terbuka karena propagasi belum diukur.
- [x] CP secret bundle (dipindah dari C3): `Snapshot.secrets` terisi, digest per secret, tanpa secret di disk cache node; sampai saat itu node menolak bundle tidak kosong dengan `SECRETS_UNSUPPORTED`. Bukti E2a: bundle secret, referensi sertifikat listener, TLS 1.3 ke distributor, rotasi key dan hardening proses; run CI pertama (PR 26, commit 9f24c51, 28 Desember 2026) lulus di semua workflow, lihat `docs/evidence/credentials-e2a/README.md`.
- [x] JWT access-token verification tetap V4; opaque token introspection memakai TLS/trusted endpoint, credentials terpisah, bounded cache+deadline/singleflight dan fail-closed. Uji inactive/expired/outage/cache eviction serta ID/refresh token rejection. **Bukti E2c:** unit `crates/gateway-policy/tests/{introspection,introspection_policy_set,jwt}.rs`, `crates/gateway-policy/src/introspection.rs`, `crates/gateway-runtime/src/{introspection,introspection_http}.rs`, `crates/gateway-config/tests/introspection_config_parity.rs` dan vektor `contracts/config/test-vectors/introspection-config-parity-v1.json` (dibaca juga oleh `apps/web-console/src/schema/introspectionConfigParity.test.ts`); control plane `python/control-plane/tests/test_introspection_config.py`; E2E `tests/integration/test_introspection.py` (endpoint HTTPS lokal `tests/integration/introspection_server.py`, `gatewayd --managed` dan control plane nyata: aktif, tidak aktif, issuer, audience, tipe dan masa berlaku yang salah, token admin dan token ID/refresh, outage dengan dan tanpa jawaban di cache, deadline tunggal, redirect, body terlalu besar, bukan JSON dan status bukan 200, token salah bentuk tanpa panggilan, limiter miss per IP (hanya pemimpin yang dikenai biaya, dikembalikan saat outage, alasan log `limited`), `max_in_flight` tanpa antrean, endpoint macet (juga handshake TLS macet dan body menetes), sertifikat CA lain atau nama lain, cache penuh, `required_claims`, header yang sampai ke upstream, response cache, rotasi secret klien, `ca_file` yang tidak dapat dipakai, satu tantangan per metode, node standalone menolak policy, canary redaksi) dan `tests/integration/test_jwt_profile.py` (standalone). Batas revokasi: paling lama `cache_ttl_seconds` (maksimal 300 detik) pada node yang menyimpan jawaban aktif; saat outage hanya jawaban aktif yang masih di cache diterima. Waktu panggilan, memori cache dan beban endpoint tidak diukur. Verifikasi lokal: lihat catatan angka di bawah kotak ini.
  **Verifikasi lokal 31 Desember 2026 (bukan CI):** `cargo test` 1560 lulus pada crate config/policy/runtime/telemetry/gatewayd (1979 lulus pada seluruh workspace, 73 diabaikan), clippy `-D warnings` dan `cargo fmt --check` bersih, vitest 2504 lulus, control-plane 1374 lulus (2 gagal yang sudah dikenal di `test_core_missing.py`, 1 dilewati), controller 510 lulus (satu lari sebelumnya gagal pada `test_service.py` dan lulus saat diulang), distributor-core 86 lulus (1 gagal yang sudah dikenal di `test_independence`), `tests/integration/test_introspection.py` 35 lulus dan `test_jwt_profile.py` 3 lulus (bersama `test_api_key.py`, `test_client_cert_managed.py`, `test_policy.py` dan `test_fencing.py`: 85 lulus).
- [ ] Coarse scopes/claims/roles berasal identity tervalidasi; buang identity header client dan uji cross-tenant deny. Admin role bukan role pengguna API. **E2b1 (JWT saja):** identity dari JWT yang sudah diverifikasi, policy `authorization` (403 `forbidden`), strip `x-zaaf-auth*` dari request klien dan forward dari identity; sumber lain (introspection, API key, client cert) mengikuti di E2b2 dan E2c.
- [x] Uji client mTLS chain/expiry/wrong CA, mapping identity, cert rotation dan revocation/freshness; long-lived connection handling eksplisit. **E2d-1 (pemetaan statis) selesai:** listener `client_auth`, policy `client_cert`, kedaluwarsa dan revocation per request, generasi trust bundle, tanpa resumption, hot reload CA. **E2d-2 selesai:** key set `client_cert` dari control plane (pendaftaran, rotasi dan pencabutan tanpa revisi baru, kapabilitas `client_cert_sets`) diuji dengan `gatewayd --managed` dan control plane nyata (`tests/integration/test_client_cert_managed.py`); waktu dari revoke sampai penolakan pertama diukur pada satu node (median 0,54 dtk, maksimum 0,74 dtk dalam 20 pencabutan) dan dicatat sebagai pengukuran, bukan janji; batas 3 dtk/10 dtk spec 5.3 pada banyak node dan dengan notifikasi hilang tidak diukur. Bukti di `docs/ACCEPTANCE_MATRIX.md` (FR-35) dan `docs/evidence/credentials-e2d/README.md`.
- [ ] Tunjukkan batas outage/revocation per mode. Tidak menambah OAuth authorization server atau password database pengguna API. **E2b2:** perilaku API key dan freshness tercatat di `docs/OPERATIONS.md` dan diuji fungsional; angka waktu belum diukur.

### E3 — upstream health, ejection dan circuit breaker

**Target:** M1.1. **Depends:** V2/V3/V6/V7. **Files target:** runtime health/outlier/breaker, scheduler, metrics dan fault fixtures.

- [x] Bounded probe scheduler, healthy/unhealthy thresholds, half-open budget, recovery jitter, state fingerprint/reload dan all-unavailable 503.
- [x] Uji flapping, slow probes, partial/all failure, slow client, half-open storm, resource eviction dan no-starvation pada route sehat.
- [x] Retry tetap off; pengujian membuktikan tidak ada implicit replay POST/PATCH. Perubahan retry kelak memerlukan ADR dan gate idempotency/replay tersendiri.

Bukti (E3, Desember 2026): spec `docs/design/specs/2026-12-14-upstream-health-e3-design.md`. Unit test `crates/gateway-runtime/src/health/{state,select,registry,probe}.rs` (state machine dengan clock dan jitter injeksi, cap, half-open, scheduler 64 probe) dan `crates/gateway-runtime/tests/health.rs` (failover backend, carry-over). E2E `tests/integration/test_upstream_health.py`. `tests/integration/test_upstream_retry.py` lulus tanpa perubahan.

### E4 — response cache lokal opt-in

**Target:** M2-extension. **Depends:** E1+V4/V6/V7. **Files target:** bounded cache runtime, config/capability, metrics dan cache isolation tests.

- [x] Tetapkan supported GET/HEAD/conditional/Vary subset, max object/body/total bytes/entries/TTL, eviction/invalidation dan config fingerprint; unsupported semantics bypass secara eksplisit.
- [x] Security policy tetap dievaluasi pada cache hit; default bypass Authorization/Cookie/Set-Cookie/private/no-store serta error, SSE/WebSocket/gRPC/Range yang belum didukung.
- [x] 3a. Uji untuk cache publik (E4a): kebocoran antarpemanggil (request ber-identitas dan header di luar daftar tertutup dilewati), stale/invalidasi, conditional/304, stampede, cancellation/oversize dan cache poisoning. Tidak ada Redis/shared store wajib.
- [ ] 3b. Uji kebocoran principal/tenant dan partisinya (E4b, menunggu E2).

Bukti (E4a, Desember 2026): spec `docs/design/specs/2026-12-24-response-cache-e4-design.md`. Kotak 1 dan 2 terpenuhi untuk cache publik, dan kotak 3a terpenuhi; kotak 3b (partisi principal/tenant dan ujinya) menunggu E2 (E4b). Kotak 1, 2 dan 3a dicentang setelah run CI Linux lulus; kotak 3b tetap terbuka sampai E4b. Keputusan pemilik 28 Desember 2026: jawaban dengan `Content-Encoding` yang tidak diterima request tidak disimpan (`encoding_not_accepted`); 304 dinilai setelah response header modifier route; entri basi dihapus bila origin menjawab 200 yang tidak dapat disimpan karena sifat jawabannya. Unit test `crates/gateway-runtime/src/cache/{key,eligibility,admission,store,route,hooks,admin}.rs`, `crates/gateway-config/tests/response_cache.rs`, kontrak Pingora `crates/gateway-runtime/tests/cache_contract.rs`, E2E `tests/integration/test_response_cache.py` (62 kasus) dan `tests/integration/test_distribution.py` (managed), dijalankan di macOS dan di CI Linux amd64 dan arm64 (semua workflow lulus pada commit `e7d61f7`). Soak `tests/performance/cache_soak.py` 40 dan 70 detik tanpa kegagalan (build debug). Di CI Linux test overhead entri dan soak cache job Package (dengan pemeriksaan rss/fd) lulus. Belum dijalankan: benchmark `tests/performance/cache_hit_miss.py` (pengukuran performa ditunda, tidak ada angka performa) dan soak 24 jam.

### E5 — OpenAPI draft import dan request schema validation

**Target:** M2-extension. **Depends:** V1+U2, serta V2/V7 bila enforcement diaktifkan. **Files target:** bounded importer/validator, UI diff/warnings dan malformed-spec fixtures.

Rancangan: `docs/design/specs/2026-12-28-openapi-e5-design.md` dan ADR-023 (keduanya diterima 28 Desember 2026; E5a, pustaka `gateway-schema`, sudah diimplementasikan, selebihnya belum).

- [x] Pilih dan pin subset/versi OpenAPI+JSON Schema yang akan didukung lewat ADR sebelum implementasi; unsupported input ditolak/ditandai, tidak diinterpretasi diam-diam. **Bukti E5a:** ADR-023 (`docs/adr/DECISIONS.md`) dan spec E5 §5 menetapkan versi OpenAPI (3.0.x dan 3.1.x, JSON) dan subset JSON Schema; sisi JSON Schema ditegakkan oleh `crates/gateway-schema` (kata kunci di luar subset menjadi `SCHEMA_UNSUPPORTED_KEYWORD`, tidak pernah dibuang diam-diam): unit dan `crates/gateway-schema/tests/{compile_keywords,compile_limits,compile_refs,totals,validate_keywords,validate_budget,pattern,hostile}.rs`, korpus `tests/corpus.rs`, suite resmi `tests/suite.rs`, tes diferensial `tools/schema-oracle/tests/differential.rs` (crate terpisah di luar workspace, job CI `Schema oracle`) dan `scripts/check-schema-limits.sh` (110 mutasi atas batas dan aturan, dijalankan manual, bukan di CI; run penuh pada commit akhir: 110 terbunuh, 0 lolos, 0 rusak). Sisi versi OpenAPI (penolakan 2.0 dan 3.2 dengan nama) ditegakkan importer dan dibuktikan di E5c; ADR-023 mem-pin 3.0.x dan 3.1.x, dan rentang patch yang tepat (butir L4 spec §16) diverifikasi lalu dicatat di ADR-023 pada E5c sebelum importer menolak versi apa pun.
- [ ] Import lokal tanpa remote ref fetch otomatis, byte/depth/ref count/time cap; output hanya draft dengan provenance, review diff dan check Rust.
- [ ] Request validation opt-in per route, schema compiled saat prepare, capped body/depth/time, content type dan error pointer aman. Streaming bypass/reject mengikuti capability yang eksplisit.
- [ ] Uji recursive/external refs, hostile regex, malformed payload, memory cap dan route/schema mismatch; validasi domain tetap backend.

### E6 — studi backlog di luar komitmen rilis

**Consumes:** sisa BC-01/02/05/06/08 (edge Basic/Digest FR-83 dan gRPC-Web FR-79 kini profile R4/R7) dan developer portal dari BC-07; BC-03/04 kini E12/E8. **Produces:** keputusan per kandidat, use case, risiko, dependency, kontrak, acceptance test plan dan ADR jika diterima.

- [ ] Evaluasi Basic legacy, message signatures/replay, protocol translation, BFF/aggregation, developer portal dan shared cache. WAF, quota, environment dan hosted metering yang diterima pengguna mengikuti E7–E13, bukan hanya studi E6.
- [ ] Kajian BC-09–14: product catalog/developer portal, advanced conditional governance/OPA/debug, GraphQL/UDG, broker/event mediation, AI/MCP dan portable plugin ABI; masing-masing perlu use case/threat model dan acceptance sebelum menjadi runtime scope.
- [ ] Tidak menandai BC sebagai fitur tersedia atau acceptance runtime lulus. Kandidat yang diterima memperoleh FR baru, task implementasi dan gate tersendiri.

## 9. Management+, Operations+ dan integrasi screenshot tambahan

Task baru menambahkan source/kontrak hanya saat implementasi, tanpa melonggarkan schema sekarang. Requirement dan NFR tercantum pada [PRD](PRD.md); desain identity/admission/failover pada [rancangan teknis](TECHNICAL_DESIGN.md). Burst lokal FR-45 masuk V4; shared limiter/quota E8 tetap opsional untuk standalone.

### E7 — environment, release artifact dan promotion

**Target:** Management+ setelah M2 foundation. **Depends:** C1–C3/U3; K2/K3 untuk K8s view. **Files target:** CP environment/artifact/promotion domain+migrations, UI environment selector/diff/approval, integration promotion/source-ownership tests.

- [ ] Environment scope tenant+stage+deployment set+source owner, endpoint/secret references dan role bindings. Jangan memetakan request header bebas ke environment admin.
- [ ] Release artifact immutable dengan content hash/provenance; overlay mapping target non-secret direview. Promotion preflight memeriksa Rust config, capability, target secret/endpoint dan approval/content hash yang sama.
- [ ] If-Match target (412), konflik ownership (409), idempotent promotion operation, audit/outbox dan target generation baru; canary/ACK/NACK/partial terlihat, tidak ada klaim atomic lintas node/environment.
- [ ] Uji dev→staging→prod, approval separation-of-duties configurable, tamper/stale/concurrent promotion, missing secret, rollback generation baru, tidak membawa counter/key production. K8s flow menghasilkan manifest/change artifact untuk owner, bukan CP publish langsung.

### E8 — consumer plans, period quota dan shared burst

**Target:** Management+ opt-in. **Depends:** E7+E2+V4/V6/V7+C1–C3. **Files target:** CP consumer/plan/subscription/migrations; `python/quota-service/` proses terpisah dari CP; typed quota RPC contract; Rust runtime admission adapter/policy; tests quota concurrency/failover/clock.

- [ ] Consumer stabil dari identity tervalidasi, credential→consumer mapping versioned dan scoped; plan mengikat routes/method/environment, rate/burst/day/month. Tolak conflicting overlap; explicit all applicable constraints intersect, deny precedence.
- [ ] Dedicated authoritative admission service dengan PostgreSQL baseline, conditional updates transaksi atas seluruh applicable counters/buckets+dedup ledger sebelum permit. Identity DB berbeda dari CP; bounded workers/RPC queues/deadline/output, mTLS dan quota-policy version checks.
- [ ] Default kalender UTC day/month, biaya satu admission; key stable tenant+consumer+quota group+environment+window tidak mengandung credential/replica ID atau mutable revision. Plan update/rotate/scale/restart/rollback tidak reset budget. Reset/increase policy hanya aksi berizin+audit.
- [ ] Pilih strict consistency/durability profile: synchronous commit replication dan fenced primary sebelum klaim no-overshoot pada failover; unknown commit/ACK → lookup internal admission ID yang sama atau 503, tanpa permit spekulatif/fail-open. Async Redis/counter cache bukan strict default.
- [ ] Counter mencatat admission yang disetujui, bukan response sukses; backend failure tetap dihitung, tanpa refund otomatis. CORS preflight lokal dan offline explain tidak mengurangi consumer quota. Reject auth/policy/rate tidak mengonsumsi quota; seluruh shared decision atomik.
- [ ] Uji N=1.000 pada ≥3 DP/concurrency500/2.000 attempt, duplicates/lost ACK, daily+monthly atomik, UTC/leap month/clock jump, plan downgrade/revoke, rotate credential, tenant separation dan outage recovery. Bedakan quota/rate 429 dari store 503, expose usage/reset/freshness aman.
- [ ] Benchmark latency/throughput quota path terpisah, verifikasi backend tidak menerima request tanpa permit, DB access bounded dan credential/redaction; admission dedup bukan exactly-once backend.

### E9 — HA, safe rollout dan autoscaling VM/Kubernetes

**Target:** Operations+; VM sesudah C2/C3, K8s sesudah K3. **Depends:** V3/V6/V7+C1–C3; E8 untuk strict-quota profile. **Safe rollout di E9** adalah rolling update binary di belakang LB; config canary adalah C3. **Files target:** HA runbooks, LB health config, K8s HPA/PDB/topology/termination manifests, leader/fencing code dan chaos/load suites.

- [ ] Minimal dua DP lintas available failure domains, survivor capacity headroom, external LB/service, bootstrap/prepare/warm-up/readiness; remove-from-LB lalu drain bounded; WebSocket/SSE/gRPC tidak diasumsikan bermigrasi.
- [ ] CP API replica, publisher transaksi/outbox dan distributor single lease per set/epoch; controller Lease election, DB failover/recovery, secret bootstrap dan revocation fencing. DB/lease split-brain tidak memublikasikan state stale.
- [ ] K8s HPA autoscaling/v2 dengan resource requests, CPU target awal 60% (usulan lab), min2/max8, scale-down stabilization awal300s, resource limits dan metric freshness. Custom RPS/concurrency optional melalui adapter. PDB/topology/rolling-update mendukung planned disruption, bukan jaminan semua node failure.
- [ ] VM external scaler interface/runbook: metrics→operator provision→certificate enrollment→warm-up→LB register; scale-down deregister→drain→revoke. Tidak membuat cloud instance otomatis dari binary; provider adapter memerlukan credential/approval policy operator.
- [ ] Uji DP kill/node loss, CP leader/distributor failover, watch partition, DB outage/promote, 2→4 scale-out, missing metrics/capacity, flapping, scale-down long streams dan no unexpected quota multiplication. Simpan raw timeline/error/connection loss sesuai NFR-13/14/16.
- [ ] Region-wide DR, global active-active quota dan zero connection loss bukan default HA claim; dokumentasikan supported failure model, RPO/RTO/operator prerequisites.

### E10 — profil integrasi AWS

**Target:** Cloud opt-in setelah E2/E7; exporters dapat memakai V7. **Files target:** IAM principal policy adapter, Cognito profile, Lambda/SQS typed integration, credential provider dan collector fixtures; UI capability/status.

- [ ] Threat model IAM-aware ingress melalui trusted verifier/frontdoor: signed request-bound identity assertion, trusted issuer/mTLS, replay/time/body-target binding dan deny precedence; reject spoofed headers. Direct arbitrary SigV4 verification tidak diklaim. Outbound signing menggunakan SDK terawat/short-lived role credentials, region/service/resource allowlist.
- [ ] Cognito fixtures access token (token_use/client_id/scope/aud bila diprofilkan), wrong pool/client/type, key rotation/outage; tidak melemahkan JWT generik audience checks.
- [ ] Lambda synchronous invoke pin event v2.0 subset dan response mapping; body/binary/header/multi-value/cookie/errors/deadline caps. SQS SendMessage adalah native AWS service awal; additional action bukan arbitrary method request-controlled. Jangan retry write/invoke ambigu otomatis.
- [ ] CloudWatch metrics/log melalui collector/exporter versi terpin, scoped workload credentials, queue/batch/drop/backoff/canary. Cloud provisioning/billing tidak otomatis diaktifkan.
- [ ] Unit/fault fixtures + live sandbox account yang diprovisikan operator sebelum release klaim AWS compatibility; catat service/region/event/profile dan semua unsupported field. Tidak memakai screenshot sebagai conformance evidence.

### E11 — OpenAPI export dan client SDK

**Target:** Developer extension setelah E5. **Files target:** spec exporter, pinned generator pipeline, TypeScript/Python client smoke apps dan release metadata.

- [ ] Export subset OpenAPI dari API model/draft, secret redaction, provenance/version/diff dan warnings; unsupported tidak dihilangkan diam-diam.
- [ ] Generate TS/Python clients dengan toolchain/container terpin; spec/generator isolated, no remote arbitrary refs/post-generation shell. Deterministic output/checksum; tidak commit credential pada examples.
- [ ] Compile/type-check dan integration request/query/header/body/auth/error/cancellation tests; client write retries off default. Bahasa lain hanya sesudah capability/test baru.

### E12 — WAF integration dan bounded JSON body transform

**Target:** Security/transform extension setelah E1/V3/V7; bukan M1. **Files target:** versioned WAF engine/ruleset adapter dan update/rollback, declarative body-transform compiler, security/body/stream tests.

- [ ] ADR memilih engine/ruleset versi terawat dan supported protocol/body subset sebelum implementasi; detect/block/fail policies explicit, trusted rules, update hash/rollback dan false-positive tuning.
- [ ] Streaming inspection atau capped buffering sesuai capability; decompression ratio/input/output bytes/depth/CPU/memory/time budgets. Jangan gagal-open route wajib WAF; cancellation melepas resource.
- [ ] JSON template deklaratif whitelist tanpa eval/arbitrary code; request/response framing/content encoding diperbaiki. Auth resource constraints tetap konsisten; transform tidak mengubah protected identity/security data.
- [ ] Uji attack/malformed/bypass corpora, false positives, deep/compression bomb/oversize, engine crash/rules rollback; SSE/WebSocket/gRPC unsupported body rules ditolak saat configure. Bukan DDoS scrubbing atau arbitrary XML↔gRPC mediation.

### E13 — profil hosted dan usage metering opsional

**Target:** sesudah stabilisasi v1.0; P2. **Depends:** H1+E7/E8/E9, E10 hanya jika operator memakai AWS. **Files target:** dedicated-tenant provisioning adapter, managed runbooks, durable usage event/outbox/reconciliation dan billing-export contract.

- [ ] Dedicated deployment per tenant dahulu; lifecycle enrollment/TLS/secret/upgrade/backup/support dan ownership dioperasikan provider. Shared untrusted tenant runtime tetap non-goal; self-host license/CLI tetap berfungsi tanpa billing/vendor telemetry.
- [ ] Definisikan unit metering requests/bytes/options per profil; durable event IDs/outbox, period/rate version, dedup/reconciliation/correction audit. Prometheus sampled metrics/quota counters bukan sumber invoice final.
- [ ] Uji cross-tenant isolation, provision/upgrade failure, backup restore, duplicate/lost meter delivery, late events dan rate changes; shadow invoice/export ke adapter mock, tanpa automatic financial charge.
- [ ] Operator menentukan pricing/SLO/terms sebelum hosted release; requirement ini tidak berarti SaaS sudah berjalan atau harga AWS disalin.

## 10. Workstream Reverse Proxy & Ingress Controller — R1–R8

Acuan: [review vendor](research/GATEWAY_VENDOR_REVIEW_2026-12-12.md), [workstream specification](REVERSE_PROXY_INGRESS.md), [UI/menu](ui/REVERSE_PROXY_INGRESS_MENU.md). Semua task di bawah **planned**. Main M1 tetap HTTP1/2/native-policy/Lua/reload/telemetry; R6/R7 adalah profile terpisah, bukan implicit Pingora capability.

Dependency: `V1/V2/V6 → R1`; `R1 → R2`; `K1/K2/K3 + R1 → R3`; `R1/V3/V4/V6 + E1/E3 sesuai fitur → R4`; `V3/V6 + E9 untuk HA → R5`; `R1/V6 → R6`; `R5 + feasibility → R7`; `U1/U2/U3/U4 + R1 → R8` secara bertahap. E2 diperlukan untuk auth integration pada R4, E8 untuk quota-aware retries, K4 untuk conformance claim pada R3. UI R8 dapat mulai dari fixture V1 tanpa apply/runtime palsu.

### R1 — source/provider model, EntryPoints dan file discovery

**Target:** RP-L7 foundation. **Depends:** V1/V2/V6; model/explain dapat mulai setelah V1. **Files target:** config schema/model/IR/provider provenance, gateway runtime listener/source registry, file-watch adapter, provider failure/validation fixtures.

- [ ] Optional reusePort/systemd socket activation membutuhkan OS-specific FD ownership/lifecycle/security tests, tidak default semua platform.
- [ ] Pisahkan bootstrap bind/static config dari dynamic snapshot; socket change tetap RESTART_REQUIRED kecuali hot-binding capability telah diuji. Reject HTTP/UDP/QUIC port collision dan public admin binding yang tidak diizinkan.
- [ ] Qualified source IDs/provenance/version, owner-declared provider bundle/scope, endpoint-only versus route-authoritative privileges, deterministic collision rejection dan protected mandatory policy. Tidak ada field last-writer-wins lintas owner.
- [ ] Bounded typed provider events, debounce/coalescing/full resync/lease; API/socket fetch bekerja di control path, bukan callback per request. File watch rooted/atomic/size limit, symlink/duplicate/partial-write tests dan safe last-good.
- [ ] Security-critical deletion/revoke memasang fail-closed dependency denial sampai fresh valid snapshot; tidak tertahan whole-config invalid. Uji stale watch/lease expiry dan existing-stream drain policy sesuai scope.
- [ ] Typed rule grammar/regex complexity/priority/explain per adapter; native change tidak menimpa standard precedence. Semua field baru masuk schema/IR/serializer/capability/tests bersama.

### R2 — Docker/Swarm dan provider discovery adapters

**Target:** container discovery, kemudian optional additional providers. **Depends:** R1. **Files target:** isolated discovery connector(s), provider contract tests, container/metadata fixtures, deployment permission runbooks.

- [ ] Docker event/list+resync dan Swarm service/task/network/labels dibedakan; expose-by-default false, opt-in labels/network/port/constraints, credential refs dan API read policy.
- [ ] Hindari mount raw privileged socket pada public data plane. Proxy/socket isolation adalah operator configuration, bukan menganggap read-only mount menghilangkan daemon privilege.
- [ ] Tests start/stop/delete/health/network/port, stale/reconnect, malicious labels, missing API permission dan endpoint allowlist/SSRF. Tidak membaca label sebagai shell/template/plugin source.
- [ ] Additional adapter ledger: HTTP first setelah fixture gate; Consul Catalog/Nomad/ECS/KV (Consul/etcd/Redis/ZooKeeper) per adapter version, auth, watch/lease dan namespace tests. Jangan mengaktifkan semua hanya karena provider registry interface ada.
- [ ] Simpan per-provider available/planned/unsupported evidence. Knative resource discovery berada R3, bukan implementasi ulang Knative revision/autoscaler.

### R3 — Kubernetes Ingress, Gateway extensions dan migration

**Target:** Ingress profile setelah K1–K3; Extended/L4 sesudah gate terkait. **Depends:** R1+K1/K2/K3; R6 untuk L4; K4 untuk conformance. **Files target:** controller ingress/class/endpoint adapters, policy CRD/ExtensionRef schemas, scoped RBAC, migration importer dan cluster fixtures.

- [ ] Ingress networking.k8s.io/v1/IngressClass ownership/default handling, Exact/segment Prefix/host/TLS, Service/EndpointSlice readiness and deletion, Secret rotation dan truthful published status. Unsafe unsupported annotation/ImplementationSpecific tidak diinterpretasi arbitrer.
- [ ] Maintain Gateway API release/channel/profile ledger FR-20–24/65; Extended/Experimental L4 hanya aktif saat runtime/CRD/tests cocok. Same-intent fixtures menguji standard precedence, bukan menerapkan priority native secara global.
- [ ] Own ZAAF middleware/transport/policy extension group hanya bila standard API tidak cukup, dengan versioned schema, target refs/attachment precedence/grants/revoke/status. Tidak menyamar sebagai Traefik API group atau semua IngressRoute semantics.
- [ ] Knative Serving metadata adapter hanya profile eksplisit; control revision/scaling tetap Knative. Namespace/class/provider bundle boundaries wajib diuji.
- [ ] Migration assistant untuk supported Traefik/Ingress-NGINX subset: draft/diff/coverage/unsupported diagnostics, no snippet execution/remote ref fetch, no raw secret copy dan no auto-deploy. Record golden fixtures dan semantic mismatches.

### R4 — L7 routing, services, middleware dan auth/retry profiles

**Target:** RP-L7 dan advanced traffic bertahap. **Depends:** R1/V3/V4/V6; E1/E3 untuk transform/health, E2 untuk external auth, E8 untuk quota retry semantics. **Files target:** service graph/schedulers/affinity, middleware compiler, auth adapter, safe retry, transport profiles dan tests.

- [ ] Weighted/P2C/latency-aware scheduler profiles dibedakan dari service composition; DAG depth/width, health propagation, no-starvation dan bounded metric windows diuji dengan churn. Jangan menyalin algoritma vendor tanpa implementasi/test sendiri.
- [ ] Sticky opaque/signed cookie atau bounded hash key, flags/expiry/env isolation, dead-endpoint fallback dan tamper tests; cookie bukan address/authority dari client.
- [ ] Service weighted-canary/mirror/failover: shadow bodyless dan credential-redacted default, allow safe methods/targets, sample/fan-out/body/queue cap, no primary-response dependency dan no duplicate write replay.
- [ ] Typed reusable chain/order/phase/protocol binding dan required-policy enforcement. Header/rewrite/redirect/compress/error behavior menjaga security/framing/Vary/streaming; JSON/full-body E12 tetap capability terpisah.
- [ ] ForwardAuth fixed trusted endpoint/mTLS, metadata/header allowlists, identity sanitization, payload/queue/deadline/output cap dan fail-closed. Legacy Basic/Digest hanya opt-in strong profile lewat secret refs; no weak digest default atau public password store.
- [ ] Upstream transport/pool identity/TLS isolation, SNI/root/client cert verification dan explicit h2c. Trusted Forwarded/PROXY preface tests tidak mempercayai client IP header bebas.
- [ ] Retry initial profile bodyless GET/HEAD/pre-commit saja, attempts/deadline/backoff cap; no POST/PATCH/stream replay. One original admission/correlation/telemetry; internal retry tidak mendebit quota baru. Native M1 tetap retry off.

### R5 — automated certificates dan workload TLS identity

**Target:** RP-L7 certificates; advanced/HA profiles gated. **Depends:** V3/V6; E9 untuk multi-node issuance, E2 untuk identity integrations. **Files target:** certificate manager/resolver interfaces, ACME mock fixtures, restricted state storage, cert-manager integration dan advanced identity tests.

- [ ] Domain ownership/allowlist sebelum order, account/secret scopes, challenge endpoint routing tanpa bypass auth umum, renewal/backoff/rate budgets dan atomic cert activation. No issue-on-arbitrary-SNI behavior.
- [ ] K8s awal external issuer/cert-manager + Secret watch; standalone single-authority ACME HTTP-01/DNS-01/TLS-ALPN-01 hanya profile yang diuji. Test reachability/port mapping saat operator memakai 8080/8443 tanpa root.
- [ ] HA issuer lease/fencing/secret state/remote order reconciliation, bounded duplicates dan no order storm; shared acme file antar replicas bukan solusi default. Cert lifecycle tidak mengubah global source owner.
- [ ] SPIFFE SVID/trust-domain, Tailscale fixed daemon integration dan OCSP status/freshness adalah opt-in adapters masing-masing; key/source/endpoints tidak berasal untrusted cert/request. Test unknown/revoked/expired/outage/rotate.
- [ ] Mock CA/live-independent tests dahulu; public CA/production DNS issuance hanya pada operator-provisioned environment saat implementing gate, bukan bagian review dokumentasi ini.

### R6 — TCP/TLS passthrough dan UDP transport profiles

**Target:** L4 profile terpisah; tidak gate M1. **Depends:** R1/V6, E9 untuk HA. **Files target:** dedicated Rust transport adapter/runtime, protocol-aware IR, session/datagram registry, network security and interoperability tests.

- [ ] Feasibility report terhadap pinned dependencies; jangan menganggap ProxyHttp otomatis mengimplementasikan generic TCP/UDP. Pilih adapter via ADR tanpa mengubah HTTP request semantics diam-diam.
- [ ] TCP raw/pass-through/termination/SNI match, no-SNI/ECH behavior, half-close/backpressure, trusted PROXY, connection/rate/idle/drain limits. L7 policy pada encrypted passthrough ditolak sebelum apply.
- [ ] UDP tuple/session affinity, idle expiry, datagram cap/drop/rate and amplification controls; fixed target only, no unbounded relay. Metrics menyatakan packet/session bukan request HTTP.
- [ ] Uji full-duplex, bytes/datagram integrity, cancel/drain/overload/FD cleanup, tenant/env isolation dan endpoint revocation. Gateway API L4 CRDs baru diklaim setelah R3+K4 evidence yang sesuai.

### R7 — HTTP3/QUIC dan gRPC-Web protocol extensions

**Target:** QUIC/browser profiles, release setelah feasibility+interop. **Depends:** R5/V3, E1 CORS; R6 bukan bukti QUIC. **Files target:** isolated feasibility spike, optional Rust edge adapter, typed protocol capability/report dan real client harness.

- [ ] Audit pinned Pingora/TLS/dependency support dahulu; satu TLS backend per build tetap invariant. Jika perlu separate QUIC process, definisikan TLS termination/trusted hop/cert distribution/identity metadata dan resource boundary sebelum coding.
- [ ] H3 TLS1.3/ALPN/UDP/Alt-Svc, port collision, anti-amplification/address validation, 0-RTT reject writes, stream resets/drain, memory/CPU and HTTP1/2 fallback tests. No marketing HTTP3 claim bila spike gagal.
- [ ] gRPC-Web unary/server-stream dahulu, framing/base64/trailer/status/CORS/generated browser client/cancel limits; declare unsupported client/bidi streaming dan mapping metadata/auth/quota explicit.
- [ ] Simpan compatibility matrix yang membedakan edge HTTP3→internal HTTP2 adapter dari native end-to-end h3; hasil F1 HTTP tidak memenuhi gate ini.

### R8 — menu, diagnostics/provenance dan APIOps workflow

**Target:** shared browser/control views, bertahap mulai U1/V1. **Depends:** R1+U1/U2; apply/ACK U3/V6/C3; runtime topology U4/V7; E7/E11 untuk bundles/promotion tooling. **Files target:** console navigation/routes/resource inspector, typed diagnostics endpoints, lint/diff/bundle workflow dan browser tests.

- [ ] Exact group **Reverse Proxy & Ingress Controller** dengan 12 submenu pada [menu specification](ui/REVERSE_PROXY_INGRESS_MENU.md). API Routes/HTTP Routers dan Upstreams/Services berbagi canonical IDs/endpoints, tidak membuat dual config/write paths.
- [ ] Provider→listener→router→middleware→service/endpoint→TLS/transport graph menampilkan source/desired/active/lease/error/capability, no fake counts/runtime health. All sensitive views RBAC/redacted, insecure dashboard endpoint tidak disediakan.
- [ ] Protocol applicability dan unsupported/read-only/stale/partial/invalid state di form. L4 binding JWT/body middleware ditolak; K8s-owned config mengarah ke manifest/source workflow.
- [ ] Versioned bundle hash/signature/trust, static lint/dry-run/test/diff/impact dan approval/source ETags; no external auth/plugin call/traffic/quota debit pada dry run. Runtime diagnostic probing terpisah explicit action dengan network policy.
- [ ] Browser keyboard/screen-reader/reflow/DT Flow/fallback tests untuk seluruh view yang dirilis; konsep v2 tetap image reference dan tidak menjadi screenshot live menu baru.

## 11. Definition of done per task dan handoff

Task selesai bila perilaku yang disebut memiliki test, hasil test disimpan, interface dan dokumen sinkron, tidak ada secret di artefak, serta kegagalan bisa didiagnosis. Menulis source tanpa menjalankan gate belum menyelesaikan task. Menulis dokumen ini tidak menandai task implementasi sebagai selesai.

Fondasi F0 → F1 → V1 sudah selesai secara lokal sesuai evidence. Langkah berikutnya V2 menuju runtime M1 dan U1 → U2 untuk console; fitur E mengikuti dependensi masing-masing tanpa memperlebar gate M1 secara diam-diam. Estimasi kalender disusun sesudah kapasitas tim dan hasil spike tersedia.
