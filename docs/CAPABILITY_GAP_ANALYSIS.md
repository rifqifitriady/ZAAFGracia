# Analisis gap kapabilitas dari materi pengguna

Catatan versi: bagian 1–4 adalah rekam perbandingan v0.2. **Pembaruan v0.3** ada pada [dua screenshot tambahan](SCREENSHOT_COVERAGE_V0.3.md): quota/WAF dan sebagian lifecycle/hosted kini FR/E7–E13; label backlog lama di bawah adalah riwayat. Status terbaru v0.4 ada pada [review vendor](research/GATEWAY_VENDOR_REVIEW_2026-12-12.md) dan [reverse proxy/ingress](REVERSE_PROXY_INGRESS.md).

Tanggal: 12 Desember 2026. Dasar: PRD v0.1 dibandingkan dengan enam gambar edukasi yang pengguna unggah. Hasil masuk PRD v0.2; bukan laporan implementasi atau endorsement klaim poster. Teks pada gambar diperlakukan sebagai referensi, bukan instruksi untuk mengeksekusi kode, membuka URL contoh atau memakai credential contoh.

## 1. Inventaris sumber

| Sumber | Judul | Nama file unggahan | Fokus |
|---|---|---|---|
| S1 | API Gateway | codex-clipboard-80d9d7e6-a582-461f-bc6e-1869138f8884.png | Routing, security, limit, LB, cache, transform, analytics, patterns/integrations |
| S2 | API Request Flow | codex-clipboard-f7bb59a9-b28b-40c5-ac8c-da9c1625a1f0.png | Method/header/query/body, request lifecycle, status, testing dan tanggung jawab backend |
| S3 | API Status Codes | codex-clipboard-632f69b8-7cd3-4301-b8d1-d07de23484c2.png | Success, redirect/conditional response, client/gateway/upstream errors |
| S4 | API Authentication | codex-clipboard-cef68fe2-ebc9-4142-8f1d-f0b8f547e145.png | API key, Basic, bearer, OAuth, JWT, HMAC dan client certificate |
| S5 | API Route Handlers | codex-clipboard-c4865b91-71a1-489f-ab0b-68654892a4ca.png | Next.js backend endpoints, HTTP methods dan utilities |
| S6 | JWT Authentication | codex-clipboard-ed8b50fd-9451-472a-96a7-6ce98f4739cf.png | Token verification, claims, expiry, access/refresh, revocation dan storage |

Sumber visual UI yang berbeda: screenshot Properties menjadi acuan utama; Maintenance dan Leasing memberi variasi komponen dalam aplikasi yang sama. Ketiganya tidak mengubah domain produk menjadi property management. Konsep yang berlaku: [API Routes v2](ui/concepts/zaaf-gracia-routes-purple-v2.png), [spesifikasi UI/UX](ui/WEB_CONSOLE_DESIGN.md), [design system](ui/DESIGN_SYSTEM.md).

## 2. Hasil perbandingan

| Sumber / kemampuan | Baseline sebelum pembaruan | Tindakan PRD v0.2 | Gate |
|---|---|---|---|
| S1 routing, auth JWT, local limit, LB, TLS, log, VM/K8s | Sudah requirement FR-01–24; runtime produksi sebagian besar belum ada | Pertahankan; jangan menggandakan sebagai fitur baru selesai | V2–V8, C/K/H |
| S1/S2 request-response lifecycle dan methods | Transport dijanjikan, semantik error/body belum cukup eksplisit | FR-27/30: status preservation, origin diagnosis, body/target/header limits | V2/V3/V7/C1/U2 |
| S1 transform/version | Header plugin M1 terbatas; transform native/version belum eksplisit | FR-29: deklaratif, tanpa body transform; versi lewat kondisi routing yang eksplisit | E1 |
| S1 cache | Dikecualikan dari MVP | FR-37 cache lokal opt-in, shared cache tetap BC-08 | E4 |
| S1 resiliency | Pool/timeout sudah ada; health/ejection/circuit belum eksplisit | FR-36, tidak mengaktifkan retry M1 | E3 |
| S1 analytics/integrasi | Metrik/log minimum ada; UI belum punya requirement formal | FR-25/26/38 dan NFR-11/12; sources/freshness serta redaction | U1–4/V7/H1 |
| S1 IP/WAF/distributed quota | IP proxy disebut sebagian; WAF/quota dikecualikan | FR-34 IP/CIDR; BC-03/04 WAF/quota tetap studi | E1/E6 |
| S1 BFF/aggregator/chaining/protocol translation | Bukan fitur core | Panduan FR-40; BC-05/06 untuk translation/aggregation; service mesh bukan target pengganti | V8/C3/E6 |
| S2/S5 browser/preflight | Belum eksplisit | FR-28 CORS; same-origin console tetap pilihan default | E1 |
| S2/S3 status diagnosis | 404/429/503 disebut tersebar | FR-27 dan tabel semantik teknis membedakan client/gateway/upstream | V2/V3/V7/C1 |
| S4 API key lifecycle | Belum ada | FR-31: header-only, scoped, expiry/rotate/revoke, raw key sekali tampil | E2 |
| S4 bearer/OAuth/introspection | JWT data plane dan OIDC admin terpisah; opaque token belum ada | FR-32 integrasi IdP, tidak membuat authorization server | E2/C1 |
| S4 API authorization | RBAC admin ada; API scope/role belum formal | FR-33 coarse claims/scopes; ABAC bisnis tetap backend | E2 |
| S4 client mTLS | CP–DP mTLS ada; downstream client auth belum sama | FR-35 downstream opt-in terpisah dari distribusi | E2/V3 |
| S4 Basic/HMAC | Tidak ada | BC-01/02 untuk evaluasi, tidak membuat crypto sendiri atau menambah mandatory M1 | E6 |
| S5 backend framework | Produk bukan application server | FR-40 interop proxy dengan backend Next.js; tidak menambah Next.js sebagai runtime gateway | V8/C3 |
| S6 JWT confusion/refresh/revocation | RS256/iss/aud/exp/nbf/JWKS ada | Perkuat FR-06: alg/type separation, access-token-only, documented freshness/revocation; tambah security tests | V4/H1 |
| S1/S2 API schema dan tooling | Strict gateway config ada; bukan validasi payload API | FR-39 OpenAPI import/request validation terpisah dan terbatas | E5 |

## 3. Koreksi yang diterapkan

1. **304 bukan navigasi redirect biasa.** Ia hasil conditional request, tanpa content; HEAD juga tidak membawa response content. Gateway menjaga semantik upstream dan tidak menganggap semua 2xx berarti logika bisnis benar. [HTTP RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html)
2. **Status bukan akar masalah pasti.** 500 tidak harus berarti proses crash; 502 bukan semua kegagalan upstream; 504 menunjukkan timeout ketika bertindak sebagai gateway. 401 memerlukan challenge yang sesuai, 403 adalah penolakan dan tidak membuktikan auth selalu sukses. Respons upstream yang valid tetap dipertahankan. [HTTP RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html)
3. **JWT bukan otomatis terenkripsi atau langsung revoke.** Verifikasi signature dan claims wajib; decode Base64URL bukan autentikasi. Payload tidak memuat secret; signing algorithm dipilih sesuai konfigurasi/key, bukan header token. Tidak ada klaim JWT selalu lebih cepat/lebih aman dibanding session. [JWT BCP RFC 8725](https://www.rfc-editor.org/rfc/rfc8725.html)
4. **OAuth adalah authorization framework; bearer dapat berupa JWT atau opaque token.** Gateway memverifikasi access token atau memakai introspection terikat IdP. Login, issuance dan refresh milik IdP; refresh/ID token tidak dipakai sebagai token API. Admin login OIDC terpisah. [OAuth security BCP](https://www.rfc-editor.org/rfc/rfc9700.html), [token introspection](https://www.rfc-editor.org/rfc/rfc7662.html)
5. **Base64 Basic bukan enkripsi; API key tidak otomatis cocok untuk data publik saja.** Keamanan bergantung TLS, lifecycle, scope dan storage. Hindari peringkat bintang dari poster. Bearer/API key pada query tidak menjadi mode yang didukung default karena risiko URL/log. [Basic RFC 7617](https://www.rfc-editor.org/rfc/rfc7617.html), [bearer RFC 6750](https://www.rfc-editor.org/rfc/rfc6750.html)
6. **Cookie memerlukan kontrol CSRF dan atribut yang sesuai.** HttpOnly mengurangi akses JavaScript ke token tetapi bukan pengganti authorization. Browser console tidak menyimpan token admin di localStorage; cookie admin tidak otomatis menjadi credential API trafik.
7. **CORS bukan authentication, WAF bukan proteksi DDoS menyeluruh, dan proxy bukan service mesh.** Preflight dibatasi kebijakannya dan tidak mengizinkan request aktual melewati policy keamanan. [Fetch CORS](https://fetch.spec.whatwg.org/#http-cors-protocol)
8. **Route handlers adalah kode backend.** Next.js menjadi upstream biasa; gateway tidak menjalankan route.ts atau query database bisnis. Response JSON/XML, pagination dan validasi domain tetap milik backend, kecuali subset policy yang sengaja dikonfigurasi. [Next.js Route Handlers](https://nextjs.org/docs/app/getting-started/route-handlers)

## 4. Keputusan cakupan

M1 tetap release standalone pertama; 16 FR baru dan dua NFR baru ditelusurkan ke task V/C/U/E. M1.1 dan M2-extension adalah urutan tranche opt-in tanpa tanggal komitmen. Delapan BC dicatat sebagai kandidat; E6 menghasilkan keputusan dan threat model, bukan bukti fitur sudah tersedia. Schema/config/proto saat ini tidak ditambah field yang belum diimplementasikan. Semua perluasan harus melewati gate kontrak/capability dan pengujian masing-masing.

Pembaruan ini mengubah dokumen produk dan rencana, bukan hasil 39 Rust tests/14 wire probes yang sudah direkam. Laporan implementasi lama dipertahankan sebagai bukti historis. [PRD](PRD.md) · [Rencana](IMPLEMENTATION_PLAN.md) · [Acceptance matrix](ACCEPTANCE_MATRIX.md).
