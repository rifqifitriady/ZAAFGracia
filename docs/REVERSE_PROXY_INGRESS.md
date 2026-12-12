# Reverse Proxy & Ingress Controller — spesifikasi workstream

Versi 0.4, 12 Desember 2026. **Requested product group**, bukan aplikasi/runtime yang sudah tersedia. PRD FR-58–85/NFR-17–21 dan task R1–R8 menambahkan profil reverse proxy/discovery/ingress di atas core ZAAF Gracia. Analisis pembanding: [review empat vendor](research/GATEWAY_VENDOR_REVIEW_2026-12-12.md). Exact navigation ada pada [menu specification](ui/REVERSE_PROXY_INGRESS_MENU.md).

## 1. Batas produk dan model yang dipakai ulang

API gateway adalah reverse proxy yang menambahkan pengelolaan API/policy/consumer. Ingress controller adalah control adapter resource Kubernetes, sedangkan Gateway API adalah model resource/permission/status yang berbeda. ZAAF tidak membutuhkan proxy kedua untuk menu baru. Listener/route/upstream/policy/snapshot yang sama ditampilkan dalam task-oriented views berbeda; static compiler Rust tetap authority dan data plane HTTP tetap Pingora yang dipin.

| Konsep UI | Model target | Existing/future |
|---|---|---|
| EntryPoint | Listener + protocol/trust/bootstrap metadata | Existing native listener; richer profiles R1 |
| HTTP Router | Compiled route + source-qualified identity + bindings | Existing matcher; extensions R1/R4 |
| Service / Endpoint | Backend pool + service graph/transport reference | Existing pool target; advanced R4 |
| Middleware | Typed native policy/transform/bounded plugin chain | Existing policy/plugin contracts; chain R4 |
| TLS / Transport | Server cert/issuer + upstream trust/identity/pool policy | Manual TLS target; resolver R5 |
| Provider | Source adapter + scope/epoch/version/lease | File input existing; watched discovery R1/R2/R3 |
| Ingress / Gateway API | Kubernetes source object+attachment+conditions | Gateway plan K1–K4; Ingress R3 distinct |

Native route ID `echo-route` tetap valid dan tidak diganti diam-diam. Global console identity menggunakan `(environment, deployment_set, source, resource_uid/native_id)`; log labels tetap bounded route ID+set, bukan seluruh raw metadata. Resource yang sama pada API Routes dan HTTP Routers membuka canonical detail/editor yang sama; breadcrumb dapat berbeda tetapi write/ETag/source owner satu.

## 2. Profil dan capability gates

| Profil | Task | Cakupan / gate |
|---|---|---|
| Baseline M1 | V2–V8 | HTTP1/2, manual TLS, configured routing/LB/native policy/Lua/reload/telemetry; bukan seluruh Traefik |
| RP-L7 foundation | R1/R4/R5/R8 | Listener/trust, file watch, typed routers/services/chains, cert profile, diagnostics/menu |
| Container discovery | R2 | Docker/Swarm opt-in; provider-specific scopes/permission/event tests |
| Kubernetes ingress | R3 + K1–K3 | IngressClass/Ingress/Service/EndpointSlice/Secret/status; K4 untuk Gateway conformance claim |
| Advanced providers | R2/R3 | HTTP/Consul/Nomad/ECS/KV/Knative per adapter ledger; tidak dirilis semua sekaligus |
| Advanced traffic | R4 + E1/E3/E8 sesuai fitur | Weighted/hash/sticky/canary/shadow/failover, safe retry/auth/transport/compression |
| L4 | R6 | TCP/pass-through/termination/UDP terpisah; transport feasibility dan protocol security gates |
| QUIC / browser gRPC | R7 | HTTP3 atau separate edge adapter, generated gRPC-Web clients; TLS/dependency/interop gates |

Capability registry memiliki name/version/protocol/source/edition-reference/release-profile/status/evidence serta unsupported reason. Reference edition adalah metadata kajian, bukan enforcement lisensi vendor di produk ZAAF. Unsupported field/binding ditolak, bukan ignored. Dukungan provider tidak otomatis berarti seluruh middleware/protocol didukung provider itu. Kubernetes Standard/Core, Extended dan Experimental/channel claims mempunyai ledger/test terpisah.

## 3. Authority dan provider composition

Satu deployment set tetap dimiliki file, managed CP atau Kubernetes. Owner dapat mendeklarasikan **provider bundle** dengan child adapter scope: route-authoritative, endpoint-only, certificate-only atau read-only metadata. Adapter bukan writer independen. Contoh: CP dapat mengizinkan Docker discovery hanya mengisi endpoint service tertentu; label tidak boleh menghapus JWT atau mengubah listener/admin bind. K8s source tidak menerima managed CP direct publish hanya karena UI baru.

| Invariant | Perilaku |
|---|---|
| Source identity | Stable provider ID, namespace/UID, revision/epoch dan bounded provenance |
| Collision | Dua authoritative object dengan identity/host/listener conflict ditolak/diagnostic sesuai grammar; tidak ada last writer wins |
| Cross-provider reference | Default deny sampai owner mendelegasikan scope eksplisit; namespace dan source bukan hal yang sama |
| Mandatory policy | Security constraints operator tetap berlaku; child label/annotation/plugin tidak mengurangi required auth/quota/WAF |
| Resync/freshness | Bounded queue, coalescing, event version checks dan periodic authoritative full resync; remote lease expiry membatasi stale exposure |
| Networking | Provider endpoint fixed/allowlisted, TLS/credential scope, resolved-IP/egress policy; tidak fetch URL dari client |

File watch awal memakai native JSON yang sama dengan compiler; YAML/TOML vendor diperlakukan sebagai import subset R3/R8, bukan janji parser native langsung. Partial write/invalid root file menghasilkan apply error dan safe last-good. Delete object di konfigurasi valid berarti revoke; root file hilang bukan otomatis konfigurasi kosong. Revoked certificate/permission/remote endpoint adalah security dependency event dan diproses dengan aturan di bawah.

## 4. Pipeline dan revocation safety

```mermaid
flowchart LR
  Owner[Owner config + provider scopes] --> Adapter[Scoped source adapters]
  Adapter --> Event[Bounded typed events / full resync]
  Event --> Compiler[Native model + compiler Rust]
  Compiler --> Prepare[Prepare + capability/trust validation]
  Prepare --> Active[Atomic snapshot per node]
  Event --> Deny[Monotonic security dependency revocations]
  Active --> DP[Protocol adapter + request/connection context]
  Deny --> DP
  DP --> Service[Eligible service/endpoints]
  Active --> UI[Shared API and Reverse Proxy views]
```

Normal invalid update tidak diaktifkan. Namun observasi revoke/delete security-critical resource tidak boleh tersandera invalid object lain dan mempertahankan izin lama. Target desain: restrictive denial registry keyed source UID+security epoch yang hanya bisa **mengurangi izin**, diperiksa sebelum membuka upstream/connection; health/discovery registry tetap terpisah dari immutable route/policy snapshot. Fresh valid higher-version activation yang berwenang dapat merekonsiliasi denial; old snapshot/late event tidak menghapus revoke baru. Ini delta arsitektur yang wajib diuji R1/R3, bukan fitur registry yang telah dibuat.

Satu request tetap pin route/policy snapshot yang sama; denial overlay bukan kesempatan mengganti policy diam-diam menjadi lebih permisif. Active streams mengikuti explicit security drain/freshness contract; tidak menjanjikan revocation seketika saat partition. Remote lease usulan60s/renew20s hanya dari source sehat/reconciled, bukan heartbeat DP kosong; local file tidak diperlakukan sebagai remote lease. NFR-17 mengukur sejak event diterima pada lab sehat.

## 5. L7 routing, middleware dan traffic graph

HTTP grammar typed dengan regex/boolean complexity caps, no arbitrary script. Native priority/tie-break ditentukan compiler; Ingress/Gateway precedence mengikuti spec masing-masing. Original/effective URI dan auth resource bindings konsisten setelah rewrite; same-intent fixtures dan explain menampakkan alasan prioritas berbeda bila standard adapter mensyaratkannya.

Service graph acyclic dan bounded. Balancing antar-endpoint berbeda dari komposisi antar-service; weighted canary request split berbeda dari canary snapshot/node rollout E7. Sticky token scoped/signed/opaque tidak menjadi backend URL. Health fallback hanya memilih target eligible dan tidak mengubah authorization. Shadow default bodyless+credential redacted+safe methods, bounded sampling/queue/fan-out dan dedicated target allowlist; side-effect mirror memerlukan profile baru. Primary failure tidak disembunyikan oleh sukses shadow; shadow drop tidak mengubah primary response. Quota/meter original hanya dihitung sesuai original admission; telemetry shadow diberi flag, bukan invoice request kedua otomatis.

Reusable middleware chain mengikat typed phase/order/protocol/version dan required policy. ForwardAuth target fixed dari owner, body default off, request/response headers allowlisted, trusted identity fields disanitasi, payload/deadline/queue bounded. Known deny dibedakan dari dependency unavailable; fail-closed tidak berarti mengungkap credential. Basic/Digest opt-in membutuhkan strong supported verifier/TLS/nonce/replay policy atau external trusted auth; mode lemah tidak menjadi default.

Compression/redirect/error middleware menjaga framing, Content-Length, conditional/bodyless response, Vary/ETag dan cache policy. No-transform/unsupported streaming dan sensitive response profiles tidak ditransform otomatis. Buffering memakai byte/CPU/output budget dan cancellation, bukan full-body unlimited. Error template opt-in tidak menimpa gRPC trailer/HTTP status dengan HTML secara global.

Initial retry hanya bodyless GET/HEAD sebelum committed, cap attempt+elapsed+backoff dan same original quota admission. Request prepared untuk forwarding tidak menjalankan ulang auth/plugin side effects per attempt. Timeout setelah write bisa berarti backend sudah menjalankan operasi, sehingga POST/PATCH/streams tidak diulang. M1 tetap retry off; tidak ada exactly-once claim.

## 6. TLS/certificates dan transport

Server TLS, upstream TLS dan client identity adalah trust planes berbeda. Transport profile menyimpan root CA/client cert/SNI/pool partition/timeouts/HTTP1/2/h2c; insecure verification bukan default. Peer/client data tidak menentukan credential atau endpoint arbitrary. Cert/identity rotation membuat pool reuse mematuhi security version, bukan meminjam koneksi tenant lain.

K8s awal external issuer/cert-manager watch Secret; standalone ACME single-authority dengan domain ownership dan fixed CA/provider credentials. HTTP-01/TLS-ALPN-01 challenge handler hanya untuk approved active order/domain/port; bukan public auth bypass umum. DNS-01 provider API credential scoped. No issuance on arbitrary SNI. State storage restricted/encrypted sesuai profile; node HA tidak berbagi mutable acme file sebagai koordinasi.

Multi-node issuance memakai leader fencing, committed cert/account state dan bounded remote-order reconciliation. CA operation tidak dijamin exactly-once pada failure; cegah conflicting state/order storm, bukan membuat klaim mustahil zero duplicate remote order. Renewal/expiry/good/revoked/unknown dan readiness/failure behaviors diuji. SPIFFE/Tailscale/OCSP adapters memakai allowlisted trust domain/daemon/CA endpoints; untrusted AIA/request tidak memicu SSRF. Unsupported profile tetap disabled.

## 7. L4, HTTP3 dan browser gRPC boundaries

| Profile | Yang dapat diperiksa | Yang tidak boleh diklaim |
|---|---|---|
| TCP TLS passthrough | Source network/trusted PROXY dan exposed SNI sesuai protocol | HTTP JWT/header/body inspection atau client TLS identity yang tidak diterminasi |
| TCP termination | Configured TLS identity + raw TCP limits | Arbitrary application protocol authorization/business validation |
| UDP | Fixed tuple/session/target, rate/datagram/resource constraints | Reliable delivery, HTTP auth, TCP drain semantics atau generic open relay |
| HTTP3 edge | H3/QUIC TLS/ALPN/stream mapping sesuai tested adapter | Native Pingora end-to-end h3 hanya dari keberhasilan HTTP2 |
| gRPC-Web | Browser framing/status/trailer/metadata/CORS untuk supported modes | Client/bidi streaming bila client profile belum mendukung/diuji |

HTTP3 berjalan di QUIC/UDP dengan TLS1.3; Alt-Svc adalah discovery mechanism, bukan syarat generic TCP connection di-upgrade menjadi QUIC. 0-RTT writes tidak diaktifkan otomatis. UDP listener collision dan anti-amplification/address validation/resource gate wajib. [HTTP3 RFC 9114](https://www.rfc-editor.org/rfc/rfc9114.html)

Pingora build dipin hanya boleh satu TLS backend. R6/R7 memilih dedicated Rust adapter/process bila diperlukan; boundary TLS/cert/identity/trusted forwarded metadata/telemetry dan deployment ops harus di-ADR-kan. Ini tidak menambah backend TLS kedua diam-diam ke binary HTTP yang sudah diuji. gRPC-Web text/binary parsing incremental dan bounded; original auth/resource/quota tetap berlaku, bukan shortcut browser ke upstream.

## 8. Diagnostics, delivery dan menu

Topology menampilkan desired/active/provenance/provider lease/last error tanpa raw secret/credential/client body. Static explain/dry-run memakai compiler saja; active probe adalah action terpisah dengan permissions/network budgets. Raw-config/debug endpoint memerlukan auth/RBAC dan redaction; tidak menyediakan insecure-dashboard flag sebagai default.

APIOps bundles mengikat hash/signature/version/schema/capability, lint/diff/dependency impact, target ETags dan approval. Resource K8s diinspeksi read-only, perubahan melalui manifest/source workflow. Migration hanya supported subset draft/report; Traefik/Ingress-NGINX snippets, plugin Go/WASM source dan template/shell tidak dieksekusi. Unsupported policy tidak dianggap hilang tanpa konsekuensi.

UI mempertahankan palette ungu/lavender dan DT Flow. Menu v0.4 adalah **spesifikasi**, bukan screenshot frontend baru; konsep routes v2 tetap referensi historis komposisi. Aksi runtime/cert/provider hanya ditampilkan beroperasi setelah capability tersedia. Lihat [menu UX](ui/REVERSE_PROXY_INGRESS_MENU.md), [roadmap](IMPLEMENTATION_PLAN.md), [acceptance](ACCEPTANCE_MATRIX.md).

Catatan capability catalog: Redis/KV sebagai provider konfigurasi bukan otomatis Redis cache, consumer quota atau authority keamanan. Setiap fungsi mempunyai scope/credentials/consistency dan gate terpisah; tidak menambah shared storage wajib ke standalone. Optional reusePort/systemd socket activation pada EntryPoint harus diprofilkan per OS dan diuji ownership/FD/lifecycle sebelum diklaim, bukan efek default mengaktifkan discovery.
