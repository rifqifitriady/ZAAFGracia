# Product Requirements Document — ZAAF Gracia API Gateway

Versi 0.4, diperbarui 12 Desember 2026; baseline awal 10 Desember 2026. PRD adalah istilah yang digunakan untuk permintaan Product Requirements Document/PDR. Dokumen ini merupakan baseline rancangan untuk implementasi, bukan pernyataan bahwa fitur telah tersedia.

**Riwayat v0.2:** desain browser memakai sidebar ungu, workspace lavender, kartu putih dan **DT Flow** sesuai referensi pengguna. [Spesifikasi UI/UX](ui/WEB_CONSOLE_DESIGN.md), [design system](ui/DESIGN_SYSTEM.md), [konsep v2](ui/concepts/zaaf-gracia-routes-purple-v2.png), dan [analisis enam materi unggahan](CAPABILITY_GAP_ANALYSIS.md) menjadi bagian paket requirements. Penambahan mencakup 16 requirement fungsional dan dua nonfungsional; scope M1 dijaga, sedangkan perluasan diberi gate M1.1/M2-extension atau backlog evaluasi.

**Riwayat v0.3:** dua screenshot tambahan menambahkan FR-41–57 dan NFR-13–16: environment/promotion, usage plans, kuota consumer, burst eksplisit, HA/autoscaling, serta integrasi AWS/SDK/WAF/body transform/hosted metering bertahap. Total **57 FR dan 16 NFR**, ditelusurkan ke 36 task. Detail cakupan: [analisis screenshot tambahan](SCREENSHOT_COVERAGE_V0.3.md). Semua penambahan masih requirement rencana; tidak mengubah schema atau kemampuan binary saat ini.

**Perubahan v0.4:** review Kong/Tyk/Apigee/Traefik menambahkan 28 FR (58–85), lima NFR (17–21) dan delapan task R1–R8 untuk reverse proxy/discovery/ingress/TLS/L4/browser protocols serta menu **Reverse Proxy & Ingress Controller**. Total **85 FR + 21 NFR = 106 requirement, 44 task**. [Review vendor](research/GATEWAY_VENDOR_REVIEW_2026-12-12.md) membedakan OSS/commercial/add-ons dan gap existing versus baru; [spesifikasi workstream](REVERSE_PROXY_INGRESS.md) menentukan source ownership, menu dan gate teknis. Ini requirement target, bukan fitur yang telah diimplementasikan.

**Status aktual:** F0/F1/V1 telah diuji lokal; yang tersedia adalah parser/compiler/matcher offline, CLI check/explain, serta proxy eksperimen. Production serve, native policy runtime, frontend browser, Python CP dan controller Kubernetes belum tersedia. Semua fitur baru di bawah adalah requirement target, bukan klaim implementasi. Validasi/explain UI dapat dibuat setelah V1; apply dan monitoring menunggu backend nyata. Core standalone tetap tidak mewajibkan UI/Python.

## 1. Tujuan produk

Menyediakan API Gateway open-source yang mudah dijalankan secara personal, cukup terkelola untuk perusahaan, dan konsisten antara VM dan Kubernetes. Rust/Pingora menangani trafik, Lua menyediakan plugin ringan, dan Python menyediakan pengelolaan serta ekstensi eksternal opsional.

Masalah yang hendak diselesaikan:

- Pengembang membutuhkan satu pintu masuk API dengan routing, identity, limit, dan diagnosis yang mudah.
- Operator VM membutuhkan instalasi yang tidak memaksa database atau Kubernetes.
- Tim platform membutuhkan konfigurasi berversi, audit, rollout, dan pemisahan trafik dari administrasi.
- Tim Kubernetes membutuhkan semantik Gateway API dan batas kewenangan namespace yang benar.

Hipotesis nilai: pengguna akan memilih produk bila satu konfigurasi dapat dijalankan cepat, kegagalan policy bisa dijelaskan, dan pertumbuhan ke banyak node tidak mengharuskan mengganti mesin gateway. Hipotesis ini harus divalidasi melalui uji pengguna; belum ada bukti pasar atau klaim produk lebih cepat daripada pesaing.

## 2. Pengguna dan pekerjaan utama

| Persona | Pekerjaan | Alur penerimaan |
|---|---|---|
| Pengembang personal/komunitas | Menerbitkan satu API lokal/VM | Menjalankan binary, memeriksa config, memperoleh respons dan diagnosis route |
| Operator VM | Menjalankan gateway sebagai layanan | TLS, health, log, pembatasan resource, reload, drain, dan restart |
| Platform engineer | Mengelola beberapa node | Draft → validasi → publish → revision aktif → rollback baru |
| Developer Kubernetes | Menerbitkan Service | Membuat HTTPRoute/GRPCRoute dalam kewenangannya, membaca status |
| Penulis plugin tepercaya | Menambah policy kecil | Menulis Lua SDK v1, memasang bundle, mendapat error yang terukur |
| Administrator keamanan | Membatasi akses | Mengatur auth, secret, policy, audit, dan pencabutan izin |

MVP mengasumsikan satu domain kepercayaan administrator per deployment. Isolasi tenant pada konfigurasi tetap diperlukan, tetapi menjalankan script tak tepercaya dari tenant publik di proses yang sama berada di luar scope.

## 3. Batas release

**M1 adalah MVP standalone yang pertama dapat dipakai. M2–M4 adalah pengembangan bertahap menuju cakupan VM dan Kubernetes.** Ini mencegah semua kemampuan menjadi dependensi untuk merilis manfaat pertama.

| Kemampuan | M1 v0.1 | M2 v0.2 | M3 v0.3 | M4 v0.4 / v1.0 |
|---|---|---|---|---|
| Standalone binary, config JSON, systemd | Wajib | Dipertahankan | Dipertahankan | Dipertahankan |
| HTTPS, HTTP/1.1 dan HTTP/2 | Wajib | Wajib | Wajib | Wajib |
| REST, SSE, WebSocket, gRPC proxy | Wajib melalui gate protokol | Wajib | Gateway API untuk HTTP/gRPC | Interoperabilitas dan soak |
| JWT RS256 dari JWKS URL tepercaya | Wajib | Wajib | Native policy terpasang eksplisit | Algoritma lain berdasarkan kebutuhan |
| Local rate limit | Wajib | Wajib | Per-pod dan dijelaskan | Local tetap; kuota cluster FR-44 opt-in |
| Lua header-only, before_upstream | Wajib | Tambah response_headers/log terbatas | Binding policy eksplisit | SDK stabil |
| Python control plane dan PostgreSQL | Tidak wajib | Wajib untuk managed | Tidak wajib pada K8s-native | Hardening |
| Python external plugin | Tidak tersedia | Opt-in, before_upstream saja | Opt-in | Evaluasi capability tambahan |
| Gateway API controller Python | Tidak | Tidak | Preview HTTPRoute/GRPCRoute | Core conformance yang ditargetkan |
| Web console ZAAF Gracia | U1/U2 setelah fondasi V1 | Integrasi managed U3 | Operational views U4 | Hardening UI bersama backend |

**M1.1 adalah tranche ekstensi sesudah M1**, bukan penghalang M1: CORS, transformasi deklaratif, IP policy, health/outlier/circuit breaker. **M2-extension** menambahkan API key, introspection, coarse authorization, client mTLS, cache dan OpenAPI secara opt-in setelah gate dependensi. Ini urutan relatif, bukan tanggal rilis atau janji semua ekstensi selesai pada v0.2. Semua kemampuan tersebut belum ada pada schema native saat ini; field baru harus memiliki version/capability, serializer, validator dan test sebelum digunakan.

Tranche prioritas baru, tanpa tanggal komitmen:

| Tranche / profil | Requirement | Gate utama |
|---|---|---|
| M1 baseline | FR-07 dan FR-45 local rate/burst | V4/V6; scope per-node eksplisit |
| Management+ setelah fondasi M2 | FR-41–44 | E7 environment/promotion → E8 plans/consumer quota, C1–C3/E2 |
| Operations+ VM sesudah M2; Kubernetes sesudah K3 | FR-46–48 | E9 HA/fencing/drain/autoscaling; E8 bila memakai kuota cluster |
| Cloud integrations opt-in | FR-49–52 | E10; profil IAM/Cognito/Lambda/AWS/CloudWatch diuji per capability |
| Developer/security extensions | FR-53–55 | E11 SDK/OpenAPI export dan E12 WAF/body transform |
| Hosted distribution sesudah stabilisasi v1.0 | FR-56/57 | E13, threat model/provisioning/metering/billing-adapter gate terpisah |

Kebutuhan utama E7/E8/E9 adalah P0 pada profil/tranche yang dinyatakan, bukan perluasan semua dependensi ke M1. Store kuota hanya wajib bila kuota cluster diaktifkan; core file/CLI tetap tanpa store eksternal. 

**Profil reverse proxy bertahap:** RP-L7 (R1/R4/R5/R8), Discovery/Ingress (R2/R3), L4 (R6) dan QUIC/gRPC-Web (R7) memiliki capability/release gate terpisah. Profile R6/R7 tidak memperluas janji protokol M1 otomatis. File/CLI standalone tetap tanpa Docker/Kubernetes/CP wajib; provider tambahan opt-in. Kelompok menu baru berbagi objek/validator/runtime dengan API Gateway, bukan proxy kedua.

Penambahan scope wajib harus disertai perubahan task dan acceptance matrix, bukan hanya perubahan marketing.

## 4. Kebutuhan fungsional

Prioritas P0 berarti wajib untuk release yang disebut. P1 berarti perlu sebelum stabilisasi profil terkait. P2 berarti perluasan opsional jangka lanjut, bukan gate release core. Setiap ID dipetakan ke implementasi dan uji di acceptance matrix.

| ID | Release | Prioritas | Kebutuhan dan hasil yang dapat diamati |
|---|---|---|---|
| FR-01 | M1 | P0 | Binary `gatewayd` bekerja dengan file JSON tanpa Python, CP, database, atau store limit eksternal. |
| FR-02 | M1 | P0 | `check` memvalidasi struktur dan referensi; field tidak dikenal ditolak; error menunjuk lokasi field. |
| FR-03 | M1 | P0 | Route memilih hostname, method, exact/path-segment prefix secara deterministik; unmatched request mendapat 404. |
| FR-04 | M1 | P0 | Forwarding HTTP/1.1 dan HTTP/2 menjaga body, query, multi-value header, trailer, dan cancellation yang relevan. |
| FR-05 | M1 | P0 | Downstream HTTPS, ALPN, upstream certificate/hostname verification, dan perubahan sertifikat memiliki uji. |
| FR-06 | M1 | P0 | JWT memakai allowlist RS256 dan memvalidasi signature, issuer, audience, exp wajib/nbf bila ada serta skew terbatas; menolak alg none, algorithm/key confusion dan token type yang salah. JWKS hanya dari URL tepercaya dengan cache/freshness terbatas, bukan jku/x5u milik token. Access token dipisahkan dari ID/refresh token; batas revocation didokumentasikan. |
| FR-07 | M1 | P0 | Local token bucket memakai refill rate dan burst capacity eksplisit (FR-45), mengembalikan 429 saat habis; konfigurasi dan metrik menyatakan batas per node. Shared consumer quota (FR-44) berbeda dari bucket lokal. |
| FR-08 | M1 | P0 | Plugin Lua tepercaya dapat mengubah header non-sensitif pada before_upstream dengan budget dan validasi hasil. |
| FR-09 | M1 | P0 | Reload valid mengganti snapshot per node; reload invalid mempertahankan snapshot lama dan melaporkan error. |
| FR-10 | M1 | P0 | Endpoint live/ready, status revision, structured log dan metrics tersedia melalui surface administrasi terbatas. |
| FR-11 | M1 | P0 | SSE dan WebSocket mengalir tanpa full-body buffering; shutdown memiliki drain deadline. |
| FR-12 | M1 | P0 | gRPC unary, client/server/bidi streaming menjaga status, trailer, timeout, dan stream reset. |
| FR-13 | M1 | P0 | Pool upstream, connect/header/idle/total timeout, batas concurrency dan load balancing round-robin tersedia. |
| FR-14 | M1 | P0 | CLI `explain` menunjukkan route terpilih tanpa mengeksekusi plugin atau memanggil backend. |
| FR-15 | M2 | P0 | Admin API mendukung draft, validasi, publish, daftar revision, rollout status, dan rollback sebagai generation baru. |
| FR-16 | M2 | P0 | Distribution stream mTLS mengirim snapshot; ACK hanya sesudah aktivasi; NACK memuat kode error terstruktur. |
| FR-17 | M2 | P0 | Semua DP melaporkan revision aktif; CP outage tidak mematikan konfigurasi valid yang belum kedaluwarsa. |
| FR-18 | M2 | P0 | Admin authentication/RBAC, audit, enrollment node, credential rotation, dan scope deployment set tersedia. |
| FR-19 | M2 | P1 | Python plugin server terpisah menerima metadata terbatas, dengan deadline, antrean, dan concurrency cap. |
| FR-20 | M3 | P0 | Controller menangani GatewayClass, Gateway, HTTPRoute, GRPCRoute, Service, Secret dan ReferenceGrant dalam scope yang dinyatakan. |
| FR-21 | M3 | P0 | Attachment dan cross-namespace permission benar; pencabutan grant/resource menghapus izin yang terkait. |
| FR-22 | M3 | P0 | Status dan observedGeneration membedakan intent diterima, ref valid, dan konfigurasi aktif. |
| FR-23 | M3 | P0 | K8s-native memakai Kubernetes sebagai source of truth tanpa database CP wajib atau jalur edit ganda. |
| FR-24 | M4 | P0 | Feature ledger release Gateway API terpilih, conformance report, dan semua kegagalan yang membatasi klaim dukungan dipublikasikan. |
| FR-25 | U1–U4 | P0 per tahap UI | Web console browser mengelola draft route/upstream/policy, validate/explain, diff serta status aktivasi sesuai capability. Sample/disconnected, invalid/conflict, loading/empty, permission denied dan K8s read-only memiliki alur jujur; ACK runtime menentukan aktif. |
| FR-26 | U1 | P0 | Tema ungu/lavender dan DT Flow 400/500/600/700 mengikuti design system v2; layout daftar+inspector dan editor konsisten. Font aktual/fallback diverifikasi di browser; konsep raster tidak dihitung sebagai implementasi. |
| FR-27 | M1/M2 | P0 | Menjaga semantik GET/POST/PUT/PATCH/DELETE/HEAD/OPTIONS dan status upstream; HEAD/204/304 tidak mengirim content. Error gateway memiliki code/request ID dan klasifikasi asal tanpa membocorkan upstream; Admin/console HTTP memakai Problem Details. 401 challenge, 403, no-route 404, 413/414/431, 429, 500/502/503/504 dibedakan; gRPC status/trailer tetap dipertahankan. |
| FR-28 | M1.1 | P1 | CORS per-route opt-in: origin/method/header allowlist, preflight, expose headers dan max-age terbatas. Credentials tidak memakai wildcard origin; policy upstream dan gateway tidak menghasilkan header konflik. Preflight bukan izin mengakses API tanpa auth. |
| FR-29 | M1.1 | P1 | Transformasi deklaratif path/query/header request/response dan routing versi lewat path/header yang eksplisit; deterministik, aman dari CRLF/double decode dan protected-header mutation. Authorization berlaku pada resource yang akan diteruskan; full-body transform bukan implikasi fitur ini. |
| FR-30 | M1 | P0 | Batas request target/header/body/concurrency eksplisit dan dapat diuji; enforcement streaming tidak mensyaratkan full-body buffer. Oversize mendapat respons protokol yang sesuai atau stream termination jika response sudah committed; bukan validasi bisnis backend. |
| FR-31 | M2-extension | P1 | API key via header opt-in, tenant/consumer scope, expiry, overlap rotation dan revocation. Raw key hanya saat pembuatan; verifier terlindungi, lookup/compare aman, tidak ada key di URL/log/UI setelah creation. Snapshot dan batas propagasi revocation terlihat. |
| FR-32 | M2-extension | P1 | Access token JWT memakai FR-06; opaque bearer memakai introspection IdP tepercaya opt-in, timeout/cache/freshness dan fail-closed. Admin SSO OIDC terpisah dari auth trafik API; gateway tidak menjadi issuer atau menyimpan refresh token pengguna API. |
| FR-33 | M2-extension | P1 | Coarse authorization per-route atas scope/role/claim tervalidasi, default deny untuk route yang dilindungi, deny precedence dan identity-header sanitization. RBAC admin tidak dianggap sebagai authorization pengguna API; ABAC/domain ACL tetap di backend atau integrasi policy terpisah. |
| FR-34 | M1.1 | P1 | Allow/deny CIDR IPv4/IPv6, deny precedence, trusted proxy hop policy dan penolakan spoofed Forwarded/X-Forwarded-For. IP hanya signal jaringan dan tidak menggantikan autentikasi. |
| FR-35 | M2-extension | P1 | Downstream client mTLS opt-in dengan trust roots/chain/expiry/identity mapping dan rotation. Revocation/freshness dan nasib long-lived connection eksplisit. Dibedakan dari distribusi CP–DP mTLS dan TLS upstream. |
| FR-36 | M1.1 | P1 | Health check aktif/pasif, endpoint ejection/recovery dan circuit breaker dengan timeout/concurrency/bounded probe budget. Semua endpoint unavailable menghasilkan 503; tidak ada retry otomatis non-idempotent atau janji exactly-once. |
| FR-37 | M2-extension | P1 | Cache respons lokal opt-in untuk subset GET/HEAD yang dinyatakan, byte/entry/body/TTL bound, Cache-Control/Vary/conditional semantics dan invalidation. Default bypass auth/cookie/private/no-store, error dan streaming; cache tidak melewati policy keamanan atau membocorkan respons lintas pengguna/tenant. |
| FR-38 | M1/M2/UI | P1 | Log/metrics aman dan correlation ID menelusuri gateway vs upstream error; Prometheus-compatible metrics dan structured logs, contoh Grafana/collector, serta OpenTelemetry export opt-in dan bounded. UI memakai sumber, jendela waktu, sampling/freshness nyata; retention/PII dan cardinality dibatasi. |
| FR-39 | M2-extension | P1 | Import OpenAPI lokal terbatas menghasilkan draft dengan diff, provenance, warning unsupported dan pemeriksaan Rust; tidak langsung deploy. Validasi schema request opt-in memiliki subset/ukuran/depth/time budget; tidak mengambil remote ref arbitrer dan tidak menggantikan validasi domain backend. |
| FR-40 | M1/M2 | P1 | Panduan integrasi backend biasa termasuk Next.js route handlers, curl/Postman, IdP, collector dan chaining memuat batas tanggung jawab. Gateway proxy tidak mengeksekusi route.ts, SQL, login/refresh flow atau logika BFF/aggregator domain. |
| FR-41 | Management+ | P0 | Environment/stage dev–staging–prod yang dapat dikustomisasi memiliki tenant, deployment set, endpoint, source owner, credential references dan RBAC terpisah; request tidak boleh memilih environment administratif lewat header/query bebas. |
| FR-42 | Management+ | P0 | Promotion memindahkan release artifact immutable dan mapping non-secret yang direview ke target environment: dependency/capability/secret preflight, diff, target If-Match, approval policy, audit, canary dan ACK/partial/NACK. Rollback membuat generation baru; Kubernetes melalui manifest/GitOps owner, tanpa dual write. |
| FR-43 | Management+ | P0 | Usage plan berversi mengikat consumer terautentikasi ke API/route/method dan environment/stage dengan rate, burst dan quota policy. Subscription overlap ambigu ditolak; plan bukan bukti identity atau pengganti authorization. Rotasi credential tidak membuat consumer/quota baru. |
| FR-44 | Management+ opt-in cluster quota | P0 | Kuota consumer harian/bulanan kalender UTC memiliki scope tenant+consumer+plan+environment, atomic admission lintas node, dedup internal admission, reset window, plan-change/reset audit dan usage/readout freshness. Strict mode membutuhkan authoritative durable/fenced store dan fail-closed saat keputusan tidak pasti; 429 untuk budget habis, 503 untuk dependency unavailable. Tidak dihitung per replica dan tidak mengklaim exactly-once backend execution. |
| FR-45 | M1 local; Management+ shared | P0 | Rate refill r request/detik, burst B token dan biaya satu admission memiliki semantik eksplisit. Bucket awal B, cap B, refill berdasarkan clock aman, batas request dalam interval mengikuti B+r×durasi. Scope per-node/local atau consumer-cluster dinyatakan; scaling/restart/reload tidak disamakan dengan quota reset; shared enforcement hanya lewat E8 yang telah diuji. |
| FR-46 | Operations+ | P0 | HA data plane ≥2 instance lintas failure domain yang tersedia, external LB/service, readiness berbasis snapshot/secret/lease, warm-up, drain dan rolling update aman. Node baru tidak ready sebelum snapshot aktif; tidak ada single global atomic rollout atau migrasi stream aktif otomatis. |
| FR-47 | Operations+ | P0 | HA management: CP API replicas, publisher transaction/outbox/epoch fencing, distributor lease, controller leader election, DB backup/restore/failover dan secret bootstrap diuji. Single writer per logical deployment set, failover tidak menerbitkan generation mundur atau menghidupkan akses yang telah dicabut. |
| FR-48 | Operations+ | P0 | Kubernetes autoscaling memakai resource requests dan HPA metrics yang dipilih, min/max replicas, stabilization/cooldown, safe scale-down dan capacity signals. VM memiliki external scaler contract/bootstrap/deregister runbook; provider-specific VM creation opt-in. Autoscale tidak mengubah quota global atau menggantikan kapasitas node/LB/store. |
| FR-49 | Cloud opt-in | P1 | Integrasi IAM-aware/resource policy dengan principal/action/resource/conditions subset eksplisit dan deny precedence. Ingress IAM identity berasal trusted verifier/front door yang mengikat request; header client bukan identity. Outbound SigV4 memakai SDK dan scoped short-lived credentials. Tidak mengklaim verifikasi native seluruh AWS IAM/SigV4 policy pada gateway generik. |
| FR-50 | Cloud opt-in | P1 | Profil Cognito access token diuji untuk trusted issuer/JWKS, RS256, exp, token_use=access, expected client_id, scope dan aturan aud sesuai profil/token resource binding; ID/refresh token ditolak. Profil ini terpisah dari JWT generik dengan audience wajib; login/refresh tetap di IdP. |
| FR-51 | Cloud opt-in | P1 | Adapter Lambda synchronous invoke memiliki versi event/response yang dipin, payload/binary/header/error/deadline semantics. Adapter AWS service awal memakai allowlist SQS SendMessage dan service/action/resource mapping; layanan lain memerlukan capability/test baru. HTTP biasa ke EC2/ELB/Function URL tidak diklaim sebagai native invocation; tidak ada arbitrary AWS method dari request. |
| FR-52 | Cloud opt-in | P1 | Export metrics/log CloudWatch melalui collector/exporter yang diuji dengan credential scoped, queue/batch/cardinality/PII bounds, retry/backoff dan indikator dropped/stale. Kegagalan exporter tidak memblokir traffic; biaya/provider limits dinyatakan, tidak otomatis memasang layanan AWS. |
| FR-53 | Developer extension | P1 | Export OpenAPI dengan supported subset/provenance/unsupported warnings dan redaksi secret; generate client SDK TypeScript/Python lewat generator versi terpin, reproducible package, auth injection, typed errors dan contoh. SDK client bukan SDK plugin; default tanpa retry write, spec/generator diperlakukan sebagai input tak tepercaya. |
| FR-54 | Security extension | P1 | WAF integration opt-in memakai engine/ruleset terawat dengan versi/update/rollback, blocking/detection mode, false-positive tuning dan body/CPU/memory/deadline caps. Default fail-closed untuk route yang mewajibkannya; mode observasi eksplisit. Bukan klaim DDoS scrubbing atau AWS WAF attachment native pada target yang tidak didukung. |
| FR-55 | Transform extension | P1 | Body transformation JSON request/response opt-in memakai template deklaratif terbatas, content-type/decompression/size/depth/time caps dan koreksi framing. Tidak menjalankan arbitrary code, tidak melewati auth resource constraints; SSE/WebSocket/gRPC dan tipe di luar subset ditolak saat configure. Header-only streaming default tetap tersedia. |
| FR-56 | Hosted setelah v1.0 | P2 | Profil operator-managed/hosted awal mengotomasi provisioning, enrollment, TLS/secret rotation, upgrade/rollback, backup dan observability untuk dedicated deployment per tenant. Service boundary/support/SLO dan biaya ditentukan oleh operator; tidak menjanjikan layanan SaaS aktif atau unlimited scale hanya karena fitur dicatat di PRD. |
| FR-57 | Hosted setelah v1.0 | P2 | Usage metering terpisah dari quota memakai durable event/outbox, reconciliation, duplicate handling, versioned units/rates dan export per tenant/environment/period ke billing adapter. Pay-as-you-go opsional dan harga ditentukan operator; tidak ada charge otomatis dari metric sampled atau counter quota, serta bukan fitur mandatory open-source/self-host. |
| FR-58 | U/R8 | P0 | Kelompok menu baru bernama persis **Reverse Proxy & Ingress Controller** memiliki Overview, EntryPoints & Listeners, HTTP Routers, TCP & UDP Routers, Services & Load Balancing, Middlewares, TLS & Certificates, Service Discovery & Providers, Kubernetes Ingress, Gateway API, Traffic Policies, serta Diagnostics & Topology. Resource IDs/model tetap sama dengan API Routes/Upstreams; source-owned config read-only dan unsupported capability tidak tampak aktif. |
| FR-59 | Reverse Proxy L7 | P0 | EntryPoint/listener model memisahkan bootstrap socket binding dari dynamic route/TLS settings, explicit TCP/UDP port ownership, trusted Forwarded/PROXY v1/v2 peers dan limits. Optional reusePort/systemd socket activation diprofilkan per OS dengan lifecycle/FD ownership tests. Alamat/port yang belum hot-reload tetap RESTART_REQUIRED; request client tidak menentukan trust atau bind scope. |
| FR-60 | Reverse Proxy L7 | P0 | HTTP routers mendukung typed bounded host/path/header/query/method match, safe regex/boolean subset, explicit priority serta static explain. Native priority tidak menimpa precedence Ingress/Gateway API; original/effective target dan protocol applicability tercatat. |
| FR-61 | Discovery foundation | P0 | Provider adapters event/watch/poll menghasilkan typed candidates dengan qualified IDs, provenance/version, debounce/coalescing, full resync, staleness/lease dan deletion handling. Satu authoritative owner/provider bundle per deployment set, collision ditolak, mandatory policy tidak dapat dilemahkan provider subordinate. Security revocation tidak tertahan invalid update lain. |
| FR-62 | Reverse Proxy L7 | P0 | File discovery/watch opt-in membaca rooted bounded config secara atomic, debounce write/rename, menolak duplicate/unknown/path escape dan mengaktifkan snapshot hanya sesudah compile/prepare. Invalid edit mempertahankan safe last-good; file error dan actual active revision terlihat. |
| FR-63 | Discovery containers | P1 | Docker dan Swarm adapters opt-in membaca label/service/network/endpoints dengan expose-by-default false, scope/constraints eksplisit, endpoint port/network resolution dan lifecycle delete. Docker socket/API akses privileged diisolasi melalui operator-managed proxy/credential; label tidak menjalankan code atau mengubah security/secret/bind privileges. |
| FR-64 | Ingress profile | P0 | Kubernetes networking.k8s.io/v1 Ingress/IngressClass controller terpisah dari Gateway API, dengan class ownership, Exact/Prefix semantics, host/TLS Secret, Service/EndpointSlice watch, bounded annotation subset, status dan namespace RBAC. Unknown unsafe annotation/ImplementationSpecific diberi diagnostic/reject sesuai profile; tidak mengklaim semua ingress-nginx annotation compatible. |
| FR-65 | Gateway API extensions | P1 | Pertahankan FR-20–24; tambah capability ledger per release/channel/profile untuk filters/weighted refs dan TLSRoute/TCPRoute/UDPRoute bila tersedia pada release yang dipin. L4 routes gated oleh R6; CRD Experimental/Extended tidak diklaim Core conformant tanpa report yang tepat. |
| FR-66 | Additional discovery | P2 | Provider catalog mencatat adapter HTTP endpoint, Consul Catalog/Nomad/ECS, Consul/etcd/Redis/ZooKeeper KV, serta Knative metadata sebagai profiles bertahap; setiap adapter wajib scope/credentials/version/lease/capability tests sendiri. Tidak ada semua-provider support otomatis; external endpoint/DNS resolution dibatasi SSRF/trust policy. |
| FR-67 | Reverse Proxy advanced | P1 | Upstream distribution memperluas round-robin ke weighted/P2C dan latency-aware profile yang diuji, membedakan strategi antar-endpoint dari service composition, serta memiliki health/ejection/concurrency feedback dan deterministic bounds. Algoritma dan sample window dipin; tidak menjanjikan peningkatan performa tanpa benchmark. |
| FR-68 | Reverse Proxy advanced | P1 | Sticky cookie dan consistent-hash opt-in memakai scoped signed/opaque affinity token atau bounded configured key, secure attributes dan health fallback. Tidak menerima backend address dari cookie/header client; affinity bukan authorization atau cross-tenant identity. |
| FR-69 | Reverse Proxy advanced | P1 | Weighted service canary, mirroring/shadow dan health-based failover memakai bounded acyclic service graph, explicit weights/sample/targets dan phase ordering. Mirror default bodyless, redact credentials, safe methods dan side-effect target policy; shadow failure tidak menentukan primary response. Failover tidak replay write/committed response otomatis. |
| FR-70 | Reverse Proxy L7 | P0 | Reusable versioned middleware chains memiliki typed phase/order/protocol scope, DAG/reference validation dan explain effective chain. Mandatory JWT/IP/quota/WAF/identity controls tidak dapat dihapus oleh chain/plugin/inheritance; stream/body incompatibility ditolak sebelum apply. |
| FR-71 | Reverse Proxy L7 | P1 | Edge HTTP middleware melengkapi FR-29/30: bounded redirects/rewrite, security/response headers, content-type compression/response buffering limits dan opt-in error templates. Redirect destinations allowlisted, framing/Vary/cache/security dan streaming semantics terjaga; gRPC/status upstream tidak ditimpa HTML tanpa policy eksplisit. |
| FR-72 | Reverse Proxy auth | P1 | ForwardAuth/external authorization opt-in memakai trusted fixed destination, mTLS/TLS, method/target metadata dan header allowlists, bounded payload/queue/deadline serta fail-closed. Client identity headers dibersihkan; hanya trusted allowlisted auth response dapat mengisi identity, tanpa menimpa mandatory policies. |
| FR-73 | TLS automation | P0 | Certificate lifecycle mendukung external issuer/cert-manager integration dan standalone ACME HTTP-01/DNS-01/TLS-ALPN-01 profiles sesuai capability, dengan domain ownership, secret scope, encrypted/restricted persistence, renewal/preflight/activation dan rate budgets. Multi-node issuance memerlukan fenced single authority; shared ACME file bukan solusi HA. |
| FR-74 | Advanced TLS identity | P2 | Certificate-resolver/transport capability catalog mencatat SPIFFE SVID trust-domain/rotation, Tailscale certificate integration dan OCSP policy sebagai adapter opt-in yang diuji, bukan issuer yang dipercaya dari request. Allowlisted daemon/CA endpoints, expiry/freshness/outage dan peer identity verification wajib. |
| FR-75 | Reverse Proxy transport | P1 | Reusable upstream transport profiles mengikat pool/timeouts, verify TLS/root CA/client cert, Host/SNI, HTTP1/2/h2c dan protocol option yang disetujui operator. Insecure verify tidak default; URL/credential/transport tidak berasal arbitrary request, serta pooled connections tidak mencampur tenant/identity/TLS versions yang berbeda. |
| FR-76 | L4 profile | P1 | TCP proxy routers mendukung fixed entrypoints, SNI-based TLS passthrough atau explicit TLS termination, TCP upstream health/balancing, half-close/backpressure, connection/inflight limits dan drain. Passthrough tidak dapat menjalankan HTTP JWT/header/body policy; unknown encrypted SNI/ECH behavior dan unsupported match dinyatakan. |
| FR-77 | L4 profile | P1 | UDP forwarding memakai fixed service target, bounded per-client session/flow mapping, idle expiry, datagram size/rate/resource cap dan explicit load balancing/timeout behavior. Tidak mengklaim reliable delivery, HTTP auth, stream migration atau unbounded generic UDP relay. |
| FR-78 | QUIC profile | P2 | HTTP/3/QUIC edge capability memiliki feasibility/TLS/dependency gate tersendiri, UDP port/Alt-Svc, TLS1.3/ALPN, cancellation/resource/anti-amplification dan downgrade behavior yang diuji. Bila Pingora build dipin tidak memadai, adapter Rust terpisah dapat dipilih lewat ADR; tidak mengklaim HTTP3 dari HTTP2 probes atau mengaktifkan 0-RTT write replay otomatis. |
| FR-79 | Browser gRPC profile | P1 | gRPC-Web bridge opt-in menerjemahkan supported binary/text framing/trailers dan CORS dengan size/decode/buffering limits. Unary dan server streaming diuji dahulu; client/bidi support tidak diklaim bila client/transport profile belum diuji. Auth/quota tetap berlaku pada original request identity/resource. |
| FR-80 | Reverse Proxy retry | P1 | Retry opt-in tetap off pada M1; initial profile hanya bodyless GET/HEAD sebelum response committed, dengan attempt/total deadline/backoff/circuit/queue caps. Non-idempotent writes, streaming dan ambiguous execution tidak diulang; external auth/quota decision tidak diulang sebagai admission baru oleh retry internal. Pengecualian M1 (ADR-019, keputusan owner 2026-12-14): satu retry otomatis hanya untuk koneksi upstream pooled yang basi (reused dan ditutup upstream sebelum byte response pertama), pada GET/HEAD/OPTIONS tanpa body framing. |
| FR-81 | Operator diagnostics | P0 | Topology/diagnostic view menghubungkan source/provider→entrypoint→router→effective middleware→service/endpoint→TLS/transport dengan desired/active/version/lease/error state dan safe explain. Native/Ingress/Gateway API/label provenance terlihat; dashboard/raw config endpoint authenticated/RBAC/redacted, no insecure admin shortcut. |
| FR-82 | Migration tooling | P1 | Import/migration assistant Traefik/Ingress-NGINX/native external configuration menghasilkan draft/diff dan coverage report untuk supported subset; unknown annotations/plugins/snippets atau semantic mismatch ditolak/ditandai. Tidak mengeksekusi template/shell/plugin source, menyalin secret atau mengklaim drop-in compatibility. |
| FR-83 | Legacy edge auth | P2 | BasicAuth dan DigestAuth compatibility opt-in memakai supported strong credential verifier/profiles, TLS, secret references, brute-force bounds dan safe challenges. Tidak membuat password database publik/IdP sendiri; weak/legacy digest algorithm tidak menjadi default. Mode unsupported tidak disamarkan sebagai JWT authentication. |
| FR-84 | APIOps/control | P1 | Versioned signed/hashed middleware/policy bundles, declarative lint/diff/impact review dan test/dry-run workflow memakai same compiler/source owner serta scoped approval. Dry-run tidak mengirim trafik, memotong quota atau menjalankan external plugin; unsupported vendor policy diberi diagnostic, bukan silently converted. |
| FR-85 | K8s policy extensions | P1 | ZAAF policy/middleware/transport CRD atau Gateway API ExtensionRef dipakai hanya untuk capability yang tidak dapat diekspresikan standard resource, dengan schema/version, namespace grants, targetRefs/attachment precedence dan truthful status. Tidak memakai API group/CRD Traefik sebagai milik ZAAF atau mengklaim semua TraefikService/IngressRoute kompatibel. |

## 5. Kebutuhan nonfungsional dan target engineering

Angka berikut adalah **target penerimaan yang diusulkan**, bukan hasil benchmark, SLA, atau janji kapasitas untuk semua hardware. M0 memvalidasi kelayakannya; perubahan dicatat melalui ADR.

| ID | Target | Skenario ukur |
|---|---|---|
| NFR-01 | Instalasi contoh pertama ≤10 menit untuk ≥4 dari 5 peserta uji yang memenuhi prasyarat | Lima pengguna baru; waktu unduh artefak dipisahkan; catat kegagalan |
| NFR-02 | Baseline 1.000 req/s selama 15 menit, error akibat gateway <0,1%, p99 durasi stage internal gateway ≤5 ms | DP dan upstream terpisah, DP 4 vCPU/4 GiB, HTTP keep-alive 1 KiB, 100 route tanpa auth/plugin/limit; span internal diukur per request, eksperimen direct-vs-proxied dilaporkan terpisah dan bukan selisih p99 |
| NFR-03 | RSS DP ≤512 MiB pada baseline tersebut | 100 route, 100 koneksi aktif; sertakan versi dan allocator |
| NFR-04 | 100 reload valid tanpa request lintas snapshot; total traffic 100 req/s | Backend mengembalikan revision dan route ID; tidak ada respons tercampur |
| NFR-05 | CP outage 30 menit tidak mengganggu route statis yang freshness-nya masih valid | JWT/secret/plugin outage dinilai menurut freshness terpisah |
| NFR-06 | Penutupan biasa selesai dalam 60 detik; request selesai tidak diputus sebelum deadline | SIGTERM, koneksi biasa dan long-lived stream; stream tersisa ditutup pada deadline |
| NFR-07 | Linux amd64 dan arm64 memiliki build serta smoke test | Platform pengembangan lain best-effort sampai dibuktikan |
| NFR-08 | Tidak ada credential/PII terlarang pada default log/metrics | Canary token, cookie, body, dan raw query diperiksa di semua error path |
| NFR-09 | K8s converge ≤10 detik dan revocation ≤5 detik setelah event diterima controller pada lingkungan sehat | Maksimal 100 route, 2 DP; ukur watch-to-active; bukan jaminan saat partition |
| NFR-10 | Soak 24 jam tanpa kebocoran resource yang meningkat terus | Traffic campuran, reload, reconnect; evaluasi tren RSS/fd/queue, bukan hanya exit code |
| NFR-11 | Target WCAG 2.2 AA untuk alur console yang dirilis, diuji keyboard/screen reader/zoom; reflow 390/768/1024/1440 px | Contrast teks normal ≥4.5:1, teks besar ≥3:1, komponen/focus relevan ≥3:1; label/status tidak hanya warna; target interaksi memenuhi aturan 24 CSS px beserta pengecualiannya; reduced motion. Bukti otomatis dan manual, bukan klaim dari PNG |
| NFR-12 | Setiap ekstensi memiliki batas resource, perilaku outage/freshness, isolasi dan profil performa tersendiri sebelum aktif | Uji batas cache/introspection/OpenAPI/probe/telemetry, cancellation, tenant isolation, credential canary, dependency outage. Tidak mewarisi angka benchmark baseline tanpa pengukuran |
| NFR-13 | Target lab HA: dalam ≤30 detik setelah satu DP crash/node loss, endpoint LB hanya mengarah ke node eligible dan 60 detik berikutnya error gateway <0,1% | ≥2 DP lintas dua domain, beban setelah failure diprakirakan ≤60% kapasitas survivor yang terukur; catat outage/error selama transisi. CP/controller leader recovery ≤30 detik pada jaringan/store sehat; bukan SLA atau jaminan stream tidak terputus |
| NFR-14 | Strict quota: tidak ada admission melewati N pada concurrent multi-node window dengan asumsi durability/fencing yang terverifikasi; keputusan tidak pasti menolak | ≥3 DP, N=1.000, concurrency 500, 2.000 attempt terautentikasi: paling banyak 1.000 permit. Tambah lost ACK, reconnect, scale, restart, key rotation, UTC rollover dan store failover; async/lost-write store tidak boleh diberi label strict |
| NFR-15 | Tidak ada secret/counter/source-owner lintas environment yang bocor; promotion terikat artifact dan target revision yang disetujui | Tamper artifact/mapping/approval, stale If-Match, missing secret, insufficient role, mixed capabilities dan K8s ownership; seluruh reject mempertahankan target aktif sebelumnya atau melaporkan partial ACK yang nyata |
| NFR-16 | Target lab scale-out: replica eligible tambahan tersedia ≤120 detik sejak autoscaler mengamati metric trigger, dengan node/image capacity siap; min/max dan stabilization mencegah flapping | Profil 2→4 DP, load step 2× baseline terukur, test scale-down dan long-lived streams. Gate juga membuktikan quota tidak dikalikan replica; scheduler/cloud provisioning delay dan bottleneck LB/store dilaporkan terpisah |
| NFR-17 | Target lab provider: endpoint/route update converge ≤10 detik dan observed security deletion/revocation untuk request/connection baru ≤5 detik setelah event diterima, pada 100 route/3 DP/provider sehat; remote-source lease default60s dengan renew≤20s dari sumber sehat | Storm/relist/out-of-order/full-resync, API/socket outage, denied/deleted endpoint plus invalid unrelated object, expiry readiness dan active-stream revocation policy; bukan jaminan ketika partition |
| NFR-18 | Certificate automation tidak mengaktifkan cert salah domain/expired atau conflicting issuer state; authority/secret/renewal budget dan expiry/outage behavior diuji per profile | Mock CA/external issuer dengan3 replicas/issuer failover; single fenced committer, bounded duplicate-order reconciliation, race rotation/restart, restricted storage dan no live CA write diperlukan untuk doc check |
| NFR-19 | Setiap L4/QUIC/gRPC-Web/advanced L7 profile memiliki resource envelope terukur dan compatibility report sendiri, tanpa mewarisi throughput/latency baseline HTTP | Session/datagram/body/regex/queue/CPU/FD/memory limits, protocol-correct cancellation/drain, overload isolation dan architecture-specific binary/TLS/dependency evidence |
| NFR-20 | Tidak ada provider metadata atau client Forwarded/PROXY/header/cookie yang memperluas endpoint exposure, admin privilege, identity scope atau secret access di luar owner policy | Hostile labels/KV/HTTP payloads, SSRF/socket RBAC, cross-provider/namespace refs, cert-domain injection, auth identity spoof, redacted dashboard dan protocol-policy bypass |
| NFR-21 | Compatibility ledger source/version/edition/protocol/provider dinyatakan dan intent equivalent diuji lintas adapter tanpa menimpa precedence standard; unsupported semantics tidak hilang diam-diam | Native-vs-Ingress-vs-Gateway fixtures, migration diff/report, Extended/Experimental/channel evidence, upstream version pin dan no false conformance/OSS entitlement claim |

NFR-02–03 merupakan baseline lab konservatif untuk menemukan regresi. Profil JWT, Lua, Python, TLS handshake, gRPC, stream, dan ribuan route dilaporkan terpisah dan tidak diwarisi target yang belum diukur.

## 6. User stories dan acceptance contoh

- Sebagai operator VM, saya dapat menjalankan `check` sebelum restart; typo field menghasilkan exit 1 dan JSON pointer sehingga konfigurasi salah tidak dipublikasikan.
- Sebagai pengembang, request `/api/orders` cocok dengan prefix `/api`, sementara `/apix` tidak; keputusan dapat dijelaskan melalui CLI.
- Sebagai penulis Lua, loop tak berujung gagal dalam budget dan tidak menghalangi request lain yang tidak memakai plugin tersebut.
- Sebagai platform engineer, rollback membuat generation baru; DP tidak perlu menerima downgrade sequence.
- Sebagai pemilik Service namespace lain, pencabutan ReferenceGrant memblokir referensi itu meskipun route lain sedang invalid.

## 7. Backlog kapabilitas dan batas produk

Materi unggahan juga menyebut kemampuan lebih luas. ID backlog dipertahankan untuk provenance. BC-03/04 serta sebagian BC-07 kini memperoleh FR dan task implementasi; sisanya tetap studi E6. Baik studi maupun penulisan requirement bukan bukti fitur selesai:

| Backlog | Kapabilitas | Keputusan / gate sebelum menjadi requirement |
|---|---|---|
| BC-01 | Basic authentication kompatibilitas legacy | Edge Basic/Digest compatibility dipromosikan ke FR-83/R4 sebagai P2 profile; broader legacy IdP/password lifecycle tetap E6, bukan default public auth |
| BC-02 | HMAC / HTTP Message Signatures | Pilih profil standar, canonicalization, body digest, replay nonce/time window, key rotation dan streaming budget; contoh signature pada poster bukan spesifikasi |
| BC-03 | WAF / threat protection | Dipromosikan ke FR-54/E12; engine/ruleset dipilih dan dipin pada gate implementasi. DDoS volumetrik tetap di luar scope |
| BC-04 | Distributed quotas / throttling lintas node | Dipromosikan ke FR-43/44/45 dan E8; strict store/fencing serta fail-closed diwajibkan untuk klaim strict. Standalone tanpa quota cluster tetap tanpa store |
| BC-05 | Protocol translation, JSON↔gRPC, XML/SOAP mediation | Browser gRPC-Web subset kini FR-79/R7. General JSON↔gRPC/XML/SOAP tetap E6 dengan descriptor/schema/status/deadline/streaming gate; pass-through bukan payload translation |
| BC-06 | Aggregator/BFF | Evaluasi use case khusus dengan fan-out deadline, cancellation/partial failure dan biaya; logika bisnis tetap di service BFF eksternal sebagai default |
| BC-07 | Developer portal/lifecycle/monetization | Lifecycle/promotion menjadi FR-41/42, hosted metering menjadi FR-56/57. Developer portal/self-service marketplace tetap studi E6 |
| BC-08 | Shared/distributed response cache | Sesudah cache lokal terbukti; invalidation, credentials/tenant partition, consistency dan store outage menjadi kontrak baru |
| BC-09 | API product catalog/developer portal | Consumer self-service, app registration, access request/approval, docs/SDK discoverability; memperinci sisa portal BC-07, bukan otomatis bagian admin console |
| BC-10 | Advanced policy workflows/governance | Conditional shared flows, external PDP/OPA, organization policy lint, data-residency/retention dan bounded debug sessions; FR-70/84 hanya fondasi typed bundle/APIOps |
| BC-11 | GraphQL-aware security/federation | Schema/field/cost/depth/subscription policies dan UDG/federation; HTTP proxy GraphQL bukan kemampuan ini |
| BC-12 | Event/broker API mediation | Kafka/NATS/RabbitMQ adapters, delivery/backpressure/consumer offset/replay semantics dan event mapping; SSE/WS/UDP bukan broker management |
| BC-13 | AI/MCP-specific gateway | Model/tool authorization, session/stream protocol, prompt/PII controls, token accounting/budgets dan provider policy; tidak tersirat dari pass-through HTTP |
| BC-14 | Portable plugin ABI | WASM/Go external interoperability feasibility, sandbox/ABI/dependency/security/licensing gate; Rust/Lua/Python saat ini tidak mengeksekusi plugin Kong/Traefik langsung |

### Non-goals rilis awal

M1 tidak menyediakan OAuth authorization server, WAF lengkap, DDoS scrubbing, developer portal, billing/monetisasi, response cache, GraphQL query analysis, HTTP/3, proxy TCP/UDP umum, AI token accounting, arbitrary code multi-tenancy, atau kompatibilitas langsung Kong/Tyk/Traefik plugin. L4/QUIC dan certificate discovery FR-58–85 ditargetkan profil reverse proxy terpisah setelah gate terkait, bukan kemampuan M1 yang sudah tersedia. Cache lokal, WAF dan integrasi security tambahan hanya masuk tranche ekstensi yang dinyatakan; shared cache dan sisa kemampuan BC tetap backlog. Hosted/billing FR-56/57 adalah profil opsional sesudah v1.0, bukan scope M1. PostgreSQL untuk state managed, sedangkan database bisnis berada di belakang upstream; DP tidak menjalankan query bisnis.

Authentication dapat diterapkan gateway, tetapi otorisasi bisnis yang bergantung pada data domain tetap tanggung jawab backend. Traffic management bukan jaminan exactly-once.

## 8. Risiko dan keputusan produk

| Risiko | Mitigasi | Pemicu perubahan |
|---|---|---|
| Pingora tidak memenuhi protokol yang dijanjikan | Gate M0 sebelum roadmap fitur bertambah | Bukti streaming/TLS gagal setelah perbaikan integrasi |
| Runtime Lua menyumbat worker | Pool terbatas dan dedicated execution thread; M1 tanpa host call jaringan | p99 atau isolation gate gagal |
| Tiga bahasa meningkatkan beban maintenance | Python hanya optional component; kontrak versioned; sedikit capability plugin | Tim tidak mampu menjaga compatibility matrix |
| Kubernetes scope membesar | Preview dipisahkan dari conformance beta | Core feature belum dapat dipenuhi |
| False confidence dari benchmark | Reproducible workload dan hasil mentah | Generator jenuh, workload tidak sebanding, hasil tak dapat diulang |

## 9. Release readiness dan keputusan terbuka

Release stabil membutuhkan semua requirement pada scope release lulus, tidak ada temuan security kritis/tinggi yang belum ditangani pada surface yang dirilis, runbook upgrade/rollback, artefak lintas arsitektur, serta bukti pengujian yang dapat diulang. Tidak ada klaim Gateway API conformant sebelum report dan profilnya benar-benar memenuhi proses upstream.

Keputusan pengguna: nama **ZAAF Gracia**, open-source untuk perusahaan/komunitas/personal, deployment VM dan Kubernetes, UI browser dengan referensi ungu dan DT Flow. Linux menjadi target deployment utama; plugin hanya dari administrator tepercaya; satu domain administrasi per deployment. UI U1/U2 dapat dimulai setelah fondasi V1, sejajar pengembangan runtime, tanpa membuat browser/Python wajib untuk file/CLI. Jumlah anggota tim, tanggal release, nama/domain publik, dan anggaran belum diberikan, sehingga kalender dan biaya tidak diestimasi sebagai komitmen.

Lisensi kode orisinal: **GPL-3.0** (diputuskan pengguna 12 Desember 2026 saat repository dibuat; menggantikan rekomendasi awal Apache-2.0); source Tyk/Kong tidak disalin ke paket ini. Adoption measurement menggunakan uji pengguna dan laporan sukarela; telemetry produk ke vendor tidak aktif secara default.

## 10. Semantik referensi dan provenance requirements

Keenam poster dipakai sebagai checklist kebutuhan, bukan standar normatif, instruksi eksekusi, atau spesifikasi keamanan yang sudah terverifikasi. [Analisis gap](CAPABILITY_GAP_ANALYSIS.md) mencatat setiap sumber, bagian yang telah tercakup, tambahan, backlog dan koreksi. Routing/database/framework tidak disamakan; status HTTP bukan diagnosis akar masalah yang pasti; access token JWT harus diverifikasi, bukan sekadar decode.

Dasar pemeriksaan semantik: [HTTP RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html), [JWT BCP RFC 8725](https://www.rfc-editor.org/rfc/rfc8725.html), [OAuth security BCP RFC 9700](https://www.rfc-editor.org/rfc/rfc9700.html), [CORS Fetch Standard](https://fetch.spec.whatwg.org/#http-cors-protocol), dan [WCAG 2.2](https://www.w3.org/TR/WCAG22/). Angka, prioritas, palet, subset dan tranche implementasi adalah keputusan rancangan ZAAF Gracia. Lihat [acceptance matrix](ACCEPTANCE_MATRIX.md) untuk seluruh FR/NFR dan [implementation plan](IMPLEMENTATION_PLAN.md) untuk task U/E yang belum dikerjakan.

## 11. Alur prioritas environment, consumer plan dan operasi

Environment dan API version adalah dimensi berbeda: promotion memindahkan artifact yang direview ke target environment, sedangkan version routing memilih kontrak API dalam environment itu. Promotion tidak menyalin secret mentah atau counter quota; endpoint/secret references dipetakan dan diverifikasi di target. Default source dan target memakai issuer/credential scope terpisah.

Consumer adalah identity stabil hasil authentication, bukan setiap API key; beberapa credential dapat dipetakan ke consumer yang sama. Usage plan mengatur entitlement dan budget setelah authentication/authorization, bukan menggantikannya. Default scope kuota memisahkan environment; quota lintas-environment hanya bila operator membuat quota group eksplisit. Daily/monthly UTC windows dan counter admission dihitung oleh authoritative service sebelum upstream. Respons backend gagal tetap mengonsumsi admission; refund bukan default. CLI explain statis tidak mengurangi quota.

RPS/burst, concurrency, period quota dan billing adalah empat kontrol berbeda. Node bertambah tidak membuat consumer mendapat quota baru; local RPS memang per-node dan ditampilkan demikian. Store outage menghasilkan 503 pada strict routes, budget habis 429 dengan waktu reset/retry yang benar. Mode offline/soft hanya boleh melalui profil berbeda yang diberi label batas overshoot; bukan fallback otomatis dari strict.

HA mensyaratkan failure-domain/LB/store/secret design selain jumlah replica. HPA menambah pod, bukan otomatis kapasitas cluster atau database; VM autoscale membutuhkan scaler/provisioner operator. Semua target NFR-13–16 adalah target engineering lab dengan asumsi yang dinyatakan, belum hasil ukur atau SLA. Rujukan: [Kubernetes HPA](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/), [disruptions](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/), [PostgreSQL 17 standby](https://www.postgresql.org/docs/17/warm-standby.html).

## 12. Kelompok produk Reverse Proxy & Ingress Controller

Tujuan profil ini: menyediakan routing edge untuk VM/container/Kubernetes, discovery otomatis, TLS lifecycle dan traffic handling lintas protocol yang dinyatakan. Fondasi yang sudah direncanakan (routing/TLS/load balancing/health/reload/Gateway API/observability) dipakai ulang, bukan dihitung sebagai kemampuan baru seluruhnya. Menu dan alur ada pada [UI/UX](ui/WEB_CONSOLE_DESIGN.md); capability-to-task map pada [workstream reverse proxy](REVERSE_PROXY_INGRESS.md).

Satu deployment set tetap mempunyai owner otoritatif. Provider bundle adalah konfigurasi owner yang secara eksplisit mendelegasikan scope adapter, bukan independent writers. Trust policy mandatory lebih tinggi dari label/annotation/file subordinate. Revoke/delete permission kritis tetap memblokir route/endpoint meskipun update unrelated invalid; invalid config umum tidak membuat compiler menerima metadata tak tepercaya. Ingress dan Gateway API memiliki precedence/status berbeda dan uji terpisah.

Tidak semua middleware HTTP berlaku untuk TCP/UDP/encrypted passthrough. UI menolak binding unsupported dan membedakan protocol-appropriate security. ACME multi-node, TCP/UDP, HTTP3 dan gRPC-Web memerlukan bukti sendiri; F1 HTTP probes tidak memenuhi gate tersebut. Traefik Proxy OSS berbeda dari Hub API Gateway/APIM; research tidak menjanjikan seluruh fitur vendor komersial sebagai scope mandatory ZAAF.
