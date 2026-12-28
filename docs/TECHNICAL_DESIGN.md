# Rancangan teknis MVP

Baseline 10 Desember 2026; diperbarui 12 Desember 2026 untuk PRD v0.4, UI ungu/DT Flow serta environment/plans/quota/HA/cloud extensions. Parser/compiler/matcher, CLI check/explain dan eksperimen Pingora/Lua sudah diuji lokal. Runtime produksi, console, CP/controller dan ekstensi berikut masih target implementasi; schema saat ini tidak menerima field ekstensi yang belum dibuat.

## 1. Batas arsitektur

Data plane adalah satu proses Rust/Pingora. Admin lokal memakai HTTP di Unix domain socket, sehingga tidak membuka API tulis di listener trafik. Metrics memakai alamat loopback secara default. Lua berjalan pada executor terbatas di proses DP untuk plugin administrator tepercaya. CP dan controller Python menjalankan proses terpisah; plugin Python adalah proses lain dengan credential berbeda.

```mermaid
flowchart LR
  F[File JSON] --> V[Validator dan compiler Rust]
  K[Kubernetes API] --> C[Controller Python]
  A[Admin API Python] --> P[(PostgreSQL)]
  A --> D[Distributor konfigurasi]
  C --> D
  D -->|mTLS: snapshot dan secret bundle| V
  V --> S[Snapshot runtime immutable]
  S --> G[Proxy Pingora]
  U[Client] --> G --> B[Upstream]
  G --- L[Executor Lua terbatas]
  G -.-> X[Python plugin opsional]
```

CP managed dan controller K8s-native adalah mode kepemilikan berbeda. Distributor boleh berbagi library, tetapi dua sumber tersebut tidak boleh menerbitkan konfigurasi ke deployment set yang sama pada saat bersamaan.

## 2. Baseline teknologi dan penguncian versi

| Komponen | Pilihan desain | Penguncian ketika M0 dimulai |
|---|---|---|
| Proxy | Baseline awal 0.9.0; implementasi F0 memilih Pingora 0.9.1 | Exact version dan Cargo.lock; rationale patch pada dependency-baseline.json |
| TLS | Feature OpenSSL; satu TLS backend per build | Toolchain/image Linux dan library native dipin; SBOM |
| Async | Runtime Pingora; Tokio untuk kerja pendukung | Jangan memulai nested runtime di callback |
| Lua | Lua 5.4 melalui mlua, kandidat 0.12.3 | Feature lua54, vendored, send; tanpa LuaJIT/FFI pada M1 |
| Konfigurasi | JSON + JSON Schema 2020-12, Rust serde_json untuk runtime | Tolak unknown field dan duplicate object key |
| Snapshot | Arc immutable + ArcSwap sebagai kandidat | Jalur publikasi tunggal dan generation monoton |
| Python | CPython 3.13, FastAPI/Pydantic, grpc.aio | Lockfile exact diuji pada CI; tiga proses berbeda |
| State managed | PostgreSQL 17 sebagai baseline pengembangan | Migrasi berversi, outbox transaksi, backup/restore |
| Gateway API | Standard channel v1.7.0 sebagai baseline yang ditinjau | CRD dan suite conformance dari release yang sama |

Versi implementasi F0 aktual tercatat pada artifacts/dependency-baseline.json dan Cargo.lock: Rust 1.99.1, Pingora 0.9.1 dan mlua 0.12.3. OpenSSL native yang diuji lokal adalah 3.6.2. Komponen Python/PostgreSQL/Kubernetes tetap baseline rancangan untuk tahap berikutnya. Linux build/test menunggu CI. Dokumentasi API terbaru dan branch main tidak boleh menggantikan versi lockfile diam-diam. Primary source tersedia di REFERENCES.md.

## 3. Modul Rust dan arah dependency

`gateway-config` tidak mengimpor Pingora, Lua, atau Python. `gateway-policy` memakai tipe request/identity yang tidak bergantung pada socket. `gateway-lua` mengubah input yang sudah disanitasi menjadi tindakan terstruktur; tidak memiliki route compiler. `gateway-runtime` menjembatani semua itu ke callback Pingora. `gatewayd` mengatur CLI, lifecycle proses, dan wiring.

Kontrak interface target:

| Pemilik | Interface | Perilaku |
|---|---|---|
| gateway-config | `parse_config(bytes: &[u8]) -> Result<NativeConfig, ConfigError>` | Parsing ketat, tanpa I/O secret |
| gateway-config | `compile_config(config: NativeConfig, context: &CompileContext) -> Result<CompiledConfig, ConfigError>` | Resolve referensi, capability, konflik, route index |
| gateway-config | `select_route<'a>(config: &'a CompiledConfig, request: &RequestMeta) -> Option<&'a CompiledRoute>` | Pure matching; prefix berdasarkan segmen |
| gateway-policy | `evaluate_native(policy: &CompiledPolicy, request: &RequestMeta, identity: Option<&Identity>, state: &PolicyState) -> Decision` | Keputusan typed: continue/reject, tanpa network tersembunyi |
| gateway-lua | `execute(input: PluginInput, budget: PluginBudget) -> Result<PluginOutput, PluginError>` | Pekerjaan berjalan pada executor terbatas; adapter async menunggu hasil |
| gateway-runtime | `prepare(candidate: SnapshotCandidate, resources: &ResourceRegistry) -> Result<PreparedSnapshot, ApplyError>` | Persiapkan route, pool, TLS, plugin dan validasi bundle |
| gateway-runtime | `activate(prepared: PreparedSnapshot, store: &SnapshotStore) -> Result<ActiveRevision, ApplyError>` | Publish satu node dan catat hasil |

Definisi tipe berada pada file yang ditentukan dalam PROJECT_STRUCTURE.md. Interface gateway-config dan CLI check/explain telah diimplementasikan serta diuji pada V1; interface runtime/policy produksi lainnya masih merupakan kontrak tahap berikutnya. Callback Pingora mengikuti signature release yang dipin, bukan wrapper hasil tebakan.

## 4. Konfigurasi native dan model runtime

Native input menggunakan `apiVersion`, `kind: GatewayConfig`, `metadata.name`, serta `spec`. Contoh JSON di `examples/standalone/` divalidasi dengan schema di `contracts/config/`.

`spec` berisi listener, admin socket, timeout, resource limit, backend, route, policy dan binding plugin. M1 mendukung route global/per-route yang eksplisit; tidak ada implicit consumer override. Policy wajib digabung sebagai intersection constraint. Plugin transform tidak dapat menghapus authentication/limit yang sudah diputuskan.

Schema memeriksa bentuk data; compiler Rust memeriksa semantik: ID unik, target ada, listener/tls cocok, budget tidak melebihi batas host, policy terurut, dan capability tersedia. Alamat upstream tidak berasal dari header client. PathPrefix `/api` cocok dengan `/api` dan `/api/orders`, tidak `/apix`; metode dan hostname dinormalisasi dengan aturan yang terdokumentasi. Predicate query native juga memakai bentuk percent-encoded mentah yang sama dengan RequestMeta: ampersand pemisah tidak diizinkan dalam nama/nilai, tanda sama dengan dalam nama harus di-encode, dan tanda sama dengan di nilai tetap boleh. Path matching dan forwarding menggunakan representasi yang konsisten; tidak ada decode berulang yang membuat auth memeriksa path berbeda dari path backend. Malformed encoding dan framing ditolak lewat uji protokol.

Model runtime berbeda dari native input dan diberi versi sendiri: `gateway.runtime/v1alpha1+json`. Objek utamanya listener table, ordered match rules, action (`forward`, `direct_response`, `redirect`), weighted backend references, compiled policy bindings, credential/secret references dan source provenance. Route invalid Kubernetes dapat dikompilasi menjadi tindakan error yang diwajibkan spesifikasi, tanpa mempertahankan izin lama. M1 hanya menghasilkan subset forward; capability baru menambah serializer dan conformance tests bersama-sama.

Pencocokan Gateway API memakai precedence release upstream; user priority native tidak boleh menimpa precedence Kubernetes. Sumber resource dicatat dengan UID, generation, namespace/name untuk diagnosis dan perhitungan status.

## 5. Mapping pipeline ke Pingora

| Tahap produk | Titik integrasi yang dievaluasi | Kontrak |
|---|---|---|
| Pin snapshot, request ID | Awal pemrosesan request | Context menyimpan satu Arc snapshot |
| Route, JWT, local limit, Lua | `request_filter` atau early filter yang tepat pada versi dipin | Early reject berhenti sebelum upstream dipilih |
| Pemilihan backend | `upstream_peer` | Pool reuse, koneksi/TLS policy dan route berasal dari snapshot yang sama |
| Perubahan header | `upstream_request_filter` | Hanya mutation tervalidasi; Host/SNI ditentukan native config |
| Header respons | `response_filter` | Tidak memaksa full-body buffering |
| Streaming/trailer | Body dan trailer callbacks relevan | Default pass-through dan backpressure |
| Error/log | Error callback dan `logging` | Tidak mencatat credential; satu hasil request yang konsisten |

M0 membuktikan ordering, short-circuit, streaming dan cancellation terhadap source release. Jangan menjalankan `std::thread::sleep`, I/O filesystem sinkron, atau VM Lua yang menguasai worker di callback.

Retry default **off** pada M1. Penambahan retry hanya untuk operasi yang dapat diulang, sebelum response committed, dengan body replay budget dan batas percobaan. Timeout tidak membuktikan backend belum memproses request.

## 6. Lua SDK v1 dan executor

M1 hanya mengizinkan `before_upstream`, input header/route metadata yang di-allowlist, dan output `request_header_mutations`. Contoh `plugins/lua/add-header/plugin.lua` tidak membutuhkan fungsi internal gateway. Bentuk input tidak memuat authorization, cookie, body, atau query mentah kecuali capability spesifik yang kelak ditambahkan.

Mutation berupa daftar `{op, name, values}` sehingga multi-value header tidak dipaksa menjadi string tunggal. `set` mengganti seluruh nilai, `remove` menghapus. Gateway menolak CR/LF, pseudo-header, hop-by-hop header, `host`, `content-length`, `authorization`, `cookie`, dan identity header yang dilindungi. Penolakan output plugin menghasilkan 500 tanpa meneruskan request.

Satu bounded executor pool memiliki dedicated thread dan Lua state yang tidak dipakai bersamaan. Script dimuat pada prepare; environment per invocation membatasi global. Pool dipisahkan per bundle/version untuk menghindari leakage. Ukuran pool, antrean dan budget merupakan konfigurasi operator, bukan request-controlled.

Default usulan: 4 thread executor, antrean 128 invocation, deadline antrean 5 ms, eksekusi 10 ms, 100.000 VM instruction, memory state 8 MiB. Total budget terdiri dari antrean + eksekusi; overload mendapat 503, output invalid/error plugin mendapat 500. Instruksi dan deadline diuji dengan loop serta rekursi. Tidak ada host call jaringan pada M1. Native function panjang tetap merupakan risiko; library yang diizinkan juga memiliki batas input. Budget native allocation dipantau terpisah dari allocator Lua.

M2 boleh menambah response_headers/log setelah kontraknya diuji; tidak membuka full-body transform secara implisit. Plugin untrusted tetap di luar scope.

## 7. Authentication, limit, dan kesegaran

JWT M1: RS256 saja, trusted JWKS URL dari konfigurasi, issuer/audience wajib, exp wajib, nbf bila ada, clock skew maksimum 30 detik. Jangan mengikuti `jku`/`x5u` token. Kid tidak dikenal memicu refresh terbatas dengan singleflight dan backoff; tidak melakukan fetch per request.

Default JWKS: refresh 300 detik, maksimal umur cache 900 detik sejak successful fetch, dibatasi juga policy operator. Key yang sudah di-cache dapat dipakai selama masih diizinkan freshness policy; setelah batas tercapai request baru ditolak. Dokumentasikan bahwa revocation belum diketahui saat jaringan putus sampai refresh berhasil atau freshness habis.

Local limit memakai monotonic clock dan token bucket, key default route+client IP; claim identity hanya setelah JWT valid. IP berasal dari koneksi atau trusted proxy chain. Batas per-node tidak berubah menjadi batas cluster. State limit dibawa lintas reload bila policy ID dan fingerprint semantik tetap sama, sehingga reload tidak menjadi cara mereset quota. Perubahan policy yang disengaja memiliki aturan reset eksplisit.

## 8. Reload, snapshot, dan secret

Prepare memvalidasi config, plugin, secret/cert, serta resource yang dibutuhkan sebelum publish. Pergantian listener address/port belum hot-reload pada M1: ditolak sebagai `RESTART_REQUIRED`. Perubahan route, policy, backend dan plugin binding diaktifkan per request; perubahan sertifikat diuji sebagai capability terpisah sebelum dijanjikan hot rotation.

Snapshot dipublish atomik per node; request pin Arc hingga selesai. Maksimal 3 generation lama ditahan untuk stream. Jika akan melampaui batas, drain stream tertua selama maksimal 60 detik lalu tutup; operator mendapat event. WebSocket yang telah upgrade mempertahankan policy saat handshake; revocation darurat menggunakan drain aktif dan diterangkan pada runbook.

Native file di-reload hanya dari path yang ditetapkan saat startup. Admin API tidak menerima path filesystem arbitrer. Plugin bundle wajib berada di plugin root; resolve/canonicalize dan tolak symlink/path yang keluar dari root.

Metadata snapshot disk mencakup schema/generation/hash. Secret lokal memakai file credential yang dibatasi. Sejak E2a, node managed yang punya kapabilitas `secret_bundle` dapat menerima sertifikat dan private key listener HTTPS lewat secret bundle dari control plane: listener menamai secret itu dengan `tls.certificate_ref` dan `tls.private_key_ref`, dan nilainya hanya ada di memori node (tidak ditulis ke disk, log, atau status). File TLS yang di-mount operator tetap dipakai untuk listener berbasis file dan untuk `ca_file` upstream, dan path-nya harus berada di `files.allowed_roots` bootstrap. Disk cache node menyimpan snapshot terakhir yang di-ACK beserta state fencing, tanpa private key atau nilai secret, untuk offline restart. Cold restart tanpa file TLS yang di-mount tidak ready dan tidak membuka listener berbasis file; listener yang memakai reference baru dibuka setelah control plane mengirim bundle lagi, dan sampai saat itu node tetap `waiting_for_snapshot`.

## 9. CLI dan admin lokal

| Perintah target | Hasil |
|---|---|
| `gatewayd check --config FILE --output json` | Structural+semantic validation; tidak membuka listener |
| `gatewayd serve --config FILE` | Startup dan readiness sesudah snapshot valid |
| `gatewayd explain --config FILE --host HOST --method GET --path /api/orders` | Route/action terpilih; tidak mengevaluasi auth/plugin atau menghubungi upstream |
| `gatewayd reload --socket /run/gateway/admin.sock` | POST reload pada path config startup |
| `gatewayd status --socket /run/gateway/admin.sock` | Revision, readiness, capability, last apply error tanpa secret |

Exit code: 0 berhasil; 1 konfigurasi/validasi; 2 argumen CLI; 3 I/O, permission atau runtime unavailable. Error JSON: `code`, `pointer`, `message`, dan `request_id` bila relevan. Tidak menyertakan nilai secret.

Admin lokal: `GET /health/live`, `GET /health/ready`, `GET /v1/status`, `POST /v1/reload`. Unix socket mode 0660 dengan group operator; akses reload berarti memiliki privilege mengubah gateway melalui file yang dapat dibaca service. Metrics berada di loopback dan memerlukan policy jaringan bila dibuka ke collector remote.

## 10. Managed CP Python

CP memakai FastAPI untuk administrasi dan grpc.aio untuk distribution. PostgreSQL menyimpan deployment set, node identity, draft, immutable revision, rollout, audit dan outbox. Publish dilakukan dengan transaksi generation allocator+revision+outbox, sehingga crash tidak menghasilkan revision sukses yang tidak pernah didistribusikan. Distributor memproses outbox secara idempotent.

Admin authentication memakai IdP OIDC eksternal: token diverifikasi sesuai issuer/audience; tidak membangun authorization server. Role minimum `viewer`, `editor`, `publisher`, `admin`; editor tidak dapat publish. Enrollment memakai identitas mTLS node dengan authorization deployment set; request client tidak menentukan scope hanya dari field payload.

API target:

- `PUT /api/v1/deployment-sets/{id}/draft` menyimpan candidate config (draft per deployment set, `If-Match` versi draft), returns 200 + versi draft.
- `POST /api/v1/deployment-sets/{id}/draft/validate` menjalankan validator Rust yang sama melalui proses helper JSON stdin/stdout dengan ukuran/deadline terbatas.
- `POST /api/v1/deployment-sets/{id}/publish` membutuhkan publisher (mode rollout `immediate` membutuhkan admin), validation hash cocok dan `If-Match` active revision; returns 201 + revision dan objek rollout.
- `GET /api/v1/deployment-sets/{id}/nodes` melaporkan desired/active generation per node, cohort rollout dan staleness.
- `POST /api/v1/deployment-sets/{id}/rollback` membutuhkan admin dan `If-Match` active revision; memilih konten revision terdahulu dan menerbitkannya sebagai generation baru ke semua node sekaligus.
- `POST /api/v1/deployment-sets/{id}/rollouts/{rollout_id}/halt` membutuhkan publisher; `POST …/rollouts/{rollout_id}/promote` (forced) membutuhkan admin.

Entity tag dan If-Match memakai precondition HTTP: kegagalan If-Match menghasilkan 412. Error 409 untuk konflik domain generation/source ownership yang bukan failed HTTP precondition, 422 untuk config invalid secara semantik, 400 untuk malformed input, 403 untuk role/scope salah. Audit publish dan rollback wajib transaksional; log analytics tidak menggantikan audit.

## 11. Distribution protocol

`control.proto` mendefinisikan bidirectional stream. DP mengirim Hello dengan node identity, deployment set, schema/capability dan active generation. CP mengirim satu full snapshot aktif terbaru; reconnect tidak memerlukan replay seluruh history.

Envelope memuat `source_id`, `epoch`, `generation`, `snapshot_id`, format payload, SHA-256 payload, secret bundle (sejak E2a node yang punya kapabilitas `secret_bundle` memeriksa bundle dan digest-nya, lihat [OPERATIONS](OPERATIONS.md#managed-mode-c2); node C3 yang lebih lama menolak bundle tidak kosong dengan `SECRETS_UNSUPPORTED`) dan batas staleness `max_stale_seconds`. Runtime payload mengikat setiap secret reference pada versi dan SHA-256 material; secret ID/version tidak boleh dipakai ulang untuk konten berbeda. Gateway memverifikasi digest bundle sebelum aktivasi, sehingga perubahan secret tidak tersembunyi di balik hash config yang sama. Generation monoton di dalam epoch; epoch baru hanya diterima lewat enrollment/administrative fencing, bukan karena string epoch berbeda. Rollback tidak menurunkan generation. Pengiriman duplikat generation+hash di-ACK idempotent setelah konsistensi envelope diperiksa; generation sama dengan hash berbeda ditolak.

DP mempersiapkan lalu mengaktifkan candidate sebelum ACK. NACK tetap melaporkan revision aktif terdahulu. Tidak ada klaim all-node atomicity. Canary rollout mengaktifkan subset node dahulu; node baru tidak menerima trafik sampai snapshot dan secret tersedia. CP outage secara default tidak membatasi static route: node tetap menyajikan config aktif tanpa batas waktu. Deployment set dapat memilih batas staleness minimal 1800 detik yang disimpan pada revision; jamnya dihitung sejak pesan terakhir yang diterima dari CP, dan sesudah batas node menjawab 503 `config_stale` dan tidak ready. Freshness JWT/secret tetap terpisah.

## 12. Plugin Python eksternal

`plugin.proto` mendukung `BEFORE_UPSTREAM` pada M2 (`Execute` dan `Describe`). Request berisi method, path efektif tanpa query, route ID, request ID, header yang dipilih tiap binding (`input_headers`; `authorization`, `proxy-authorization` dan `cookie` tidak pernah dikirim) dan sisa timeout. Tidak ada body atau credential default. Hasil berupa continue atau reject dan mutation (`set`, `append`, `remove`) yang divalidasi seperti Lua, dengan satu tambahan: tiap binding menyatakan `owned_headers`, satu-satunya header yang boleh diubah plugin. Reject hanya diterima bila binding menetapkan `allow_reject: true` (status 4xx, body dan header terbatas).

Default per server: UDS lokal, maksimal 64 in-flight, antrean 128 dengan batas tunggu 5 ms, request 32 KiB, jawaban 16 KiB, circuit terbuka 10 detik setelah 5 kegagalan beruntun yang dihitung. Default per binding: deadline 20 ms dan `failure_mode: closed`. Gateway membaca jawaban `Describe` dengan batas tetap 1 MiB, bukan `max_response_bytes`. Server berjalan sebagai unit systemd terpisah (`gateway-plugin.service`, user `gateway-plugin`, tanpa credential CP, DB atau admin); `gatewayd` tidak pernah memulai, menghentikan atau me-restart-nya. Server dan SDK ada di `python/plugin-server`.

Handler plugin berupa fungsi `async` dalam satu event loop; RPC deadline dan cancellation menghentikan pekerjaan kooperatif. Handler yang menahan CPU atau memblokir loop menghentikan ping watchdog systemd (`WatchdogSec=10`), sehingga proses dimatikan dan di-restart; selama itu semua panggilan ke server tersebut gagal (sekitar 10 detik). Pool worker process yang dapat diterminasi per deadline belum ada (C4e). Tidak ada subprocess per request.

Fail-closed adalah default; fail-open hanya untuk enrichment yang ditandai optional (`allow_reject: false` dan `owned_headers` tidak kosong, dipaksakan compiler) dan membuang header milik plugin dari request saat plugin dilewati. Hasil header tidak dapat mengubah route atau policy keamanan yang sudah dievaluasi. Node managed memakai plugin server yang sama: definisi server dan binding ikut snapshot, kode plugin dan konfigurasi server tidak pernah didistribusikan, dan `socket_path` harus berada di dalam `files.allowed_roots` bootstrap (`PATH_NOT_ALLOWED`).

## 13. Kubernetes-native

M3 memakai **pre-provisioned DP Deployment dan Service**, satu deployment set per Gateway pada scope preview; controller belum menjadi cloud load balancer provisioner. ClusterIP Service backend digunakan pada preview. Dengan pilihan ini, Kubernetes melakukan endpoint balancing; controller belum memilih Pod IP langsung. Headless Service/ExternalName ditolak pada preview sampai perilaku discovery/SSRF dirancang dan diuji. EndpointSlice menjadi kebutuhan bila endpoint-aware balancing ditambahkan.

Controller Python memantau GatewayClass/Gateway/HTTPRoute/GRPCRoute/ReferenceGrant/Secret/Service serta namespace untuk allowedRoutes. RBAC membatasi namespace yang dikelola. Leader election melalui Lease; antrean keyed dan rate-limited; reconcile idempotent; watch putus memicu reconnect/relist dan resync penuh.

Pada preview, pemetaan Gateway UID → deployment set ditetapkan operator melalui konfigurasi controller dan tidak boleh diubah oleh developer route. CA serta node certificate diprovisikan operator pada bootstrap; otorisasi distributor memakai daftar deployment set/node yang berasal dari bootstrap ini. Native preview tidak memerlukan enrollment database managed CP.

Resource → dependency graph → validitas attachment/ref → runtime config → validate/prepare/publish → ACK → status. Accepted/ResolvedRefs diperbarui menurut hasil semantik; Programmed hanya pada resource yang mendefinisikannya dan setelah konfigurasi relevan aktif. Status update memakai optimistic concurrency; observedGeneration harus sesuai. ReferenceGrant tidak diberi status buatan karena resource tersebut tidak mendefinisikan status pada baseline ini.

Grant deletion dan object deletion diproses sebagai perubahan izin, bukan invalid whole-config yang membuat izin lama tetap hidup. Bila satu rule invalid, terapkan perilaku error/partial invalidation menurut release yang dipin, tanpa membocorkan keberadaan target lintas namespace yang tidak diizinkan.

Target revocation lima detik hanya berlaku saat API server, controller dan DP terhubung. Node yang terputus tidak dapat mengetahui pencabutan seketika. Default snapshot K8s-native memiliki lease 60 detik yang diperbarui maksimal tiap 20 detik hanya saat state sumber tersinkronisasi dan konektivitas API sehat; bila lease habis, request baru ditolak dan readiness turun. Heartbeat koneksi DP saja tidak memperpanjang lease sumber. Perilaku ini diuji ketika watch/API atau distributor terputus, dan tidak diwarisi dari TTL route statis managed 24 jam. Revocation pada stream yang telah terhubung membutuhkan drain eksplisit.

v0.3 adalah preview subset. M4 membuat feature ledger dan menyelesaikan semua Core feature dari profil yang akan diklaim. Extended hanya diaktifkan jika ada test. Unimplemented field/filter tidak diabaikan diam-diam; status menyatakan unsupported sesuai semantik upstream. Kubernetes Service/address provisioning yang diperlukan suite resmi ditambahkan sebelum mengklaim profil tersebut. Menjalankan subset conformance suite bukan bukti lulus full profile.

Native policy custom group memakai `gateway.example.org` selama pengembangan; public domain menjadi release identity decision. Standard auth/rate-limit features yang tersedia pada release dipilih lebih dahulu; extension memiliki batas portabilitas eksplisit.

## 14. Deployment dan pengoperasian

VM: Linux amd64/arm64, user `gateway` tanpa root, port 8080/8443, `/etc/gateway` konfigurasi dan credential, `/run/gateway` socket, `/var/lib/gateway` state terbatas. Instalasi menyiapkan ownership sebelum systemd start. systemd spec terdapat di deploy/vm.

Container: non-root, filesystem read-only kecuali runtime/state, resource request/limit, readiness dan graceful termination selaras 60 detik drain. Jangan membuka Admin API tulis ke jaringan publik. Kubernetes tidak memasang database CP bila memakai mode K8s-native.

Rollback binary memerlukan schema compatibility; revision terbaru tidak otomatis dapat dibaca binary lama. Deployment preflight memeriksa min-runtime dan capability. Mixed-version cluster hanya menerima snapshot yang didukung seluruh target atau dikelompokkan berdasarkan kemampuan.

## 15. Observability dan validasi

Metrik minimum: request count/status/error class, gateway stage latency, upstream latency, connections/streams, executor queue, plugin errors/deadlines, auth rejection, local limit rejection, active generation, apply errors, CP disconnect age. Label memakai route ID/template; tidak memakai token, raw URL/query, atau consumer ID bebas.

NFR baseline diperiksa terpisah dari profil auth/plugin. p99 tambahan produk didefinisikan sebagai p99 durasi stage internal per request (route+policy+queue+plugin+gateway scheduling yang dapat diinstrumentasi); perbandingan end-to-end direct vs proxied menjadi eksperimen tambahan, bukan pengurangan dua p99. Network transit/upstream time dilaporkan agar batas pengukuran jelas.

Kumpulan uji wajib: protocol compatibility, malformed HTTP/framing, semantic config, hot reload concurrency, JWT/JWKS outage, Lua budget/state leakage, CP partition/restart, secret bootstrap, Python cancellation, cross-namespace revocation, conformance dan 24-hour soak. Artifact checker pada paket desain hanya memeriksa dokumen/kontrak/contoh; tidak menggantikan pengujian tersebut.

## 16. Browser console dan design system

Web console adalah surface administrasi terpisah dari listener trafik, dengan React/TypeScript/Vite sebagai target frontend dan Python API same-origin. Preview/local adapter U2 tidak memakai PostgreSQL; managed U3 memakai CP saat tersedia. Server hanya menyajikan asset dan endpoint console yang dibatasi; fallback SPA tidak menutupi error `/api`. Standalone file/CLI tetap tanpa Python.

Acuan tunggal komponen/palet/font: [design system](ui/DESIGN_SYSTEM.md); alur dan API: [rancangan UI/UX](ui/WEB_CONSOLE_DESIGN.md); visual: [konsep v2](ui/concepts/zaaf-gracia-routes-purple-v2.png). Sidebar ungu gelap, workspace lavender terang, kartu putih dan DT Flow 400/500/600/700. Font lokal tersedia; distribusi binary webfont belum disertakan. Gambar tidak membuktikan penggunaan font aktual.

UI menyimpan **satu draft dokumen berversi**, bukan CRUD yang meninggalkan referensi setengah valid. U2 memanggil CLI yang ada dengan file sementara privat, argv, size/output/deadline caps dan cleanup; stdin helper perlu implementasi terpisah. Hasil check/explain diberi content hash/version; hasil terlambat tidak boleh menggantikan state draft yang sudah berubah. U3 apply bergantung V6/C1–C3 dan baru aktif setelah ACK; U4 membaca provenance dan telemetry nyata. K8s-owned resources read-only pada UI.

Admin identity/cookie/CSRF/RBAC tidak dicampur dengan identity pengguna API. Prototype memakai data contoh tanpa secret nyata; endpoint jaringan memerlukan proteksi pengelolaan sesuai surface yang dirilis. Tidak ada API untuk shell command arbitrer, SQL bisnis, atau eksekusi Lua di browser.

## 17. Semantik HTTP dan diagnosis kegagalan

FR-27/30 adalah kontrak pengujian pada V2/V3/V7/C1, bukan klaim protokol dari poster. Status upstream valid dipertahankan. Default proxy tidak mengubah respons aplikasi menjadi format error gateway. Admin/console yang kita miliki memakai Problem Details (`application/problem+json`, type/title/status serta extension code/request_id dan errors pointer yang aman); error CLI JSON tetap backward compatible. Header error diagnosis dari upstream tidak dipercaya sebagai metadata internal.

| Kejadian milik gateway / surface admin | Kontrak target |
|---|---|
| HTTP request malformed atau batas target/header/body | 400 atau 414/431/413 sesuai kasus; setelah content committed gunakan safe close/reset, bukan status baru |
| HEAD atau status 204/304 | Tidak mengirim response content; metadata/framing mengikuti protokol |
| Credential API hilang/invalid | 401 dengan challenge yang sesuai profil auth; tidak membocorkan token atau penyebab kriptografis rinci |
| Policy akses menolak | 403 atau concealment policy eksplisit; tidak dianggap bukti bahwa authentication selalu berhasil |
| Tidak ada native route | 404, code no_route; upstream 404 tetap milik upstream |
| If-Match gagal / konflik domain admin / config semantik invalid | 412 / 409 / 422; version token dan field pointer yang aman |
| Local bucket habis | 429; Retry-After hanya bila dapat dihitung dari limiter |
| Respons upstream invalid / upstream timeout | 502 / 504 sebelum committed, sesuai error classification; bukan penulisan ulang respons 500 yang valid |
| Tidak ada endpoint eligible, admission/executor penuh | 503, distinct internal reason codes tanpa secret |
| Error internal atau output plugin tidak valid | 500 (`plugin_failed` untuk plugin); pesan publik generik, detail aman terikat request ID |
| Plugin Python tidak tersedia, melewati deadline atau penuh, pada binding fail-closed | 503 dengan kode `plugin_unavailable`, `plugin_timeout` atau `plugin_overloaded`; request tidak diteruskan ke upstream. Binding fail-open melewati plugin dan membuang header milik plugin |
| Snapshot managed menyebut plugin server di luar `files.allowed_roots`, server yang tidak dapat dihubungi, atau plugin yang tidak ada | NACK permanen `PATH_NOT_ALLOWED`, `PLUGIN_UNAVAILABLE` atau `PLUGIN_INVALID`; node tetap melayani snapshot sebelumnya bila ada, dan rollout berhenti di canary |

Metadata internal mencatat error origin client/gateway/upstream/dependency, stage dan retryability yang ditentukan gateway. Request ID yang datang dari luar dibatasi/diteruskan sesuai trust policy; ID tidak memuat credential. Log tidak mencatat raw query/body; diagnostic UI tidak menyimpulkan root cause hanya dari status. gRPC memakai status/trailer semantics; HTTP status 200 tidak berarti gRPC sukses. Browser tidak melakukan retry write diam-diam.

Dasar protokol: [HTTP semantics](https://www.rfc-editor.org/rfc/rfc9110.html), [HTTP/1.1 framing](https://www.rfc-editor.org/rfc/rfc9112.html), [HTTP/2](https://www.rfc-editor.org/rfc/rfc9113.html), [Problem Details](https://www.rfc-editor.org/rfc/rfc9457.html).

## 18. Urutan policy dan perluasan kontrak

M1 tetap route→JWT→local limit→Lua header-only→upstream. E1 menambah transform **native deklaratif** yang berbeda dari plugin Lua. Desain E1 wajib menyelaraskan original/effective path, route ownership dan authorization resource; tidak boleh auth memeriksa resource A lalu rewrite diam-diam ke B. Protected auth/identity/Host/SNI/framing headers ditentukan native config, bukan output script. Policy enforcement tetap berlangsung pada cache hit. E1 tidak membuka full-body transform atau network host call Lua.

CORS opt-in beroperasi pada route dan diputuskan eksplisit sebelum preflight response; preflight hanya meluluskan negosiasi browser. Request aktual tetap melalui auth/limit/IP policy, termasuk pada cache hit. Origin allowlist tidak direfleksikan tanpa validasi, credentials tidak dengan wildcard, Vary/response header ownership konsisten. [Fetch CORS](https://fetch.spec.whatwg.org/#http-cors-protocol)

E2 memperkenalkan CredentialRef dan Identity profile versioned: issuer/audience/expected token use/type berdasarkan IdP yang dipercaya, tanpa menganggap decode sebagai verify. ID token dan refresh token tidak diterima pada API access-token profile. Verifier API key memakai metadata+secret provider terpisah dari config yang dapat diekspor; raw key tidak masuk snapshot publik. Opaque token introspection dibatasi TLS endpoint, deadline, cache lifetime terhadap expiry dan revocation freshness, singleflight dan fail-closed. Tenant/consumer ID tidak menjadi metric label bebas. [JWT BCP](https://www.rfc-editor.org/rfc/rfc8725.html), [introspection](https://www.rfc-editor.org/rfc/rfc7662.html)

OIDC admin login dan JWT API verification tidak otomatis menjadikan produk OAuth authorization server. CP–DP mTLS, upstream TLS verification dan downstream client mTLS memiliki trust store/identity/rotation contract terpisah. IP policy hanya memercayai peer chain yang dikonfigurasi. Basic/HMAC tetap studi E6; WAF kini FR-54/E12 dan distributed consumer quota FR-43/44/45/E8. Semuanya tetap planned, dengan kontrak/gate sendiri, tanpa menambah dependensi M1.

E3 health/outlier/circuit breaker menyimpan state pada registry per endpoint/policy fingerprint; probe scheduling bounded dan cancellation-aware, bukan task tak terbatas per request. Semua endpoint unavailable menghasilkan 503; retry tetap off. Shared rate limit bukan konsekuensi menambah health checks.

## 19. Cache, payload schema dan telemetry opsional

E4 cache lokal dibatasi per deployment/route/config fingerprint, byte/entry/object/TTL dan eviction. Default bypass authenticated/cookie/private/no-store/Set-Cookie, error, streaming dan unsupported range semantics. Key construction mencakup authority/method/target serta Vary yang didukung; tidak memasukkan credential mentah. Conditional GET/HEAD/304 dan invalidation memiliki fixtures; unsupported response tidak disimpan. Cache storage opsional dan tidak menambah Redis sebagai dependensi M1. Ini subset rancangan yang harus diuji terhadap [HTTP caching](https://www.rfc-editor.org/rfc/rfc9111.html).

E5 adalah kontrak baru terpisah dari JSON Schema konfigurasi gateway. OpenAPI importer lokal tidak fetch arbitrary references, memiliki graph/depth/regex/byte/time limits dan hanya menghasilkan draft; Rust compiler memeriksa hasil. Request validation opt-in membutuhkan parser/body budgets dan explicit streaming behavior. Database/schema bisnis/pagination tetap backend.

V7 diperluas menjadi metrics Prometheus-compatible, structured log dan optional OpenTelemetry export melalui bounded queue. Ekspor tidak memblokir forwarding ketika collector gagal; dropped records/queue pressure terukur. Integrasi Grafana/collector/ELK memakai contoh yang dapat diuji, bukan dependency wajib. Analytics UI selalu menyebut sumber, time window, aggregation, sampling, retention dan freshness; ketika disconnected menampilkan jumlah objek konfigurasi/no data. Tidak ada dashboard angka buatan.

## 20. Environment, deployment stage dan promotion — E7

Environment adalah scope administratif berversi, berbeda dari API version. Relasi target: Tenant → Environment → DeploymentSet(s); satu deployment set memiliki satu source owner dan satu environment. Endpoint listener/hostname atau prefix yang diprovisikan operator menentukan trafik ke deployment set, bukan header client yang dapat memilih scope admin. Nama dev/staging/prod adalah default yang dapat dikustomisasi. Resource K8s tetap dimiliki Kubernetes, dengan mapping namespace/Gateway/set eksplisit.

| Domain object target | Kontrak |
|---|---|
| Environment | tenant_id, environment_id, stage name, source owner, allowed deployment sets, RBAC, endpoint bindings dan secret reference namespace |
| ReleaseArtifact | immutable artifact_id, source config hash, schema/min-runtime/capabilities, plugin bundle versions/digests dan provenance; tanpa secret material |
| PromotionIntent | source artifact+hash, target environment/set, reviewed target mapping+hash, expected target ETag, actor/approval bindings, operation_id |
| TargetRevision/Rollout | resolved target snapshot hash, target secret versions/digests, generation baru, canary group dan desired/active/ACK inventory |

Promotion menjalankan target-specific prepare: resolve mapping upstream/endpoint dan **references** secret di target, compiler Rust, supported capability/plugin digests, minimum runtime, RBAC dan approval policy. Approval mengikat artifact hash, target/mapping hash, approver dan expected revision; edit apa pun membatalkannya. Aturan separation-of-duties dapat diwajibkan untuk production. Artifact source immutable tetap sama, tetapi target rendered snapshot dapat berbeda karena mapping; keduanya diikat dalam audit. Tidak menyalin credential/counter/subscription source secara implisit.

Intent yang lolos preflight masuk transaksi C1 revision/generation/audit/outbox, target If-Match gagal 412, source-owner conflict 409. operation_id idempotent tidak menerbitkan ulang generation untuk retry HTTP yang sama. Canary/ACK/NACK/partial mengikuti C3; tidak ada janji lintas-node atomicity. Rollback memilih artifact/mapping lama yang masih aman, menjalankan preflight baru dan menghasilkan generation baru dengan secret target yang valid, bukan menghidupkan credential yang dicabut.

K8s-owned promotion hanya menghasilkan desired manifest/change artifact dengan provenance dan hasil validasi untuk GitOps/administrator; controller mengamati perubahan resource dan menulis status. CP tidak mendistribusikan snapshot managed langsung ke set tersebut. Interaksi dengan Git provider otomatis bukan prasyarat dan belum diimplementasikan.

API target tambahan (belum endpoint tersedia): environment CRUD scoped; release-artifact creation/read; promotion preview/diff; approve; execute; operation/rollout status. Semua command perubahan memakai authorization, ETag/version token dan audit. Source environment dan target harus memiliki mapping yang diizinkan; daftar secret hanya metadata/references, bukan isi secret.

## 21. Usage plans, consumer quota dan burst — E8

### Model identity dan entitlement

Consumer adalah stable principal hasil authentication: tenant+trusted issuer/subject atau managed consumer yang diikat API key/mTLS. Raw key, token, IP arbitrer dan nama pod bukan consumer ID. Beberapa credential yang dirotasi dapat menunjuk consumer yang sama; satu credential tidak boleh memilih consumer ID lain lewat header. Plan mengatur entitlement/budget setelah authentication dan native authorization, bukan mekanisme login.

UsagePlanVersion berisi API/route/method set, environment scope, refill r, burst B, day/month limits dan quota_group_id stabil. Subscription mengikat consumer ke plan serta effective/expiry/revocation metadata. Overlap subscription ambigu untuk resource/env yang sama ditolak. Bila kebijakan berlapis sengaja dibuat, constraints beririsan (global/route/consumer) dan deny precedence berlaku; limit tidak dijumlahkan. Usage-plan entitlement tidak menghapus JWT scope/IP/WAF checks.

Default period key: `(tenant, consumer, quota_group, environment, window_kind, UTC_window_start)`. Daily reset 00:00 UTC, monthly tanggal 1 UTC; kalender menggunakan authority clock, bukan clock per DP. Quota group tetap sama saat revision/credential/replica berubah; limit version disimpan terpisah dari counter. Multi-environment shared group hanya lewat konfigurasi admin eksplisit; default isolasi environment. Reset counter/increase allowance adalah command berizin+audit, bukan efek publish/rollback. Downgrade di bawah usage saat ini langsung menolak admission berikutnya; tidak memberi sisa budget negatif.

### Semantik hitung dan alur keputusan

Satu request yang **diizinkan masuk** mengonsumsi satu unit, terlepas backend kemudian sukses, timeout atau client disconnect. Tidak ada refund otomatis. Local CORS preflight yang tidak diteruskan dan CLI static explain tidak dihitung. Shared plan rate/burst dan seluruh day/month budgets diputus atomik; jika salah satu menolak, shared quota tidak dikurangi. Local overload guard dapat menolak lebih dulu; debit local guard tidak diklaim sebagai invoice atau counter consumer.

```mermaid
sequenceDiagram
  participant D as Rust data plane
  participant Q as Quota service opsional
  participant S as Authoritative store
  participant U as Upstream
  D->>D: Snapshot + route + trusted identity + local/security checks
  D->>Q: Admit(internal admission_id, consumer, policy version, cost)
  Q->>S: Transaction: verify version, dedup, buckets + daily/monthly budgets
  S-->>Q: Durable permit / exhausted / unavailable
  Q-->>D: Permit, or reject with safe code/reset
  D->>U: Forward only after confirmed permit
```

Quota service adalah proses opsional **terpisah dari CP API** (`python/quota-service/` target), agar CP restart tidak menjadi runtime dependency yang disembunyikan. Rust policy evaluator tetap pure; network admission dilakukan runtime adapter dengan mTLS, typed RPC, size/inflight/queue/deadline caps, cancellation dan no-secret logging. Snapshot mencantumkan quota policy version; service menolak unknown/revoked/stale policy. DP baru wajib memastikan policy version siap sebelum ready untuk route quota. Unchanged static routes tetap dapat bekerja tanpa CP; quota routes bergantung pada quota service/store sesuai profilnya.

### Authority, durability dan outage

Baseline strict profile memakai PostgreSQL dengan transaksi conditional increment/row locking atas semua counter/bucket yang relevan dalam urutan deterministik dan unique admission ledger. Kedua batas day/month dan shared bucket berubah dalam satu commit. Admission ID dibuat internal, unpredictable, terikat consumer/request context dan satu forwarding attempt; ID dari client diabaikan. Response ACK yang hilang ditangani lewat bounded lookup ID yang sama, bukan ID baru atau speculative allow. In-progress/unknown hasil → 503 jika tidak dapat dipastikan. Duplicate admission lookup tidak berarti replay upstream diizinkan; exactly-once eksekusi bisnis tidak dijanjikan.

Retensi dedup minimal sepanjang maximum admission retry horizon ditambah margin failover/clock; horizon dan purge schedule dipin pada policy. Lookup setelah horizon tidak diteruskan sebagai admission yang sama. Plan update/rollback/key rotation tidak menghapus ledger/counter. Authority time dan period advancement diuji terhadap backward/forward jumps; unsafe clock/failover epoch menolak sampai state aman. Usage read API diberi as_of/window/lag; angka analytics async bukan authority admission.

Klaim strict lintas-failover hanya berlaku pada profil durability dan **fenced single primary** yang diuji, termasuk synchronous commit/replication sesuai failure model. Jangan mengklaim zero overshoot dengan async Redis atau DB failover yang bisa kehilangan committed writes. Ketika durability/epoch/quorum tidak dapat dijamin, service fail-closed hingga rekonsiliasi/fencing selesai. CP store dan quota store dapat memakai cluster yang sama sebagai opsi deployment, tetapi schema/credentials/connection pool dan budgets terpisah; load quota tidak boleh menghabiskan semua koneksi CP. Sinkronisasi dan recovery adalah prasyarat operator, bukan jaminan otomatis dari dua replica aplikasi.

429 menandakan known rate/quota exhaustion, dengan code berbeda `rate_limited`/`quota_exhausted`; Retry-After berasal dari waktu refill atau reset constraint paling mengikat. 503 `quota_unavailable` menandakan keputusan tidak tersedia/uncertain; tidak disamarkan sebagai 429. Strict mode tidak fallback ke allow/local-only. Soft/offline profile kelak harus memiliki kontrak overshoot eksplisit dan label berbeda; belum menjadi klaim default E8.

### Burst lokal versus shared

Local M1: token bucket initial B, cap B, refill rate r token/detik melalui monotonic clock, cost satu request, serialized concurrent debit; request yang diterima dalam interval t dibatasi B+r×t untuk bucket itu. State reload identik dipertahankan V6; process restart membuat bucket lokal baru B dan perilaku ini harus terlihat di dokumentasi/UI. Eviction/recreation tidak boleh dipakai untuk menghindari shared period quota. Node-local aggregate dapat bertambah ketika node bertambah, sehingga **local** tidak diberi label consumer-cluster.

Shared consumer bucket E8 disimpan bersama authority transaction/ledger; refill time tidak berasal client/DP dan backward clock tidak memberi token baru. Restart/scale menambah koneksi DP, bukan menggandakan budget. Shared constraints independent dari local overload limiter. Global policy/state cardinality, ledger retention dan maximum consumer count memerlukan benchmark profil tersendiri; target NFR baseline tanpa policy tidak diwarisi otomatis.

## 22. HA dan autoscaling — E9

Data plane HA: minimal dua instance di failure domain yang tersedia dan external LB/service. Invariant readiness: bootstrapped identity, prepared+active snapshot, secret valid, freshness snapshot bila deployment set memilih batas staleness dan quota-policy availability bila diperlukan. New instance warm-up dahulu; LB baru memasukkan ready instance. Deregister/unready mendahului drain bounded 60 detik; termination grace mencakup margin. Existing WebSocket/SSE/gRPC bisa terputus pada failure/deadline dan tidak dimigrasikan otomatis. Health probes, retry client dan reconnect contract diuji; gateway tidak replay POST atau menjamin zero lost connection.

CP API dapat active-active, tetapi generation/audit/outbox tetap transaksi dan satu authority per deployment set. Distributor leader memperoleh lease+fencing token/epoch yang dipersisten; old owner tidak boleh publish setelah lease/epoch berganti. Controller K8s-native memakai K8s leader/source fencing dan tidak membutuhkan CP PostgreSQL. K8s-native yang memilih cluster quota secara eksplisit tetap memerlukan quota store terpisah; optional quota tidak mengubah kebutuhan dasar controller menjadi database wajib.

DB HA/backup/restore dan secret bootstrap menjadi bagian failure model. Failover yang bisa kehilangan committed metadata tidak memenuhi strict quota profile; restore tidak boleh me-reset consumer budget atau menerbitkan generation lama tanpa administrative recovery/fencing. Snapshot TTL/freshness dari bagian sebelumnya tetap berlaku; failover tidak memperpanjang grant/credential freshness. RPO/RTO untuk backup/DR dicatat menurut deployment yang diuji, bukan klaim generic multi-region HA.

Kubernetes target packaging: DP Deployment replicas≥2, topology spread/anti-affinity sesuai domain, readiness/startup probes, requests/limits, termination hooks dan rolling update. Usulan lab: maxUnavailable0/maxSurge1, PDB minAvailable1, HPA autoscaling/v2 min2/max8 dengan CPU target60% berdasarkan requests dan scale-down stabilization300s. Nilai usulan bukan rekomendasi kapasitas universal; scheduler headroom, long streams dan workload menentukan tuning. PDB membantu voluntary disruption dan tidak mencegah seluruh involuntary node failure.

HPA custom RPS/active-stream/queue metrics hanya bila adapter/source/freshness telah diuji; raw RPS bukan satu-satunya signal untuk stream panjang. Missing/stale metric tidak boleh memicu unsafe scale-down pada profil yang dirilis; uji controller behavior yang benar-benar dipasang. CPU HPA tidak menciptakan node, quota-store capacity, IP/LB slot atau TLS credential; Pending pods/capacity ceiling dan admission pressure harus terlihat. Scale-out gate NFR-16 dimulai saat metric diobservasi controller dengan node/image capacity siap, bukan sejak user pertama mengirim trafik.

VM target: external load balancer, metrics dan operator/provider scaler. Lifecycle: provision trusted instance→enroll scoped cert→fetch snapshot/secret→warm-up→ready/LB register; shrink: deregister→unready/drain→remove node/revoke cert. Provider-specific instance creation merupakan adapter opsional operator dengan quota/cost/credential controls. Gateway binary tidak menjadi cloud provisioner. Autoscale/HA tidak mengubah quota group, environment atau subscriber identity; E8+E9 diuji bersamaan sebelum klaim shared quota stabil pada scaling.

## 23. Cloud integrations dan batas kompatibilitas AWS — E10

AWS integration adalah profil opt-in, bukan emulasi seluruh layanan AWS API Gateway. HTTP proxy ke EC2/ELB/Lambda Function URL memakai FR-04/13; native Lambda invoke/SQS memakai SDK/credential/action adapters tersendiri. Tipe REST/HTTP pada poster bukan alasan membuat dua runtime ZAAF yang berbeda.

IAM-aware ingress awal menggunakan trusted AWS front door/verifier yang telah mengautentikasi IAM principal; assertion menuju ZAAF diikat method/effective target/body digest/audience/time+nonce dan signer identity, diverifikasi melalui trust config+mTLS/cryptographic assertion. Public identity headers dibuang; direct bypass route ditolak. Principal/action/resource/condition subset policy ZAAF dan deny precedence dipin, tidak mengeksekusi arbitrary IAM policy JSON seolah setara AWS. Verifikasi native SigV4 client tanpa akses/verifier IAM yang memadai tidak diklaim. Outbound SDK signing memakai role/workload short-lived credentials, region/service/resource allowlists, refresh limits dan redaction; tidak menyalin AWS secret key ke console.

Cognito profile FR-50 tetap access-token-only. Verifikasi token_use, trusted issuer/pool/JWKS, RS256, exp, expected client_id, scope dan aud bila profil resource binding mengharuskannya. Karena format access token dapat berbeda dari ID token, schema policy baru memberi trusted issuer-specific token-use/audience/client binding, bukan menonaktifkan audience checks pada JWT generik FR-06. Wrong pool/client/type dan unsupported profile ditolak; server tidak mem-follow token-provided key URLs.

Native Lambda awal synchronous RequestResponse dengan adapter event payload v2.0 subset yang didokumentasikan; original HTTP dan Lambda invocation status berbeda, error mapping eksplisit, binary/base64/cookies/header/body/deadline bounds. SQS SendMessage adalah action AWS-service awal; queue ARN/URL di config operator, bukan request-controlled. Ambiguous invoke/write timeout tidak otomatis diulang. SDK dependency version dan service/event compatibility perlu live sandbox fixtures sebelum claim release, bukan sekadar mock tests.

CloudWatch via pinned collector/exporter, workload role privilege minimum, batch/queue/retry/drop bounds dan no-PII labels. Traffic tetap dilayani saat exporter unavailable; counter loss/lag terlihat. Hosted AWS resource provisioning dan biaya memerlukan operator configuration terpisah. Rujukan: [AWS feature comparison](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-vs-rest.html), [SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html), [Cognito access token](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html), [Lambda integration](https://docs.aws.amazon.com/lambda/latest/dg/services-apigateway.html).

## 24. Developer, WAF/body dan hosted profiles — E11–E13

OpenAPI export E11 berasal API model dengan supported subset/provenance/warnings dan secret redaction, bukan export byte-identik seluruh native config. Generated TS/Python client menggunakan pinned generator/toolchain, isolated build dan deterministic package/checksum. Test query/body/header/auth/error/cancel melawan fixture upstream; tidak mengaktifkan retry non-idempotent. SDK client berbeda dari plugin SDK, dan generation tidak otomatis mempublikasikan package ke registry.

E12 body transform menambah native declarative JSON template subset terpisah dari header-only Lua M1. Size/depth/decompression/CPU/deadline/input+output caps, content-type/framing/encoding dan streaming exclusions adalah capability. Tidak ada eval/arbitrary code atau unlimited full-body buffer. Auth mempertahankan original/effective resource constraints; otorisasi bisnis setelah perubahan payload tetap backend. WAF engine/ruleset selection+version ADR sebelum implementasi, block/detect/failure policy eksplisit dan update/rollback hash. Engine/rules tidak dianggap aman hanya karena plugin berhasil load; false positive dan bypass corpus diuji. AWS WAF attachment hanya berlaku pada supported AWS frontdoor, bukan native engine portabel secara otomatis.

E13 hosted distribution awal dedicated deployment per tenant. Provisioner operator mengelola lifecycle/TLS/secret/upgrade/backup/support; core self-host tidak membutuhkan vendor telemetry atau billing. Admission/period quota membatasi akses, sementara durable meter event/outbox/ledger mencatat unit billing yang dipilih operator. Unit request/byte/option, rate version/effective time, late/correction event, retention dan reconciliation menjadi kontrak; sampled metrics dan quota balance tidak dijadikan invoice authoritative. Tests memakai shadow invoice/export adapter, bukan transaksi keuangan atau auto-charge. Harga/SLO/terms dan public service launch adalah keputusan operator setelah gate stabilisasi, tidak diasumsikan ada dalam PRD ini.

Catatan readiness quota: pada startup node harus mengetahui quota policy yang dibutuhkan. Transient outage authority sesudah startup menghasilkan 503 hanya pada route yang mewajibkan quota; jangan mencabut seluruh DP dari LB bila itu mematikan route statis lain yang sehat tanpa kebijakan critical-route yang eksplisit. Deployment set dapat dipisahkan untuk SLO/dependency berbeda; exporter outage tidak membuat DP unready.

## 25. Reverse proxy/discovery/ingress dan shared UI model — v0.4

[Workstream Reverse Proxy & Ingress Controller](REVERSE_PROXY_INGRESS.md) adalah spesifikasi rinci tambahan FR-58–85/NFR-17–21/R1–R8. Existing HTTP data plane/pure compiler/source ownership dipakai ulang; [menu baru](ui/REVERSE_PROXY_INGRESS_MENU.md) adalah context view, bukan proxy/config database kedua. [Review Kong/Tyk/Apigee/Traefik](research/GATEWAY_VENDOR_REVIEW_2026-12-12.md) memisahkan vendor facts, edition boundaries dan keputusan ZAAF.

Provider bundles didelegasikan satu owner, dengan qualified identities, scope, conflict rejection, bounded event/resync/lease dan SSRF/credential controls. Bootstrap listener changes tidak hot-reload tanpa test. Security deletion/revocation memakai monotonic restrictive dependency registry sebelum upstream, sehingga invalid unrelated update tidak mempertahankan akses yang dicabut; delta ini perlu implementasi/test dan tidak mengubah snapshot menjadi mutable allow-policy.

Ingress v1 dan Gateway API mempunyai semantics/status/grants berbeda; K1–K4 tidak otomatis mengimplementasikan Ingress. ZAAF-specific CRD/ExtensionRef hanya bila standard tidak cukup; imported Traefik/NGINX annotations/snippets tidak dianggap compatible atau executable. Native JSON tetap baseline; file watch tidak diam-diam menambah parser vendor YAML/TOML.

L7 typed middleware/service graphs membedakan endpoint balancing, service-canary, snapshot rollout, mirror dan safe retry. Mandatory security enforcement tidak dapat dihapus chain. Mirrors bodyless/redacted/safe-target default dan tidak membuat quota/billing request kedua otomatis. Retry initial hanya GET/HEAD bodyless/pre-commit dengan total budget dan satu original admission; M1 off.

TLS issuer/automation R5 menambah domain ownership, restricted state, challenge scope, lease fencing dan remote order reconciliation; Kubernetes awal external issuer/cert-manager, standalone single ACME authority. Sharing acme file tidak cukup untuk HA. L4 TCP/UDP R6 dan QUIC/gRPC-Web R7 memakai feasibility/protocol/security/resource gate terpisah; encrypted pass-through menolak binding HTTP policies. Pinned Pingora single-TLS-backend invariant tetap, separate adapter/process memerlukan ADR jika dipilih.

Profile compatibility ledger mencatat supported/planned/unsupported beserta source/version/protocol/provider/evidence. No claims native HTTP3, Gateway API conformance, plugin ABI compatibility, faster performance atau full enterprise parity berdasarkan menu/docs saja. Semua penerimaan mengikuti matrix dan NFR profiles.
