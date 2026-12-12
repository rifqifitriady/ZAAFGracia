# Menu Reverse Proxy & Ingress Controller

Versi 0.4, 12 Desember 2026. Nama kelompok menu diminta pengguna dan ditulis persis **Reverse Proxy & Ingress Controller**. Dokumen ini menetapkan struktur/alur untuk R8/U1–U4; frontend interaktif belum diimplementasikan. Palette/font tetap pada [design system](DESIGN_SYSTEM.md), tanpa mengganti identitas ungu/DT Flow.

## 1. Struktur navigasi

```text
ZAAF Gracia
├── Overview
├── API Routes
├── Upstreams
├── Policies
├── Plugins
├── Reverse Proxy & Ingress Controller
│   ├── Overview
│   ├── EntryPoints & Listeners
│   ├── HTTP Routers
│   ├── TCP & UDP Routers
│   ├── Services & Load Balancing
│   ├── Middlewares
│   ├── TLS & Certificates
│   ├── Service Discovery & Providers
│   ├── Kubernetes Ingress
│   ├── Gateway API
│   ├── Traffic Policies
│   └── Diagnostics & Topology
├── Gateways
├── Configuration
├── Activity
└── Settings
```

Environment/deployment selector tetap scoped global context. Grup dapat dilipat dengan label dua baris agar terbaca di sidebar 224–240px; jangan mengecilkan font untuk memaksa satu baris. Active child terlihat, parent menampilkan expanded/selected semantics yang benar; mobile drawer memakai focus management. Preview capability boleh diberi label planned, tanpa fake health atau tombol apply sukses.

## 2. Submenu, pekerjaan dan batas

| Submenu | Isi dan tindakan | Requirement / gate |
|---|---|---|
| Overview | EntryPoint/router/service/provider counts dari config, connection/source freshness, needs attention | FR-58/81; fixture counts ketika preview, telemetry ketika terhubung |
| EntryPoints & Listeners | Bind/protocol/trusted proxies/limits/TLS defaults; restart-required vs dynamic | FR-59; R1/R4, no unsafe public admin bind |
| HTTP Routers | Host/path/header/query/method/priority/chain/target, explain effective match | FR-60/70; sama canonical resource/editor dengan API Routes |
| TCP & UDP Routers | TCP/SNI/termination/pass-through/UDP target/limits dan protocol applicability | FR-76/77; disabled/unsupported sebelum R6 |
| Services & Load Balancing | Endpoint/pool/transport/health/weighted/hash/sticky graphs | FR-67/68/75; sama backend IDs dengan Upstreams |
| Middlewares | Versioned chain, order/phase/protocol, required/security vs enrichment | FR-70/71/72/83; cannot remove mandatory policy |
| TLS & Certificates | References/issuer/challenge/renewal/expiry/transport identity, safe certificate metadata | FR-73/74/75; key/CA/DNS credentials tidak ditampilkan |
| Service Discovery & Providers | Scope/source owner/adapter permission/watch/last sync/lease/error/exposure filters | FR-61/62/63/66; no raw daemon socket/control credential |
| Kubernetes Ingress | IngressClass/Ingress/Service/EndpointSlice/TLS Secret provenance, status and invalid annotations | FR-64/82/85; K8s-owned read-only, link source workflow |
| Gateway API | Class/Gateway/HTTPRoute/GRPCRoute dan tested L4/extensions, attachment/grants/conditions/profile | FR-20–24/65/85; report channel/Core/Extended explicitly |
| Traffic Policies | Service-canary/shadow/failover/retry/limits profiles, mirror redaction and attempt budget | FR-69/80 plus FR-07/36/43–45; feature flags, no unsafe replay |
| Diagnostics & Topology | Source→listener→router→chain→service/endpoint→TLS graph, explain, desired/active/errors, static lint/diff/import impact | FR-81/82/84; RBAC/redacted/static vs active probe separated |

## 3. Single resource model dan actions

API Routes ↔ HTTP Routers serta Upstreams ↔ Services adalah dua context views atas canonical resource, bukan database/CRUD kedua. Deep link menyertakan environment/deployment context dan stable ID; ETag/validation hash berasal sumber yang sama. Write source ditentukan owner, bukan menu tempat pengguna membuka editor. Satu aksi draft/validate/diff/apply/ACK workflow tetap mengikuti [UI/UX utama](WEB_CONSOLE_DESIGN.md).

File/managed-owned resource dapat diedit bila role/capability mengizinkan; label/K8s/discovery-owned resource menampilkan provenance dan change workflow. Provider endpoint-only tidak menyediakan editor route-auth. K8s remote-state tidak ditimpa CP. Import eksternal menghasilkan draft dan unsupported coverage report, bukan tombol instant migration.

## 4. Required states dan acceptance UX

Loading, empty, configuration-example, disconnected, pending, last-good-active/update-rejected, stale provider, permission-denied, read-only, unsupported protocol/feature, invalid binding, restart-required, cert renewing/failed/expired, partial activation dan active merupakan state berbeda. Teks/focus/status tidak hanya warna; no-data bukan zero traffic.

Form menjelaskan incompatibility, misalnya “HTTP JWT policy cannot inspect TLS passthrough traffic” atau “TCPRoute is unavailable in this runtime profile”. Tidak menampilkan raw key/token/body atau detail credential provider pada tooltip/export. Provider errors memuat safe code/field/source ID dan perbaikan, tanpa endpoint credential leakage.

Acceptance R8/NFR-11/20/21: exact group+12 children, shared canonical IDs across views, scoped navigation/RBAC, source-owned read-only, same-revision explain/diff, keyboard/screen reader/reflow/DT Flow actual+fallback, stale/error/unsupported/partial states dan no fake apply/cert issuance. Konsep raster sebelumnya bukan bukti semua acceptance ini sudah berjalan.

[PRD](../PRD.md) · [Workstream architecture](../REVERSE_PROXY_INGRESS.md) · [Roadmap](../IMPLEMENTATION_PLAN.md) · [Acceptance matrix](../ACCEPTANCE_MATRIX.md)
