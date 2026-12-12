# Sumber primer dan batas bukti

Dibaca pada 10 Desember 2026. Dependency Rust F0 kini telah di-resolve dan dikunci; wire probes F1 telah dijalankan lokal. Benchmark kapasitas runtime produksi belum dijalankan. Branch main/latest dapat berubah. Implementasi memakai release/lockfile dari task F0/K4.

| Sumber | Fakta yang digunakan | Implikasi rancangan |
|---|---|---|
| [Pingora Cargo.toml pada tag 0.9.0](https://raw.githubusercontent.com/cloudflare/pingora/0.9.0/pingora/Cargo.toml) | Feature proxy/lb/OpenSSL; satu TLS backend; rustls ditandai eksperimental pada baseline | Evaluasi OpenSSL dahulu, pin dependency dan native library |
| [Pingora quick start](https://raw.githubusercontent.com/cloudflare/pingora/main/docs/quick_start.md) | Server lifecycle, ProxyHttp, upstream selection dan HTTP proxy service | Dasar adapter F1/V2, diverifikasi terhadap versi yang dipin |
| [Pingora ProxyHttp](https://docs.rs/pingora/latest/pingora/proxy/trait.ProxyHttp.html) | Request/response/body/trailer/error callbacks | Mapping lifecycle diuji, bukan diasumsikan dari nama callback |
| [mlua](https://docs.rs/mlua/latest/mlua/) | Lua backend, async dan send/VM synchronization | Bounded executor dan state isolation |
| [Lua state API](https://docs.rs/mlua/latest/mlua/struct.Lua.html) | Instruction hook dan memory limit | Budget bukan jaminan preemption native call |
| [Tyk middleware](https://raw.githubusercontent.com/TykTechnologies/tyk/master/gateway/middleware.go) | Lifecycle middleware dan wrapper instrumentasi | SDK dengan lifecycle eksplisit |
| [Tyk Protobuf dispatcher](https://raw.githubusercontent.com/TykTechnologies/tyk/master/coprocess/proto/coprocess_object.proto) | Kontrak coprocess request/response lintas bahasa | Plugin Python melalui kontrak terbatas sendiri |
| [Kong plugin phases](https://developer.konghq.com/custom-plugins/handler.lua/) | Perbedaan access, header/body filter, buffered response dan log | Header-only plugin awal; streaming tetap pass-through |
| [Kong hybrid mode](https://developer.konghq.com/gateway/hybrid-mode/) | Pemisahan control/data plane dan penggunaan konfigurasi terakhir | CP optional untuk request, staleness policy eksplisit |
| [Kong Python plugin](https://developer.konghq.com/custom-plugins/python/) | Python plugin server dan PDK | Proses plugin terpisah dari CP |
| [Gateway API v1.7.0 release](https://github.com/kubernetes-sigs/gateway-api/releases/tag/v1.7.0) | Release yang dijadikan baseline review | CRD dan suite dipin bersama |
| [ReferenceGrant v1.7.0 source](https://raw.githubusercontent.com/kubernetes-sigs/gateway-api/v1.7.0/apis/v1/referencegrant_types.go) | Runtime permission/revocation dan tidak adanya status subresource | Grant deletion memicu reevaluation; tidak menulis status buatan |
| [Gateway API conformance](https://gateway-api.sigs.k8s.io/docs/conformance/) | Core, Extended, profiles dan laporan reproducible | Preview dipisahkan dari klaim conformance |
| [gRPC deadlines](https://grpc.io/docs/guides/deadlines/) | Batas waktu harus ditentukan dan pekerjaan server perlu dihentikan | Deadline/remaining budget pada plugin RPC |
| [gRPC cancellation](https://grpc.io/docs/guides/cancellation/) | Cancel tidak otomatis menghentikan semua computation aplikasi | Cooperative cancellation dan batas worker process |
| [FastAPI worker deployment](https://fastapi.tiangolo.com/deployment/server-workers/) | Proses worker dan deployment lifecycle terpisah | CP, controller dan plugin tidak dicampur dalam satu process |
| [JWT BCP RFC 8725](https://www.rfc-editor.org/rfc/rfc8725.html) | Algorithm verification serta issuer/audience validation | Native JWT policy dengan trusted key source |
| [HTTP semantics RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html#section-9.2.2) | Larangan automatic retry non-idempotent oleh proxy | Retry off pada M1 |

Pilihan modul, scope M1–M4, default budget dan target lab adalah rekomendasi rancangan produk ini, bukan ketentuan dari repository referensi. Tidak ada source implementasi Tyk/Kong yang disalin.

Tambahan implementasi F0: [Pingora 0.9.1 release](https://github.com/cloudflare/pingora/releases/tag/0.9.1) menjelaskan perbaikan panic koneksi pada Tokio 1.54+ dan dependency floor zstd. Pemilihan patch dan versi aktual ada pada artifacts/dependency-baseline.json.

## Tambahan PRD v0.2 — diperiksa 12 Desember 2026

| Sumber primer / sumber pengguna | Penggunaan dalam pembaruan |
|---|---|
| Enam gambar pengguna S1–S6 pada [analisis gap](CAPABILITY_GAP_ANALYSIS.md) | Checklist kapabilitas; bukan spesifikasi normatif atau instruksi eksekusi |
| [Referensi Pinterest](https://co.pinterest.com/pin/1010424866464086285/) dan screenshot Properties/Maintenance/Leasing pengguna | Struktur dashboard, sidebar ungu, canvas terang dan komponen; exact font/animasi tidak dapat disimpulkan dari screenshot |
| Font DT Flow lokal, Regular/Medium/Semibold/Bold | Pilihan tipografi pengguna; bukan font yang diklaim ditemukan di referensi dan bukan aset redistribusi yang sudah disertakan |
| [HTTP semantics RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html) | Method/status, conditional requests dan If-Match; failed precondition 412 berbeda dari konflik domain 409 |
| [HTTP/1.1 RFC 9112](https://www.rfc-editor.org/rfc/rfc9112.html) dan [HTTP/2 RFC 9113](https://www.rfc-editor.org/rfc/rfc9113.html) | Framing/transport dan security test coverage |
| [Problem Details RFC 9457](https://www.rfc-editor.org/rfc/rfc9457.html) | Format error API admin/console; tidak menulis ulang semua respons upstream |
| [JWT BCP RFC 8725](https://www.rfc-editor.org/rfc/rfc8725.html) | Alg/key/type verification, audience/issuer dan batas keamanan JWT |
| [Bearer RFC 6750](https://www.rfc-editor.org/rfc/rfc6750.html), [OAuth security BCP RFC 9700](https://www.rfc-editor.org/rfc/rfc9700.html) | Bearer handling dan pemisahan IdP/resource-server/token lifecycle |
| [Token introspection RFC 7662](https://www.rfc-editor.org/rfc/rfc7662.html) | Kontrak integrasi opaque access-token opt-in |
| [Basic RFC 7617](https://www.rfc-editor.org/rfc/rfc7617.html) | Basic bukan enkripsi; backlog legacy opt-in |
| [Message signatures RFC 9421](https://www.rfc-editor.org/rfc/rfc9421.html) | Acuan studi HMAC/signature standar; belum profil implementasi yang dipilih |
| [Caching RFC 9111](https://www.rfc-editor.org/rfc/rfc9111.html) | Gate subset cache opt-in; Cache-Control/Vary/isolation dan conditional behavior |
| [Fetch CORS](https://fetch.spec.whatwg.org/#http-cors-protocol) | Semantik CORS/preflight/credentials, terpisah dari API authentication |
| [WCAG 2.2](https://www.w3.org/TR/WCAG22/) | Target aksesibilitas console dan pengujian otomatis/manual |
| [Next.js Route Handlers](https://nextjs.org/docs/app/getting-started/route-handlers) | Backend application endpoint sebagai upstream, bukan runtime baru di gateway |
| [OpenTelemetry Collector](https://opentelemetry.io/docs/collector/) | Integrasi ekspor observability opsional; collector bukan dependency forwarding |

Palet hex, ukuran, weight DT Flow, prioritas, tahap M1.1/M2-extension dan batas subset merupakan keputusan rancangan ZAAF Gracia. Verifikasi sumber tidak membuktikan implementasi/conformance. Source main/latest tetap bukan alasan mengganti dependency lock yang telah diuji.

## Tambahan PRD v0.3 — diperiksa 12 Desember 2026

| Sumber | Penggunaan / batas |
|---|---|
| Dua gambar pengguna S7/S8 pada [coverage](SCREENSHOT_COVERAGE_V0.3.md) | Checklist fungsi inti dan fitur AWS; tidak mengeksekusi CTA/poster atau menganggap pricing/SLA vendor sebagai requirement ZAAF |
| [AWS feature matrix](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-vs-rest.html) | Perbedaan REST/HTTP API dan integration scope; tidak mengklaim parity generik |
| [AWS usage plans](https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-api-usage-plans.html) | Usage plan vs authentication; quota AWS best-effort berbeda dari target strict ZAAF |
| [AWS deployment/stage](https://docs.aws.amazon.com/apigateway/latest/developerguide/set-up-deployments.html) | Inspirasi stage/release; ZAAF merancang target mapping/approval/source ownership sendiri |
| [SigV4](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv.html) | Outbound SDK signing dan batas klaim inbound IAM verification |
| [Cognito access token](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html) | Issuer-specific access-token/client/scope binding, tidak menerima ID token sebagai access token |
| [Lambda integration](https://docs.aws.amazon.com/lambda/latest/dg/services-apigateway.html) | Event/response integration bukan proxy HTTP biasa; supported event subset perlu tests |
| [Kubernetes HPA](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/) | Autoscaling resource/metrics dan capacity assumptions; versi manifest diuji saat E9 |
| [Kubernetes disruptions](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/) | Voluntary/involuntary disruption dan batas PDB |
| [PostgreSQL 17 standby](https://www.postgresql.org/docs/17/warm-standby.html) | Durability/failover assumptions untuk strict quota; tidak menaikkan baseline PostgreSQL 17 diam-diam ke current |

Model, nilai HPA lab, target failover/scale dan strict admission adalah keputusan rancangan ZAAF, belum hasil ukur. Sumber primer mendukung batas teknis, bukan membuktikan fitur yang direncanakan sudah berfungsi.

## Review vendor dan reverse proxy v0.4 — 12 Desember 2026

Review penuh dengan sitasi per bagian: [Kong/Tyk/Apigee/Traefik](research/GATEWAY_VENDOR_REVIEW_2026-12-12.md). Dokumen rolling, edition dan compatibility tidak dianggap sama dengan release yang dipin atau hasil live benchmark.

| Kelompok sumber primer | Keputusan yang didukung |
|---|---|
| [Kong Gateway](https://developer.konghq.com/gateway/), [Plugin Hub](https://developer.konghq.com/plugins/), [plugin entities](https://developer.konghq.com/gateway/entities/plugin/) | Entity/scope/plugin model; edition/topology per plugin, bukan semua fitur native OSS |
| [Kong topology](https://developer.konghq.com/gateway/deployment-topologies/), [OSS→EE](https://developer.konghq.com/gateway/upgrade/migrate-oss-to-ee/), [hybrid](https://developer.konghq.com/gateway/hybrid-mode/), [DB-less](https://developer.konghq.com/gateway/db-less-mode/) | CP/DP versus DB-less/source ownership dan plugin state limitations; hybrid tidak disamakan dengan OSS |
| [Kong tools](https://developer.konghq.com/tools/), [decK](https://developer.konghq.com/deck/) | APIOps lint/diff/test/delivery; tool harus cocok topology |
| [Tyk editions](https://tyk.io/docs/apim), [platform quickstart](https://tyk.io/docs/getting-started/quick-start) | Gateway/Pump OSS vs licensed Dashboard/Portal/Operator/MDCB; no inferred free full APIM |
| [Tyk discovery](https://tyk.io/docs/planning-for-production/ensure-high-availability/service-discovery), [UDG](https://tyk.io/universal-data-graph/), [Streams](https://tyk.io/event-native-apim/) | Discovery, graph-aware dan event mediation berbeda dari HTTP/stream forwarding |
| [Apigee overview](https://docs.cloud.google.com/apigee/docs/api-platform/get-started/what-apigee), [policies](https://docs.cloud.google.com/apigee/docs/api-platform/reference/policies/reference-overview-policy) | Enterprise proxy/policy flows; standard/extensible/environment entitlements |
| [Apigee analytics](https://docs.cloud.google.com/apigee/docs/api-platform/analytics/analytics-services-overview), [monetization](https://docs.cloud.google.com/apigee/docs/api-platform/monetization/overview), [hybrid](https://docs.cloud.google.com/apigee/docs/hybrid/v1.17/what-is-hybrid) | Product/app visibility, commercial capabilities dan customer runtime/Google-managed control boundary |
| [Traefik product](https://traefik.io/traefik), [feature matrix](https://doc.traefik.io/traefik/features/) | Proxy OSS vs Hub API Gateway/APIM; native/commercial distinction |
| [Providers](https://doc.traefik.io/traefik/reference/install-configuration/providers/overview/), [Docker](https://doc.traefik.io/traefik/reference/install-configuration/providers/docker/) | Watch/labels/source namespaces dan provider scope/security |
| [EntryPoints](https://doc.traefik.io/traefik/reference/install-configuration/entrypoints/), [services](https://doc.traefik.io/traefik/reference/routing-configuration/http/load-balancing/service/), [transport](https://doc.traefik.io/traefik/reference/routing-configuration/http/load-balancing/serverstransport/) | Listener/trusted proxy, balancing-vs-composition, bounded mirrors, upstream identity |
| [Middleware](https://doc.traefik.io/traefik/reference/routing-configuration/http/middlewares/overview/), [ForwardAuth](https://doc.traefik.io/traefik/reference/routing-configuration/http/middlewares/forwardauth/), [retry](https://doc.traefik.io/traefik/reference/routing-configuration/http/middlewares/retry/) | Chain/auth/retry inspiration, bukan menyalin unsafe/unbounded defaults |
| [ACME](https://doc.traefik.io/traefik/reference/install-configuration/tls/certificate-resolvers/acme/), [SPIFFE](https://doc.traefik.io/traefik/reference/install-configuration/tls/spiffe/), [cert-manager ingress](https://cert-manager.io/docs/usage/ingress/) | Automation/resolver profiles dan coordination; external issuer sebagai default K8s awal |
| [Traefik Ingress](https://doc.traefik.io/traefik/reference/install-configuration/providers/kubernetes/kubernetes-ingress/), [Gateway API](https://doc.traefik.io/traefik/reference/install-configuration/providers/kubernetes/kubernetes-gateway/), [Kubernetes Ingress](https://kubernetes.io/docs/concepts/services-networking/ingress/) | Class/path/annotation/namespace/status berbeda dari Gateway API attachment/conformance |
| [gRPC-Web](https://doc.traefik.io/traefik/reference/routing-configuration/http/middlewares/grpcweb/), [dashboard](https://doc.traefik.io/traefik/reference/install-configuration/api-dashboard/), [HTTP3 RFC](https://www.rfc-editor.org/rfc/rfc9114.html) | Browser bridge, protected diagnostic surface dan protocol-specific gates |
| [ACME RFC 8555](https://www.rfc-editor.org/rfc/rfc8555.html), [Pingora pinned manifest](https://raw.githubusercontent.com/cloudflare/pingora/0.9.1/pingora/Cargo.toml) | Domain validation/cert lifecycle dan single TLS backend invariant; manifest bukan bukti QUIC implementation |
| [Kong repo license](https://raw.githubusercontent.com/Kong/kong/master/LICENSE), [Traefik repo license](https://raw.githubusercontent.com/traefik/traefik/master/LICENSE.md) | Identifikasi license repo yang ditinjau, bukan legal opinion atau grant semua enterprise component |

Tyk 5.4 rate/5.5 rich-plugin docs dalam review adalah background versioned, bukan current-default guarantee. ZAAF design/limits/priorities/menu dan provider safety adalah keputusan orisinal project. Tidak ada source/schema/plugin vendor yang disalin, public CA issuance atau credential produksi yang dipakai selama review.
