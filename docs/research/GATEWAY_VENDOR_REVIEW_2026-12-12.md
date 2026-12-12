# Review teknis Kong, Tyk, Apigee dan Traefik

Tanggal pemeriksaan sumber: **12 Desember 2026**. Tujuan: memperbaiki feature/capability requirements ZAAF Gracia, khususnya kelompok **Reverse Proxy & Ingress Controller**. Ini review dokumentasi/source primer, bukan benchmark langsung, review source-code menyeluruh, pembelian lisensi atau uji conformance empat vendor. Dokumentasi rolling dapat berubah; pin versi/image/plugin/edition pada evaluasi implementasi. Klaim vendor mengenai throughput, adopsi atau unlimited scale tidak digunakan sebagai bukti perbandingan performa.

## 1. Kesimpulan dan batas perbandingan

| Produk yang dibandingkan | Peran utama | Kelebihan teknis yang relevan | Batas penting |
|---|---|---|---|
| Kong Gateway OSS; Enterprise/Konnect dinyatakan terpisah | Extensible API gateway dan APIOps | Entity/plugin model, declarative automation, Kubernetes integration, pilihan topology | OSS tidak identik Enterprise/Konnect; plugin/topology compatibility memengaruhi fungsi |
| Tyk Gateway; platform Self-Managed/Cloud/Hybrid terpisah | API management yang mencakup REST/GraphQL/event APIs | Policy/key lifecycle, GraphQL/UDG, extensibility, analytics export dan publishing | Gateway/Pump OSS berbeda Dashboard/Portal/Operator/MDCB yang berlisensi; Streams tidak dianggap fitur gratis universal |
| Apigee dan Apigee hybrid | API management enterprise | Policy/flow mediation, API products, developer/app lifecycle, analytics dan monetization | Bukan OSS standalone; hybrid runtime dikelola pelanggan tetapi management plane tetap Google Cloud; add-on/environment entitlements berlaku |
| Traefik Proxy OSS; Hub API Gateway/APIM terpisah | Application reverse proxy, load balancer, discovery dan ingress | Provider-driven dynamic config, networking L7/L4, TLS automation, routing/middleware dan Kubernetes | JWT/OIDC/distributed features/portal pada Hub tidak diklaim native Proxy OSS; provider/protocol support tidak seragam |

**Penilaian untuk ZAAF:** fondasi API gateway dan reverse proxy tumpang tindih. FR-03/04/05/09/13/20–24/29/34–38/46–48 sudah merencanakan routing, TLS, reload, balancing, Kubernetes dan operasi. Gap nyata adalah provider discovery/file-watch/Docker labels, Ingress v1, cert automation, richer routing/service graph, middleware composition, L4/QUIC/browser bridges dan observability provenance. Menambahkan menu bukan bukti semua kemampuan itu sudah tersedia.

## 2. Kong — platform plugin dan APIOps

### Runtime, entities dan extensibility

Kong memodelkan Gateway Services, Routes, Consumers dan Plugins. Plugin dapat dipasang global atau pada scope entity; scoping menentukan di mana security/traffic/transform dijalankan. Katalog plugin luas membantu integration reuse, tetapi harus diperiksa per plugin: enterprise/AI entitlement, topology, protocol dan versi. **Kelebihan:** operator dapat membangun governance reusable tanpa mengubah setiap backend. **Risiko desain:** plugin order/scope dapat membuat perilaku sulit diprediksi bila tidak diekspos pada explain/test tooling. [Gateway entities/plugins](https://developer.konghq.com/gateway/entities/plugin/), [Plugin Hub](https://developer.konghq.com/plugins/)

### Deployment dan ketahanan

Traditional mode menyimpan entity pada DB; DB-less menyimpan konfigurasi deklaratif; hybrid memisahkan CP/DP dan mempertahankan last-known configuration ketika CP tidak tersedia. OSS mendukung traditional/DB-less, sedangkan hybrid merupakan kemampuan Enterprise/Konnect menurut panduan migrasi resmi. Plugin yang membutuhkan mutasi DB mempunyai batas pada DB-less/hybrid; local/Redis limit tidak disamakan dengan strategi cluster. **Pelajaran:** ZAAF sudah memilih snapshot/source-owner/freshness, tetapi capability compatibility harus terlihat sebelum publish. [Topology](https://developer.konghq.com/gateway/deployment-topologies/), [OSS→Enterprise](https://developer.konghq.com/gateway/upgrade/migrate-oss-to-ee/), [Hybrid limitations](https://developer.konghq.com/gateway/hybrid-mode/)

### Developer experience dan kelebihan

decK mendukung automation deklaratif/APIOps; KIC memetakan konfigurasi Kubernetes, sedangkan Konnect menambah pengelolaan platform/DP. Tool dipilih menurut source of truth; jangan menganggap decK sync mengelola DB-less persis seperti DB-backed Admin API. Kelebihan arsitekturalnya adalah tooling delivery dan ecosystem, bukan angka benchmark yang otomatis bisa diwarisi ZAAF. [Management tools](https://developer.konghq.com/tools/), [DB-less caveats](https://developer.konghq.com/gateway/db-less-mode/), [decK](https://developer.konghq.com/deck/)

### Batas edisi dan implikasi ZAAF

Repository Kong yang ditinjau memakai Apache-2.0; itu bukan lisensi seluruh plugin/layanan Enterprise/Konnect. [Repository license](https://raw.githubusercontent.com/Kong/kong/master/LICENSE). ZAAF mengambil konsep entity/scope/test/diff dan compatible capability ledger, tanpa menyalin source/schema vendor atau menjanjikan Kong plugin compatibility. Prioritas: FR-70 middleware composition dan FR-84 APIOps bundle/lint/diff; portal/catalog/AI tetap discovery tersendiri.

## 3. Tyk — policy/key lifecycle, GraphQL dan event APIs

### Komponen platform dan model pengelolaan

Tyk memisahkan Gateway dari Dashboard, Developer Portal, Pump, Operator dan MDCB. Dokumentasi edisi saat ditinjau menyebut Gateway/Pump sebagai OSS MPL-2.0; Dashboard/Portal/Operator/MDCB memerlukan lisensi. **Kelebihan:** pola API lifecycle, subscription dan publishing lebih lengkap daripada proxy jaringan saja. **Batas:** jangan mengira pemasangan gateway OSS otomatis menyediakan UI, portal atau Kubernetes Operator berfitur sama. [Editions](https://tyk.io/docs/apim), [Self-managed components](https://tyk.io/docs/getting-started/quick-start)

### Traffic policy, discovery dan extensibility

Rate limit dan quota dapat diterapkan pada beberapa scope API/key/policy; pemilihan algoritma/state memengaruhi consistency/performance. Tyk juga mempunyai upstream service discovery, routing dan custom middleware/plugin model. Ini menguatkan kebutuhan ZAAF untuk identity stabil, plan scope, discoverability dan failure budgets. Review ini tidak memakai klaim forum bahwa limiter tertentu selalu 100% akurat sebagai bukti durable failover. [Traffic limits](https://tyk.io/docs/5.4/basic-config-and-security/control-limit-traffic/rate-limiting/), [Service discovery](https://tyk.io/docs/planning-for-production/ensure-high-availability/service-discovery), [Rich plugin contract](https://tyk.io/docs/5.5/plugins/supported-languages/rich-plugins/rich-plugins-data-structures/)

Catatan versi: tautan rate-limit/rich-plugin 5.4/5.5 dipakai untuk konteks model, bukan klaim current defaults. Algoritma/build/edition yang dipilih harus diperiksa ulang terhadap release tepat sebelum evaluasi runtime.

### GraphQL dan event-driven capabilities

Universal Data Graph menambahkan komposisi/exposure graph dan kontrol graph; ini berbeda dari HTTP pass-through ke GraphQL endpoint. Streams menambahkan broker/event mediation, transformation dan policy pada aliran event; SSE/WebSocket pass-through ZAAF belum berarti mempunyai broker management atau delivery semantics yang sama. Ketersediaan Streams/advanced features diverifikasi menurut build/lisensi, bukan diasumsikan pada semua Gateway OSS. [UDG](https://tyk.io/universal-data-graph/), [Streams](https://tyk.io/event-native-apim/)

### Pelajaran dan trade-off

ZAAF sudah memiliki FR-31–45 untuk identity/consumer/plans/quota dan FR-38/53/57 untuk observability/tooling/metering. Tambahan langsung yang relevan adalah dynamic discovery/provider scope dan compatibility ledger. GraphQL schema/field/cost policy, UDG dan broker mediation dicatat sebagai BC-11/12 untuk discovery, karena mengubah model resource/authorization dan backpressure jauh melampaui reverse proxy biasa. Tidak ada klaim ZAAF sudah sepadan dengan Tyk APIM.

## 4. Apigee — policy flows dan pengelolaan produk API

### Policy dan mediation

Apigee menyediakan proxy/policy flows untuk traffic management, security, caching, mediation dan extension logic. Policy standard dan extensible mempunyai applicability/environment entitlement berbeda. **Kelebihan:** reusable policy/conditional flows dan fault handling mendukung governance enterprise serta modernisasi backend. **Trade-off:** flexibility menambah debugging, deployment dan entitlement complexity; tidak semua policy aman untuk streaming/full-body workloads. [Overview](https://docs.cloud.google.com/apigee/docs/api-platform/get-started/what-apigee), [Policy categories](https://docs.cloud.google.com/apigee/docs/api-platform/reference/policies/reference-overview-policy)

### API products, consumer experience dan monetization

API product, developer/app registration dan security policy membentuk API program, bukan hanya upstream list. Monetization mengaitkan produk dan rate plan; ini berbeda dari menghitung metric gateway atau local token bucket. ZAAF sudah merencanakan usage plans/consumer quota dan hosted metering, tetapi belum memiliki consumer self-service portal/catalog yang dirilis. [Product/app linkage](https://docs.cloud.google.com/apigee/docs/api-platform/analytics/analytics-services-overview), [Monetization](https://docs.cloud.google.com/apigee/docs/api-platform/monetization/overview)

### Analytics dan operasi

Analytics memberikan dimensi proxy/environment/target/developer/app dan custom analysis. Ini kelebihan untuk API program visibility; analytics bukan otomatis real-time authoritative quota atau invoice. Apigee hybrid menempatkan runtime pada supported Kubernetes platforms pelanggan dengan management plane di Google Cloud, sehingga tidak setara dengan offline standalone VM. [Analytics](https://docs.cloud.google.com/apigee/docs/api-platform/analytics/analytics-services-overview), [Hybrid](https://docs.cloud.google.com/apigee/docs/hybrid/v1.17/what-is-hybrid)

### Implikasi ZAAF

Ambil reusable policy bundles, revision impact/diff, bounded debug provenance dan lifecycle checks, bukan menambahkan backend business orchestration sembarang di hot path. FR-84 dan menu diagnostics memasukkan aspek delivery; BC-09/10 mencatat product catalog/portal/shared policy workflows serta governance lebih lanjut. GraphQL/SOAP mediation, advanced abuse analytics dan AI features memerlukan requirement dan threat model terpisah. Jangan menjanjikan managed-cloud operational outcomes sebelum profil hosted E13 terbukti.

## 5. Traefik — pendalaman reverse proxy dan ingress

### 5.1 Produk dan edisi

Traefik Proxy OSS adalah fondasi networking. Hub API Gateway menambah native enterprise access/security/distributed capabilities; Hub API Management menambah lifecycle/portal/multi-cluster APIM. Matrix resmi menempatkan native JWT/OIDC, token introspection, API key, distributed rate limiting/ACME dan cache pada Hub, bukan native core Proxy OSS. Plugin/ForwardAuth dapat memberi integrasi tambahan, tetapi bukan alasan menandai seluruh fitur Hub sebagai native OSS. Source Proxy memakai MIT. [Feature matrix](https://doc.traefik.io/traefik/features/), [License](https://raw.githubusercontent.com/traefik/traefik/master/LICENSE.md)

### 5.2 Discovery sebagai mekanisme kontrol

Provider mengamati API/metadata, lalu memperbarui konfigurasi dinamis: Docker/Swarm labels; Kubernetes Ingress/Gateway API/CRD; File; Consul Catalog/Nomad/ECS; HTTP dan beberapa KV stores. Per-provider support berbeda dan nama provider bukan Kubernetes namespace. **Kelebihan:** route mengikuti lifecycle workload, mengurangi edit manual. **Trade-off:** API/socket permissions, event storm, collision, stale endpoints dan metadata berbahaya menjadi bagian security boundary. [Provider overview](https://doc.traefik.io/traefik/reference/install-configuration/providers/overview/), [Docker provider](https://doc.traefik.io/traefik/reference/install-configuration/providers/docker/)

ZAAF FR-61–66 memakai opt-in scoping, exposed-by-default false untuk discovery container, typed provenance, conflict rejection dan bounded watch. Multi-provider bukan izin last-writer-wins menimpa auth dari CP/K8s. File watch dan provider events tetap melewati compiler/prepare/activate, dengan revocation overlay bagi dependency keamanan yang dicabut.

### 5.3 EntryPoints, routers, services dan transport

EntryPoints menerima koneksi; routers memilih request/connection; services mendistribusikan ke backend; middleware memproses tahap L7/L4 yang relevan. Trusted forwarded headers/PROXY protocol berbeda dari sekadar menerima IP header client. ServersTransport mencakup policy koneksi upstream/TLS. **Pelajaran ZAAF:** objek yang sama ditampilkan di API Routes/Upstreams dan kelompok menu baru, bukan runtime paralel. [EntryPoints](https://doc.traefik.io/traefik/reference/install-configuration/entrypoints/), [Transport](https://doc.traefik.io/traefik/reference/routing-configuration/http/load-balancing/serverstransport/)

### 5.4 Traffic distribution

Traefik membedakan strategi antar-server dari komposisi antar-service: weighted distribution, sticky/hash, mirroring dan failover berguna untuk canary, session affinity dan shadow testing. Mirroring dapat melakukan buffering, sehingga ZAAF sengaja memilih bounded body dan redaction default. **Risiko:** shadow POST dapat memicu efek samping kedua, affinity dapat mengurangi fairness, fallback/retry dapat menggandakan operasi. ZAAF tidak menyalin default tanpa budget dan safe-method contract. [Service load balancing](https://doc.traefik.io/traefik/reference/routing-configuration/http/load-balancing/service/), [Retry](https://doc.traefik.io/traefik/reference/routing-configuration/http/middlewares/retry/)

### 5.5 Middleware dan external auth

Chain, header/path manipulation, redirects, compression, buffering limits, rate/inflight controls, error handling dan ForwardAuth memberi reusable edge behavior. External auth memerlukan response/request header allowlists, fixed trusted destination, budgets dan identity sanitization. ZAAF memisahkan required security enforcement dari enrichment; chain tidak boleh menghilangkan native JWT/quota/WAF yang diwajibkan. [Middleware overview](https://doc.traefik.io/traefik/reference/routing-configuration/http/middlewares/overview/), [ForwardAuth](https://doc.traefik.io/traefik/reference/routing-configuration/http/middlewares/forwardauth/)

### 5.6 TLS dan cert automation

TLS termination, user certificates dan ACME mengurangi pekerjaan certificate lifecycle; advanced identity/resolver integration memberi profil tambahan. Namun issuance HA tidak otomatis aman dengan beberapa proxy sharing file/account state. ZAAF memilih external issuer/cert-manager untuk K8s sebagai profil awal dan single-authority ACME untuk standalone; distributed issuance memerlukan fencing dan validation gate sendiri. [ACME](https://doc.traefik.io/traefik/reference/install-configuration/tls/certificate-resolvers/acme/), [SPIFFE](https://doc.traefik.io/traefik/reference/install-configuration/tls/spiffe/)

### 5.7 Kubernetes Ingress versus Gateway API

Ingress controller mengamati Ingress/IngressClass/Service/Secret/EndpointSlice dan merekonsiliasi routing/status. Gateway API mempunyai resource, attachment, status dan permission model berbeda. Existing K1–K4 ZAAF belum otomatis menjadi Ingress controller. Traefik menyediakan keduanya serta custom resource/provider variants; kompatibilitas annotation/CRD tidak diartikan universal. ZAAF mengutamakan standard API, mencatat annotation subset dan memakai extension group sendiri hanya bila perlu. [Traefik Ingress](https://doc.traefik.io/traefik/reference/install-configuration/providers/kubernetes/kubernetes-ingress/), [Traefik Gateway API](https://doc.traefik.io/traefik/reference/install-configuration/providers/kubernetes/kubernetes-gateway/), [Kubernetes Ingress](https://kubernetes.io/docs/concepts/services-networking/ingress/)

### 5.8 Protokol dan observability

Traefik Proxy mencakup HTTP/2/3, WebSocket, gRPC dan TCP/UDP pada matrix resmi; gRPC-Web mempunyai middleware bridge. Dashboard/raw config berguna untuk route/service/provider status tetapi harus dilindungi dan disanitasi. ZAAF memisahkan HTTP/L4/QUIC capabilities dan diagnostics, bukan menandai JWT/body policies bekerja pada encrypted TCP passthrough. [Networking matrix](https://doc.traefik.io/traefik/features/), [gRPC-Web](https://doc.traefik.io/traefik/reference/routing-configuration/http/middlewares/grpcweb/), [Dashboard](https://doc.traefik.io/traefik/reference/install-configuration/api-dashboard/)

Pingora 0.9.1 fixture saat ini membuktikan subset HTTP1/2 dan streaming eksperimen, bukan L4/QUIC. Manifest upstream juga meminta satu TLS backend per build. R6/R7 menjalankan feasibility gate; dedicated Rust adapter/process dapat dipilih bila perlu, bukan menjanjikan protocol baru hanya lewat konfigurasi. [Pinned Pingora manifest](https://raw.githubusercontent.com/cloudflare/pingora/0.9.1/pingora/Cargo.toml)

## 6. Peta adopsi dan gap terhadap v0.3

| Kelompok kemampuan | Existing ZAAF requirements | Keputusan v0.4 |
|---|---|---|
| Auth/quota/TLS/observability | FR-05–07/10/18/31–38/43–57 | Pertahankan task existing, jangan menggandakan karena muncul pada vendor |
| HTTP proxy/routing/basic LB | FR-03/04/09/13/29/36 | Perluas FR-59/60/67–71/75/80 dengan profile gates |
| Discovery dan ingress compatibility | Gateway API FR-20–24; file config statis | FR-61–66, FR-82/85, R1–R3 |
| Auto certificates/workload identity | TLS manual/client mTLS FR-05/35 | FR-73/74, R5 |
| L4, QUIC dan browser bridge | HTTP/gRPC/SSE/WS saja | FR-76–79, R6/R7, terpisah dari MVP |
| UX/source diagnostics/APIOps | U1–U4 dan E7 | FR-58/81/84, R8; exact menu di dokumen UI |
| Native edge auth dan external auth | JWT/introspection/claims sudah ada | FR-72/83, R4; legacy mode opt-in |
| Catalog/portal/GraphQL/event/AI | Sebagian BC/E13 | BC-09–14 discovery; bukan mandatory core atau klaim parity |

## 7. Matriks kemampuan dan edisi

“Belum diverifikasi” berarti review ini tidak mempunyai bukti cukup untuk klaim spesifik, bukan produk pasti tidak mendukung. Matrix mencakup keluarga produk dengan label edisi, bukan checklist semua OSS. Source detail tercantum pada bagian vendor di atas.

| Capability | Kong | Tyk | Apigee | Traefik |
|---|---|---|---|---|
| Core HTTP/API proxy | Gateway | Gateway | API proxy platform | Proxy OSS |
| K8s routing | KIC; check Gateway API profile | Operator/Gateway API menurut edisi; generic Ingress tidak disamakan | Hybrid runtime di K8s; bukan bukti generic ingress controller | Proxy Ingress/CRD/Gateway providers |
| Container/provider auto-discovery | Provider catalog sejenis tidak dinilai menyeluruh | Upstream discovery; Docker labels parity tidak diverifikasi | Configured target/integration; bukan universal provider watcher | Kekuatan utama provider OSS |
| Extensibility | Plugin PDK+catalog; per-tier/topology | Custom middleware/plugins; per-build contracts | Standard/extensible policies dan flows | Proxy Go/WASM ecosystem; per-plugin trust/version |
| Native enterprise OIDC/API auth | Plugin-specific, sebagian Enterprise | API auth platform sesuai edisi | Policy-based access | Hub native; Proxy external auth berbeda |
| Quota/rate | Local/Redis/cluster menurut topology/plugin | Policy/API/key scopes, algoritma berbeda | Traffic/quota policies | Proxy local controls; Hub distributed |
| Weighted/health/sticky/shadow | Per-core/plugin capability harus dicek | Traffic controls/discovery; parity semua strategi tidak diasumsikan | Proxy target/policy flows; parity algorithm tidak dinilai | Rich service graph/strategy profiles |
| Automated cert lifecycle | ACME plugin per compatibility | TLS/cert controls; ACME parity tidak dinilai | Platform TLS lifecycle; bukan generic Proxy ACME | Proxy ACME; distributed issuance Hub |
| API delivery/GitOps | decK/KIC/Terraform | Operator/platform API workflows per component | Proxy revisions/deployment/platform APIs | Declarative providers; Hub lifecycle layer |
| Consumer portal/catalog | Konnect/edition products | Licensed Developer Portal | API product/developer/app publishing | Hub APIM, bukan Proxy |
| GraphQL-aware policy/composition | Plugin-specific | GraphQL/UDG capability | GraphQL support/policies sesuai profile | HTTP proxy bukan GraphQL governance otomatis |
| Event/broker mediation | Integration plugins, per supported action | Streams berlisensi; bukan sekadar SSE | Integration target/profile; broker semantics tidak dinilai penuh | TCP/UDP/WS forwarding bukan broker management |
| Analytics/program visibility | Gateway telemetry vs Konnect analytics | Pump vs Dashboard reporting | Dimensi proxy/app/product dan custom analysis | Proxy per-cluster observability; Hub multi-cluster/APIM |
| Hybrid control ownership | Enterprise/Konnect CP/DP | Self-managed/cloud/hybrid components | Google-managed CP + customer K8s runtime | Proxy providers; Hub management berbeda |
| Standalone core lisensi OSS yang ditinjau | Repository Apache-2.0 | Gateway/Pump MPL-2.0 menurut edition docs | Commercial managed/hybrid platform | Proxy MIT |

Perbedaan ini mendasari pemilihan **capability profiles**, bukan menyatakan satu produk unggul mutlak. Kelebihan depend pada workload, trust model, topology dan entitlement; live benchmark/security review tetap diperlukan sebelum pilihan deployment.

## 8. Urutan yang disarankan dan batas bukti

1. Selesaikan runtime M1 V2–V8 dan UI U1/U2; R1/R8 dapat menyiapkan model/explain/provider views setelah V1 tanpa fake apply.
2. R1/R4/R5 membuat reverse proxy L7 operasional dengan file discovery/cert profiles; advanced features menunggu gate E1/E3/E9 yang relevan.
3. R2 Docker/Swarm dan R3 Ingress/Gateway API/extension/migration menambah sumber secara scoped, bukan memperluas privilege semua deployment.
4. R6 L4 dan R7 QUIC/gRPC-Web adalah feature profiles tersendiri dengan resource/security/protocol evidence; tidak diwarisi test HTTP atau conformance K4.
5. Pertumbuhan APIM menuju portal/graph/events/AI dipilih lewat discovery/ADR, bukan menambahkan seluruh katalog vendor ke MVP.

**Tidak ada benchmark empat vendor yang dijalankan.** Review tidak menyimpulkan ZAAF lebih cepat, lebih aman atau setara fitur. Keunggulan yang ingin diuji: instalasi standalone opsional, Rust core yang terukur, explain/provenance, source ownership yang jelas serta UI API+reverse-proxy yang konsisten. Semua fitur v0.4 baru tetap planned sampai acceptance terkait lulus.
