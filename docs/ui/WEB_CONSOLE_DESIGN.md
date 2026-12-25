# ZAAF Gracia — rancangan web console

Tanggal: 12 Desember 2026. Status: **arah visual mengikuti referensi pengguna; konsep layar v2 tersedia**. Gambar adalah konsep visual, bukan screenshot aplikasi web yang sudah terhubung. Frontend browser dan API pengelolaannya belum diimplementasikan.

## 1. Keputusan produk

Nama produk yang diberikan pengguna adalah **ZAAF Gracia API Gateway**. Produk memiliki dua surface yang berbeda: data plane Rust untuk trafik API, dan web console untuk administrasi. Web console diakses dengan browser melalui HTTPS pada deployment produksi. Tidak diperlukan aplikasi desktop untuk menggunakan console.

Prioritas UI dibawa ke depan dari rencana sebelumnya. Hasil awal yang direkomendasikan adalah prototype interaktif untuk menguji pengelolaan route, kemudian integrasi validasi Rust yang sudah tersedia. Pengguna telah menentukan referensi dashboard ungu dan keluarga font DT. Tema ini menggantikan usulan harbor blue sebelumnya; pilihan visual tersebut tidak berarti integrasi backend telah selesai.

CLI `gatewayd check` dan `gatewayd explain` tetap tersedia bagi pengguna terminal, CI dan GitOps. Menambahkan UI tidak menjadikan browser atau Python prasyarat bagi gateway standalone yang dikelola melalui file.

## 2. Pengguna dan tindakan utama

Pengembang personal menerbitkan API kecil; operator VM memeriksa konfigurasi dan status; platform engineer mengelola route, policy, deployment serta revision; pengguna Kubernetes memeriksa konfigurasi yang bersumber dari resource cluster. Persona tersebut mengikuti PRD utama, bukan asumsi bahwa seluruh pengguna adalah administrator cluster.

Tindakan utama: membuat perubahan sebagai draft, memvalidasinya, memahami perubahan yang akan berlaku, lalu menerapkannya dengan hasil yang dapat diverifikasi. Console harus menjawab:

- Request akan cocok dengan route mana?
- Upstream dan policy apa yang dipakai?
- Perubahan ini masih draft atau sudah aktif?
- Gateway mana yang sudah menerima konfigurasi?
- Bila gagal, field atau node mana yang perlu diperbaiki?

## 3. Konsep visual v2 — referensi pengguna

![Konsep API Routes dengan arah ungu](concepts/zaaf-gracia-routes-purple-v2.png)

Acuan utama adalah screenshot **Properties** yang pengguna kirim dari [referensi Pinterest](https://co.pinterest.com/pin/1010424866464086285/). Screenshot **Maintenance** menguatkan pola tabel dan filter, sedangkan **Leasing** memperlihatkan variasi board dalam keluarga visual yang sama. Yang dianalisis adalah dashboard di dalam gambar, bukan antarmuka Pinterest.

Konsep ZAAF Gracia mempertahankan sidebar ungu gelap, workspace lavender sangat terang, kartu putih membulat, navigasi aktif berbentuk pill, ringkasan di atas, serta tabel dan inspector berdampingan. Konten, identitas, dan alurnya disesuaikan dengan pengelolaan API gateway. Foto properti, avatar, nama Atrium, teks bisnis, dan logo referensi tidak digunakan.

Data mengikuti contoh project: satu `echo-route`, hostname `api.localhost`, prefix `/api`, method GET/POST, upstream `echo`, endpoint `127.0.0.1:9000`, satu local rate limit 100 request/detik dengan burst 200, dan nol plugin. Panel Explain menunjukkan hasil ilustratif untuk `GET /api/orders`; ini bukan bukti eksekusi dari gambar. Status **configuration example**, **draft**, dan **not connected** terlihat jelas. Tidak ada metrik trafik, health, atau validasi yang direkayasa.

Konsep versi sebelumnya disimpan sebagai riwayat, bukan arah visual yang berlaku: [route v1](concepts/zaaf-gracia-routes-concept.png) dan [editor v1](concepts/zaaf-gracia-route-editor-concept.png). Editor pada implementasi berikutnya memakai tema ungu dan DT Flow yang sama dengan konsep v2.

## 4. Kajian referensi dan keputusan visual

### Struktur, permukaan, dan ritme

Referensi adalah **application dashboard** dengan navigasi vertikal tetap; tidak memiliki marketing hero atau footer promosi. Properties menjadi sumber struktur utama: sidebar sekitar seperenam lebar layar, header dengan pencarian dan aksi, empat kartu ringkasan, banner tindakan, lalu tabel utama dengan kolom insight di kanan. Main area memakai pembagian sekitar 2:1; pada ZAAF Gracia kolom kanan menjadi inspector route dan koneksi gateway.

Permukaan berwarna lavender terang, kartu putih, teks gelap dan aksen violet. Ungu mendominasi sidebar tetapi digunakan lebih terbatas pada workspace: selection, aksi utama, diagram dan banner. Garis pemisah tipis dan shadow lembut membangun kedalaman tanpa menumpuk panel transparan. Ritme referensi berkepadatan sedang: baris tabel rapat dengan pemisah halus, diimbangi padding kartu dan ruang antarbagian. Outline icon kecil menjadi pendamping label, bukan pengganti label.

Background gradasi pastel di luar bingkai pada screenshot adalah presentasi gambar. Aplikasi browser menggunakan viewport penuh tanpa bingkai promosi tersebut. Banner gradasi dipakai untuk kebutuhan tindakan konfigurasi; tidak menjadi dekorasi di setiap kartu.

### Palet yang dipilih untuk ZAAF Gracia

Nilai berikut merupakan **keputusan desain baru yang mendekati referensi secara visual**, bukan nilai CSS yang diekstrak dari screenshot:

> Tabel ini adalah palet awal v0.2. Palet yang berlaku sejak redesign Desember 2026 ada di [DESIGN_SYSTEM.md §2](DESIGN_SYSTEM.md) dan [REDESIGN_2026-12.md](REDESIGN_2026-12.md).

| Token | Nilai | Fungsi |
|---|---|---|
| canvas | `#F6F4FB` | Area kerja lavender sangat terang |
| surface | `#FFFFFF` | Kartu, tabel dan form |
| surface-subtle | `#F0EBF9` | Header tabel dan area sekunder |
| sidebar-top | `#35236B` | Navigasi atas |
| sidebar-bottom | `#24164F` | Navigasi bawah |
| primary | `#6941C6` | Aksi utama dan focus |
| primary-hover | `#5530AA` | Hover aksi utama |
| selection | `#EDE5FA` | Selection pada permukaan terang |
| sidebar-selection | `#5B438F` | Selection dengan teks putih pada sidebar |
| ink | `#201A32` | Teks utama |
| muted | `#655B78` | Teks sekunder |
| sidebar-muted | `#D2C8E8` | Label sekunder sidebar |
| border | `#E5DFEF` | Pemisah visual; bukan satu-satunya batas kontrol |
| control-border | `#9485AF` | Batas kontrol yang perlu dibedakan dari latar |
| success | `#176B4A` | Status sukses dengan label/icon |
| warning | `#805500` | Peringatan dengan label/icon |
| danger | `#B42336` | Error dengan label/icon |

Radius kartu 20–24 px; field dan tombol sekitar 10–12 px; badge dan filter berbentuk pill. Grid jarak 4/8/12/16/24/32 px. Sidebar target sekitar 224–240 px; padding workspace 24–32 px; tinggi baris tabel minimal 52 px. Nilai ini spesifikasi awal yang harus diuji pada browser dan font sebenarnya.

### Tipografi — DT Flow

Permintaan keluarga DT dipetakan ke **DT Flow** yang ditemukan di instalasi font lokal. File Regular, Medium, Semibold, dan Bold tersedia. DT Flow dipakai konsisten untuk heading, body, label, navigasi, angka dan tombol; pilihan IBM Plex Sans pada konsep lama sudah diganti.

| Peran | Font / bobot | Ukuran awal |
|---|---|---|
| Heading halaman | DT Flow Semibold / 600 | 28–32 px |
| Heading panel | DT Flow Semibold / 600 | 18–20 px |
| Nilai ringkasan | DT Flow Semibold / 600 | 30–32 px |
| Body dan form | DT Flow Regular / 400 | 14–16 px |
| Navigasi dan tombol | DT Flow Medium / 500 | 14 px |
| Penekanan singkat | DT Flow Bold / 700 | Sesuai konteks |
| Label sekunder | DT Flow Regular / 400 | 12–13 px |

Nilai path/hostname menggunakan DT Flow dengan copy control; editor konfigurasi mentah dapat memakai system monospace demi alignment. Angka tabel memakai tabular numerals bila didukung font. Body tidak memakai Hairline/Thin demi keterbacaan.

Nama font asli pada screenshot tidak dapat dipastikan hanya dari gambar. DT Flow adalah pilihan pengguna untuk ZAAF Gracia, bukan identifikasi font referensi. Konsep raster menggunakan rendering konsep sehingga bentuk hurufnya belum membuktikan DT Flow yang sesungguhnya. Implementasi browser harus memuat font sebenarnya, memeriksa computed font/loading dan fallback, lalu menguji ulang wrap serta alignment. Preview lokal dapat memakai font DT Flow yang terpasang; binary font tidak disalin ke repository open-source. Distribusi webfont ditentukan setelah hak penggunaan aset tersedia.

### Interaksi dan adaptasi domain

Motion dan perilaku hover tidak dapat dibaca dari screenshot statis. Rencana implementasi: transisi warna/opacity singkat 120–180 ms, focus terlihat dan reduced-motion; tidak ada animasi dekoratif saat menyimpan atau menerapkan konfigurasi.

- **Properties → API Routes:** daftar route menjadi pusat pekerjaan, dengan filter method/status dan inspector untuk match, upstream serta policy.
- **Maintenance → Configuration issues:** pola severity, status dan filter dipakai untuk error validasi; tidak menyiratkan monitoring insiden sudah tersedia.
- **Leasing → Revision workflow:** pola board dapat membantu view lanjutan Draft → Validated → Awaiting ACK → Active. Board bukan default route view dan baru digunakan ketika backend revision tersedia; drag-and-drop tidak boleh langsung menerapkan konfigurasi.
- **Summary cards:** pada mode disconnected menampilkan jumlah objek konfigurasi. Request rate, latency, error rate dan tren baru ditampilkan saat ada sumber telemetry, termasuk jendela waktu dan freshness.

Bahasa konsep adalah Inggris agar cocok untuk komunitas open-source global. Implementasi menyiapkan string untuk penerjemahan Indonesia. Signature produk tetap diagram request path yang terkait route terpilih. Status tidak hanya dibedakan lewat warna. Ukuran teks kecil dan kontras samar pada gambar referensi tidak diikuti secara harfiah.

## 5. Struktur navigasi

| Area | Isi | Tahap awal |
|---|---|---|
| Overview | Koneksi gateway, jumlah objek konfigurasi, kebutuhan tindakan | Ringkasan konfigurasi; metrik kosong sampai terhubung |
| API routes | Daftar, filter, detail, create/edit, explain | Prioritas pertama |
| Upstreams | Pool, endpoint, TLS dan load balancing | Prioritas pertama |
| Policies | JWT dan local rate limit, urutan evaluasi | Prioritas pertama pada level konfigurasi |
| Plugins | Bundle, capability, budget, binding dan versi | Menyusul setelah fondasi form |
| Reverse Proxy & Ingress Controller | EntryPoints, routers, services/middlewares, TLS, providers, Ingress/Gateway API, traffic dan topology | R8; shared resource model, capability-gated; [12 submenu](REVERSE_PROXY_INGRESS_MENU.md) |
| Gateways | Node, desired/active revision, koneksi dan staleness | Setelah API runtime/managed tersedia |
| Configuration | Draft, validasi, diff, publish dan rollback | Draft/validasi dahulu; publish bergantung pada runtime |
| Activity | Audit perubahan dan kejadian pengelolaan | Setelah backend audit tersedia |
| Settings | Identitas administrator, hak akses, sertifikat dan preferensi | Sesuai mode dan backend yang tersedia |

Konsep menampilkan peta produk penuh. Implementasi pertama hanya menampilkan navigasi yang telah memiliki alur nyata, atau menyatakan mode preview dengan jelas. Jangan menampilkan tombol yang terlihat berhasil mengelola layanan padahal hanya mengubah state contoh.

## 6. Alur UX dan state

1. Pengguna memilih workspace/deployment set dan melihat sumber konfigurasinya.
2. Membuka route atau membuat route baru.
3. Memilih listener, hostname/path/method, upstream dan policy.
4. Menyimpan draft; ini tidak mengubah trafik aktif.
5. Menjalankan validasi; error Rust dipetakan ke field melalui JSON pointer.
6. Memeriksa diff terhadap konfigurasi yang menjadi basis perubahan.
7. Menerapkan perubahan hanya jika backend pengelolaan sudah mendukungnya dan pengguna berhak publish.
8. Melihat ACK, NACK atau node yang belum menerima konfigurasi. Toast permintaan terkirim tidak disamakan dengan konfigurasi aktif.

State wajib: loading, kosong, data contoh, disconnected, draft belum validasi, validasi gagal, validasi lulus, konflik revision, apply sedang berjalan, apply parsial, aktif, stale, read-only, permission denied, dan unsaved changes.

Read-only Kubernetes adalah perilaku penting: route yang sumber kebenarannya berada pada resource Kubernetes tidak ditimpa melalui form Admin API. UI menampilkan provenance dan mengarahkan ke manifest/alur GitOps yang relevan. Integrasi repository tidak dianggap sudah tersedia.

Contoh copy:

- Empty routes: “Create your first route to connect requests to an upstream.”
- Disconnected: “No gateway is connected. Configuration changes are not live.”
- Validation error: “This route refers to an upstream that does not exist.”
- Publish pending: “Configuration sent. Waiting for gateway confirmation.”
- Partial apply: “Some gateways are still using the previous revision.”

## 7. Arsitektur browser dan backend

```mermaid
flowchart TB
  Browser[Browser: ZAAF Gracia web console]
  API[Python management API]
  CLI[Rust gatewayd check / explain]
  Distribution[Snapshot distribution]
  DP[Rust / Pingora data plane]
  Backend[Backend APIs]
  Browser -->|HTTPS, same origin, JSON| API
  API -->|Bounded process invocation| CLI
  API -.->|Managed phase| Distribution
  Distribution -.->|mTLS / gRPC| DP
  DP --> Backend
```

**Frontend yang direkomendasikan:** React + TypeScript + Vite sebagai SPA aplikasi administrasi; SEO/SSR bukan kebutuhan utama surface ini. Routing, data fetching, forms dan state harus tetap dipilih secara eksplisit. [React build tools](https://react.dev/learn/build-a-react-app-from-scratch), [Vite guide](https://vite.dev/guide/)

| Pendekatan | Kelebihan untuk produk ini | Konsekuensi |
|---|---|---|
| React + TypeScript + Python API | Batas frontend/backend jelas; cocok untuk editor, diff dan state pengelolaan yang berkembang | Menambahkan TypeScript dan build frontend ke Rust/Lua/Python yang sudah direncanakan |
| Python templates + HTMX | Lebih banyak rendering di Python; lebih sedikit kode frontend kustom pada form awal | Interaksi editor yang kompleks tetap memerlukan desain state dan JavaScript pendukung |

Saya merekomendasikan pendekatan pertama untuk console jangka panjang. Pendekatan kedua dapat dipilih bila mempertahankan jumlah bahasa/toolchain menjadi prioritas lebih tinggi. Dukungan templates FastAPI dan pola HTML-over-HTTP HTMX menjadi referensi alternatif ini. [FastAPI templates](https://fastapi.tiangolo.com/advanced/templates/), [HTMX documentation](https://htmx.org/docs/)

**Serving:** file frontend hasil build dapat disajikan bersama Python management API pada origin yang sama. FastAPI menyediakan mounting static files; fallback route SPA dan batas `/api` harus dirancang agar asset fallback tidak menutupi error API. [FastAPI static files](https://fastapi.tiangolo.com/tutorial/static-files/)

Browser memakai HTTPS/REST JSON. SSE dapat ditambahkan untuk progress/node status ketika sumber event tersedia. Browser tidak perlu berbicara gRPC native langsung ke data plane. Jalur distribusi internal dan listener trafik API tetap terpisah dari UI.

**Tahap local console VM:** UI dan adapter Python bersifat opsional. Draft dapat disimpan lokal tanpa PostgreSQL. Untuk memakai CLI yang ada sekarang, adapter menulis konfigurasi kandidat ke file temporer privat, memanggil `gatewayd check/explain` dengan array argumen, batas ukuran dan timeout, membaca JSON, lalu membersihkan file. Tidak membentuk shell command dari input. Helper stdin terpisah dapat ditambahkan kemudian; API itu belum dianggap tersedia.

Validasi frontend membantu pengguna, tetapi compiler Rust tetap menjadi pemeriksa semantik otoritatif. `check` sekarang hanya validasi statis; isi key/certificate, loading plugin, konektivitas IdP dan binding listener belum diperiksa pada tahap V1.

## 8. Kontrak API UI yang direncanakan

Kontrak ini usulan, belum endpoint yang tersedia:

| Method / endpoint | Hasil |
|---|---|
| GET /api/console/context | Mode, source owner, capabilities dan koneksi backend |
| GET /api/console/draft | Draft native config beserta version token |
| PUT /api/console/draft | Simpan draft dengan ETag/If-Match; precondition gagal 412, konflik domain 409 |
| POST /api/console/validate | Compiler result, daftar error code/pointer/message |
| POST /api/console/explain | Match/action statis untuk metadata request |
| GET /api/console/diff | Perubahan terstruktur terhadap basis yang diketahui |
| POST /api/console/apply | Hanya tersedia setelah mekanisme apply runtime diimplementasikan |

Routes, upstreams dan policy pada UI awal adalah view atas **satu dokumen konfigurasi berversi**. Ini menghindari desain CRUD terpisah yang menghasilkan referensi setengah tersimpan. Pada mode managed, endpoint draft/revision yang telah dirancang sebelumnya dapat dipakai melalui adapter yang konsisten; tidak membuat dua sumber kebenaran.

Catatan (U3-managed): adapter managed berada pada level TypeScript `ConsoleApi`, bukan pada HTTP. Permukaan HTTP managed adalah `/api/managed/*` (allow-list ke control plane `/api/v1`) dan `/api/auth/*`, `/auth/*` pada `zaaf-console-managed`; `/api/console/*` di atas tetap kontrak mode lokal. Lihat `docs/design/specs/2026-12-16-console-u3-managed-design.md`. Operasi rollout (halt, force promote, kebijakan rollout, Skip canary), rollback ke revisi yang dipublikasikan, dan step-up lewat identity provider berada di mode managed saja; mode lokal tidak punya rollout (rollback di mode lokal adalah pemulihan konfigurasi yang pernah diterapkan, dan re-autentikasi kata sandinya berbeda dari step-up).

## 9. Akses dan keamanan pengelolaan

Preview UI tidak memerlukan koneksi produksi dan tidak menyimpan secret sungguhan. Local console bind loopback secara default. Deployment yang dapat diakses jaringan membutuhkan HTTPS, autentikasi administrator, role, audit dan perlindungan request perubahan.

Session browser memakai cookie yang sesuai: Secure pada HTTPS, HttpOnly dan SameSite, dengan perlindungan CSRF untuk aksi perubahan; token administrator tidak disimpan di localStorage. Kebijakan cookie tidak menggantikan authorization backend. [MDN secure cookie configuration](https://developer.mozilla.org/en-US/docs/Web/Security/Practical_implementation_guides/Cookies)

Field secret menampilkan referensi/metadata, bukan private key. Mode sample tidak membuat contoh credential yang tampak sebagai secret operasional. Apply dan rollback memiliki kontrol hak akses, review perubahan, version precondition dan audit.

UI tidak memiliki endpoint “jalankan command” atau akses filesystem arbitrer. Plugin Lua ditampilkan sebagai capability/budget/configuration dan tidak dijalankan oleh browser. Import konfigurasi diperlakukan sebagai data, bukan HTML atau executable.

## 10. Responsif dan aksesibilitas

Desktop adalah surface utama untuk konfigurasi. Pada tablet, inspector menjadi panel di bawah daftar/form; sidebar dapat dilipat. Pada ponsel, daftar beralih menjadi ringkasan per route dan form satu kolom. Tidak mengandalkan tabel lebar yang memaksa seluruh halaman bergeser horizontal.

Target implementasi: keyboard navigation, focus yang terlihat, label form eksplisit, status yang tidak hanya bergantung pada warna, pengumuman hasil validasi untuk pembaca layar, reduced-motion dan kontras yang diuji pada komponen nyata. Konsep raster ini belum membuktikan kepatuhan aksesibilitas atau perilaku responsif.

## 11. Tahapan UI dan penerimaan

| Task UI | Hasil | Syarat selesai |
|---|---|---|
| U1 | App shell, daftar/detail route, editor, upstream/policy form dan preview mode | Browser dapat digunakan; semua aksi preview punya feedback yang jujur; state dan responsive diuji |
| U2 | Adapter local console dan validasi/explain Rust | Error field dipetakan, file/process dibatasi, tidak ada validasi semantik palsu dari browser |
| U3 | Diff dan apply status | Bergantung pada V6 atau managed C1–C3; perubahan baru dianggap aktif sesudah konfirmasi runtime |
| U4 | Managed/Kubernetes operational views | Source ownership, RBAC, audit, ACK/NACK dan stale state sesuai backend nyata |

Arah visual telah ditetapkan pengguna melalui screenshot dan permintaan font DT. Konsep v2 menjadi acuan U1 → U2; aplikasi browser interaktif dan integrasi backend tetap pekerjaan implementasi berikutnya. Tidak memulai U3 dengan tombol publish palsu sementara gateway produksi belum memiliki mekanisme apply.

## 12. Catatan konsep dan batas bukti

Konsep v2 memakai screenshot Properties sebagai referensi visual. Catatan hasil berada di [catatan konsep v2](concepts/zaaf-gracia-routes-purple-v2.md). Gambar tersimpan di project; tidak bergantung pada lokasi sementara sumber gambar.

Konsep adalah acuan komposisi dan warna, bukan bukti aksesibilitas, font DT Flow aktual, perilaku responsif atau backend yang bekerja. Implementasi harus menguji komponen dengan keyboard, contrast, reduced motion, font sebenarnya, lebar 1440/1024/768/390 px, serta state kosong/error/disconnected. Validate tidak menjadi syarat menyimpan draft invalid; Apply hanya tersedia setelah backend mendukungnya dan validasi sesuai konten yang akan diterapkan.

## 13. Hubungan dengan PRD v0.2

FR-25/26 dan NFR-11 menetapkan console, visual ungu/DT Flow serta aksesibilitas sebagai kebutuhan formal; task U1–U4 sekarang tercantum pada [rencana implementasi](../IMPLEMENTATION_PLAN.md). [Design system](DESIGN_SYSTEM.md) adalah acuan token dan komponen lintas layar. FR-27 memperjelas error origin dan status, FR-38 mengatur telemetry nyata dan safe correlation.

Form CORS/transform/IP (E1), credential/API key/introspection/client mTLS (E2), health/breaker (E3), cache (E4) dan OpenAPI import (E5) hanya muncul ketika capability backend tersedia. Sebelum itu boleh ditampilkan sebagai preview dengan keterangan eksplisit, tanpa tombol yang mengaku menerapkan policy. Import spec menghasilkan draft dan review diff, bukan auto-deploy. Raw API key kelak hanya terlihat pada creation flow dan tidak muncul kembali di tabel/inspector. Tidak ada token decoder yang menyatakan payload JWT sudah terverifikasi.

Filter status HTTP membedakan status upstream, rejection gateway dan gRPC status. Error validasi memberi field pointer, pesan aman dan jalan memperbaiki; stale revision menggunakan flow muat ulang/merge, bukan menimpa perubahan pengguna lain. Status sumber konfigurasi, koneksi runtime, validasi draft dan aktivasi revision merupakan dimensi terpisah, bukan satu badge hijau.

## 14. Environment, consumer plans dan Operations+ — PRD v0.3

UI E7 menambahkan environment selector scoped dengan source owner, stage/endpoint dan hak akses; pilihan environment administratif tidak berasal trafik client. Promotion view menampilkan artifact source, target mapping/diff, preflight/capability/secret metadata, approval hash dan expected revision, lalu canary/ACK/partial. Tidak menyalin secret/counter dari source atau menyamakan artifact yang dipromosikan dengan snapshot target yang sudah aktif. K8s source tetap read-only/change artifact, tanpa tombol publish CP ganda.

E8 menambahkan consumer/subscription/usage plan editor dan usage readout: stable consumer, route/method/environment entitlement, rate r, burst B, day/month quota UTC, reset time, scope local/cluster, enforcement mode dan as_of/freshness. Jangan menampilkan raw key/token atau menghitung invoice dari grafik sampled. Bedakan 429 rate/quota exhausted dari 503 authority unavailable; reset/override hanya dengan role/audit. Key rotation dan replica scaling tidak mengganti consumer.

E9 view menampilkan eligible/desired replica, readiness/bootstrap/lease, failure domain, drain, HPA min/max/metric freshness/capacity ceiling, quota/store health dan leader/epoch sesuai hak akses. Angka instance atau warna hijau saja tidak membuktikan HA. E10–E13 UI hanya tersedia untuk capability backend yang nyata; secret IAM/Cognito tidak ditampilkan mentah. [PRD](../PRD.md), [roadmap](../IMPLEMENTATION_PLAN.md), [coverage](../SCREENSHOT_COVERAGE_V0.3.md).

## 15. Kelompok menu Reverse Proxy & Ingress Controller — PRD v0.4

Kelompok baru diminta pengguna untuk memisahkan pekerjaan networking/ingress dari pekerjaan consumer/API management. [Menu specification](REVERSE_PROXY_INGRESS_MENU.md) menetapkan exact label dan 12 child views; [workstream](../REVERSE_PROXY_INGRESS.md) menjelaskan authority/protocol/source model. API Routes dan HTTP Routers memakai canonical route IDs/editor/ETag sama; Upstreams dan Services juga tidak membuat dua source of truth.

Sidebar dapat melipat group dan membungkus label parent dua baris, tanpa mengecilkan DT Flow di bawah skala body. View source/lease/capability/desired-active jelas, tidak menjanjikan telemetry atau HTTP auth pada encrypted TCP. File/managed draft bisa diedit sesuai role; Kubernetes/label/discovery source mengarah ke owner workflow. Konsep routes v2 tetap acuan komposisi warna, belum screenshot menu baru yang berjalan. R8/NFR-11/20/21 menguji UX nyata setelah implementasi.
