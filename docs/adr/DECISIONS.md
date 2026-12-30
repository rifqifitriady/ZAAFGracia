# Architecture Decision Records — baseline

Baseline 10 Desember 2026; diperbarui 14 Desember 2026. F0/F1/V1 telah diuji lokal. Keputusan runtime/managed/Kubernetes tetap rancangan untuk tahap berikutnya; tidak semua gate telah dijalankan.

## ADR-001 — data plane terpisah dari pengelolaan

**Context:** personal/VM membutuhkan instalasi sederhana; perusahaan membutuhkan pengelolaan lintas node.

**Decision:** Rust/Pingora DP dapat berjalan sendiri. Python CP tidak berada pada jalur wajib request. Controller dan plugin Python merupakan proses terpisah.

**Alternatives:** seluruh sistem Rust mengurangi variasi runtime tetapi memperbesar kebutuhan kemampuan Rust; Python proxy utama mempercepat eksperimen namun menambah pekerjaan jalur data untuk target ini.

**Consequences:** tiga ekosistem dependency dan kontrak lintas bahasa harus dipelihara. **Revisit:** tim tidak mampu menjaga tiga ecosystem atau biaya integrasi melebihi manfaatnya.

## ADR-002 — Pingora dengan satu backend TLS

**Context:** gateway membutuhkan connection pool, streaming dan lifecycle proxy.

**Decision:** baseline evaluasi Pingora 0.9.0 dengan OpenSSL; pilih patch yang lolos pemeriksaan dependency pada F0. Satu backend TLS per build.

**Alternatives:** Hyper memberi kendali lebih rinci dengan lebih banyak pekerjaan proxy; mengganti fondasi sebelum spike menambah risiko tanpa bukti.

**Consequences:** native TLS dependency ikut menjadi bagian packaging dan patching. **Revisit:** F1 gagal memenuhi protokol/TLS wajib atau ada blocker keamanan yang tak dapat ditangani.

## ADR-003 — Lua terbatas dan plugin Python eksternal

**Context:** plugin perlu fleksibel tanpa membuat gateway menjadi arbitrary-code hosting platform.

**Decision:** M1 Lua 5.4 header-only pada bounded dedicated executor untuk administrator tepercaya. Python plugin M2 out-of-process, metadata-only default.

**Alternatives:** shared global Lua VM lebih sederhana tetapi menserialisasi request; embedded CPython memperbesar coupling; semua plugin eksternal menambah RPC untuk kasus ringan.

**Consequences:** native-call preemption bukan jaminan sandbox; kode tak tepercaya memerlukan desain isolasi baru. **Revisit:** kebutuhan public multi-tenant plugin atau workload CPU-heavy.

## ADR-004 — satu runtime IR dan kepemilikan konfigurasi

**Context:** file, Admin API dan Gateway API memiliki model pengguna berbeda.

**Decision:** adapter input berbeda menghasilkan runtime IR berversi yang sama, dengan validator/acceptance Rust sebagai batas akhir. Satu source owner per deployment set.

**Alternatives:** runtime berbeda per deployment mempermudah awal tetapi menciptakan divergence; dual-write K8s+DB menambah konflik sumber.

**Consequences:** serializer, capability dan source provenance harus diuji lintas bahasa. Sumber Kubernetes K1 mengirim dokumen native; lihat ADR-024. **Revisit:** kebutuhan federation yang memang memiliki conflict-resolution model eksplisit.

## ADR-005 — full snapshot dan monotonik generation

**Context:** distribusi perlu sederhana dan dapat dipulihkan setelah disconnect.

**Decision:** full snapshot, ACK after activation, generation monoton dan epoch fencing. Rollback membuat generation baru. Atomicity hanya per node.

**Alternatives:** delta update sejak awal menambah dependency/order/recovery complexity; global atomic commit mengurangi availability dan belum diperlukan.

**Consequences:** bandwidth/config prep berpotensi lebih besar; active generation node harus terlihat. **Revisit:** ukuran/frekuensi konfigurasi menjadi bottleneck terukur.

## ADR-006 — standalone tanpa storage eksternal wajib

**Context:** pengguna personal tidak semestinya memasang database untuk meneruskan satu API.

**Decision:** local rate limit dan file configuration pada M1; PostgreSQL hanya managed CP. Distributed quota bukan scope wajib MVP.

**Alternatives:** shared store sejak awal menyederhanakan counter global tetapi menambah dependensi untuk semua pengguna.

**Consequences:** local limit secara eksplisit per node. **Update v0.3:** strict consumer quota kini ADR-012/E8 sebagai komponen optional dengan store dan fail policy sendiri; M1 local tetap tanpa store wajib.

## ADR-007 — Kubernetes preview dengan DP pre-provisioned

**Context:** route semantics dan permission membutuhkan validasi sebelum membuat cloud provisioning layer.

**Decision:** M3 memakai DP Deployment/Service yang disiapkan operator, ClusterIP backend dan preview feature matrix. M4 melengkapi feature/provisioning yang diperlukan profil conformance.

**Alternatives:** provisioning semua cloud sejak awal meningkatkan scope; hanya menerima CRD tanpa status yang benar menyesatkan pengguna.

**Consequences:** preview tidak diklaim full conformant; headless/ExternalName belum didukung. **Revisit:** feedback operator atau tuntutan profil conformance yang dipilih.

## ADR-008 — native JSON lebih dahulu

**Context:** kontrak konfigurasi harus dapat diverifikasi lintas bahasa dan diubah secara terkontrol.

**Decision:** JSON + JSON Schema untuk native M1; Kubernetes tetap menggunakan resource API-nya. YAML convenience dapat ditambahkan kemudian melalui parser ketat dengan semantik JSON yang sama.

**Alternatives:** YAML sejak awal lebih familiar bagi operator tetapi menambah alias/duplicate-key/parser divergence yang perlu ditangani.

**Consequences:** contoh native kurang singkat tetapi validasi lebih langsung. **Revisit:** usability test menunjukkan format menjadi hambatan nyata.

## ADR-009 — browser console opsional, desain ungu dan DT Flow

**Context:** pengguna meminta ZAAF Gracia dapat dikelola melalui browser dan memilih referensi dashboard ungu serta keluarga font DT.

**Decision:** U1–U4 memakai [UI/UX](../ui/WEB_CONSOLE_DESIGN.md), [design system](../ui/DESIGN_SYSTEM.md) dan konsep v2. Target React/TypeScript/Vite dan Python API same-origin; adapter lokal U2 tidak memerlukan PostgreSQL. Compiler Rust tetap otoritatif; UI tidak wajib untuk mode file/CLI. DT Flow 400/500/600/700, dengan fallback usable; asset redistribusi belum dibundel.

**Alternatives:** templates Python/HTMX mengurangi toolchain frontend namun membutuhkan perancangan state editor/diff tersendiri; GUI setelah semua runtime selesai menunda pengujian UX. Referensi pengguna menggantikan tema harbor blue/IBM Plex lama.

**Consequences:** tambahan frontend toolchain, font loading, a11y dan browser tests. PNG konsep bukan bukti aplikasi/font aktual. K8s-owned resources read-only; active hanya sesudah ACK. **Revisit:** pengalaman pengguna menunjukkan editor/form terlalu kompleks atau build frontend sulit dipelihara.

## ADR-010 — perluasan PRD melalui tranche dan capability gate

**Context:** materi pengguna mengidentifikasi auth/security/cache/transform/analytics yang belum menjadi requirement eksplisit; memasukkan semuanya ke M1 memperluas risiko rilis pertama.

**Decision:** PRD v0.2 menambah FR-25–40/NFR-11–12, task U1–U4/E1–E6. M1.1 dan M2-extension adalah urutan opt-in tanpa tanggal; BC-01–08 tetap studi. Semua field baru memakai schema/IR/capability+tests; schema sekarang tetap strict. JWT/HTTP/auth dipadankan sumber primer, bukan mengikuti peringkat atau simplifikasi poster.

**Alternatives:** semua kemampuan mandatory M1 menunda manfaat standalone; mengabaikan semua poster membiarkan kebutuhan umum tidak tercatat.

**Consequences:** acceptance/roadmap lebih luas tetapi dapat ditelusuri, tanpa mengubah bukti F0/F1/V1 atau menyamakan studi E6 dengan shipping fitur. **Revisit:** hasil discovery, tim dan profil pengguna menuntut reprioritisasi; ubah PRD/task/matrix bersama.

## ADR-011 — environment promotion dengan artifact dan target ownership

**Decision:** E7/FR-41/42 memisahkan immutable release artifact dari rendered target snapshot. Target mapping/secret references, approval/hash, If-Match dan capability preflight mengikat promotion. Rollback generation baru; K8s melalui owner manifest/GitOps, bukan CP dual write. **Trade-off:** lebih banyak metadata dibanding copy config; mencegah cross-env secret/counter leaks dan approval drift. **Revisit:** kebutuhan lintas-region/global atomic rollout memerlukan protokol baru, bukan klaim implicit.

## ADR-012 — consumer quota authority opsional dengan strict profile

**Decision:** BC-04 dipromosikan ke E8/FR-43/44/45. Consumer ID stabil, quota group/UTC windows, admission ledger+atomic shared counters, dedicated optional service terpisah dari CP. Strict profile memerlukan verified durable/fenced store dan fail-closed pada uncertainty; async store bukan strict. Local M1 tetap tanpa store dan initial-B process restart bukan reset consumer period quota. **Trade-off:** shared authority menambah latency/availability dependency dan perlu benchmark; tidak menjanjikan exactly-once backend. **Alternatives:** local counters per pod lebih sederhana tetapi mengalikan quota; cached leases memberi throughput namun perlu kontrak overshoot terpisah. **Revisit:** evidence menunjukkan throughput butuh reservation/batching dengan accounting protocol yang diuji.

## ADR-013 — HA/autoscaling sebagai profil operasi dengan failure model

**Decision:** E9/FR-46–48 memisahkan DP HA, management/store authority dan horizontal scaling. LB/readiness/warm-up/drain, fencing, topology/HPA dan VM external scaler wajib diuji pada profil yang diklaim. Targets NFR-13/16 adalah lab, bukan SLA. **Trade-off:** replica count tidak cukup; deployment operator harus menyediakan headroom/LB/DB/secrets. **Revisit:** multi-region, active-active authority atau zero connection loss menjadi kebutuhan eksplisit.

## ADR-014 — integrasi AWS, SDK/security dan hosted sebagai capability terpisah

**Decision:** E10–E13/FR-49–57 menambah IAM-aware/Cognito/Lambda+SQS/CloudWatch, SDK export, WAF/JSON body dan hosted metering optional. Trusted IAM ingress tidak diklaim verifier native semua SigV4; backend SDK credentials scoped. BC-03 kini E12; lifecycle/hosted BC-07 kini E7/E13, portal tetap studi. **Trade-off:** supported subsets perlu live fixtures dan tooling lifecycle; M1/standalone tidak menerima dependensi cloud/billing. **Revisit:** feedback adopsi dan hasil security/interop gate.

## ADR-015 — owner-delegated providers dan restrictive revocation registry

**Context:** dynamic discovery menggabungkan event dari source berbeda, sementara whole-config rejection bisa menahan izin yang seharusnya dicabut. **Decision:** tetap satu owner per set; declared provider bundle mendelegasikan limited scope, qualified IDs dan collision rejection. Security-critical revoke dicatat monotonic restrictive dependency registry (deny-only) sebelum upstream, sampai higher valid authorized snapshot merekonsiliasi. **Consequences:** delta source/runtime state perlu R1/R3 tests, termasuk old-event/restart/lease fencing dan same-snapshot request semantics; tidak ada automatic last-writer-wins atau CP/K8s dual write. **Revisit:** federation yang memerlukan multi-writer conflict resolution merupakan desain terpisah.

## ADR-016 — protocol profiles dan single TLS backend tetap invariant

**Decision:** L4 TCP/UDP R6, QUIC/gRPC-Web R7 dan certificate automation R5 memiliki feasibility/security/resource gates. Pinned Pingora HTTP probes tidak membuktikan protocol baru. Bila diperlukan, dedicated Rust adapter/process ditentukan lewat ADR lanjutan dengan TLS/cert/identity/trusted-hop boundary, bukan memasang TLS backend kedua diam-diam. **Trade-off:** runtime/deployment bisa lebih kompleks; capability tidak dipublikasikan sebelum interop tests. Passthrough tidak memeriksa JWT/header/body HTTP; 0-RTT write replay tidak default.

## ADR-017 — satu model untuk API Management dan Reverse Proxy menu

**Decision:** exact group **Reverse Proxy & Ingress Controller** +12 child views adalah context UI atas canonical resources yang sama. Route/service IDs, ETags, validation/source ownership dan apply/ACK sama. **Consequences:** separate navigation bukan separate gateway/config database; source-owned resources read-only, protocol-incompatible policy binding ditolak; U/R8 browser evidence sebelum mengklaim menu aktif. **Revisit:** persona testing dapat menyederhanakan submenu tanpa mengubah authority.

## ADR-018 — adopsi capability dari vendor, bukan janji parity seluruh produk

**Decision:** review primary docs membedakan Kong OSS/Enterprise/Konnect, Tyk Gateway/platform components, Apigee/hybrid/entitlements, Traefik Proxy/Hub. R1–R8 mengadopsi networking/control patterns yang relevan; BC-09–14 menahan APIM/graph/events/AI/plugin ABI untuk discovery. Tidak menyalin source/vendor schema atau mewarisi performance/compliance claims. **Consequences:** edition/protocol/provider compatibility ledger dan pinned version evidence menjadi acceptance. M1 tidak dibebani seluruh feature catalog.

## ADR-019 — satu retry aman untuk koneksi pool yang basi

**Context:** sampai v0.1.0 semua retry mati: `error_while_proxy` memanggil `set_retry(false)` untuk setiap error. Koneksi keep-alive di pool yang ditutup upstream tepat saat dipakai ulang (keep-alive upstream lebih pendek dari `timeouts.idle_ms`) karenanya menjadi 502 `upstream_unavailable` (V8 soak, Concern 1). [IMPLEMENTATION_PLAN](../IMPLEMENTATION_PLAN.md) mensyaratkan ADR dan gate idempotency/replay untuk setiap perubahan retry.

**Decision:** keputusan owner 14 Desember 2026: satu retry, paling banyak sekali, hanya bila semua syarat ini terpenuhi: `GET`, `HEAD` atau `OPTIONS` yang sama sekali tidak menyatakan body (tanpa `Content-Length`, `Transfer-Encoding` maupun `Expect`); koneksi diambil dari pool (`client_reused`); Pingora 0.9.1 menandai error `ReusedOnly` dan konteksnya `bytes already read: 0` (HTTP/1.1) atau IO error sebelum HEADERS (HTTP/2), jadi belum ada satu byte pun response head; belum ada body byte yang dibaca; bukan stream/upgrade; total deadline belum habis. Retry memakai peer yang sama tanpa pick baru; policy, Lua dan rate limit tidak dijalankan ulang; satu baris access log (`retried: true`) dan `gatewayd_upstream_retries_total`. `ServerConf.max_retries = 2` sebagai fail-safe. `OPTIONS` ditambahkan pada profil FR-80 (bodyless GET/HEAD) karena juga safe method (RFC 9110 §9.2.1). Gate replay: E2E menghitung request yang diterima upstream (`POST`/`PUT`/`DELETE` tanpa body, body yang sudah terkirim, `Content-Length: 0`/`Expect`, head parsial lalu close, stream, koneksi baru) dan unit test yang menjalankan pembaca response head Pingora sendiri untuk mengunci teks errornya.

**Alternatives:** default Pingora (semua metode idempotent termasuk `PUT`/`DELETE`, dan head parsial ikut di-retry) melampaui profil FR-80 dan mengulang request yang mungkin sudah dijalankan; tetap tanpa retry membiarkan 502 pada race keep-alive yang umum; profil retry opt-in penuh (attempt/backoff/circuit) adalah scope R4.

**Consequences:** upstream yang membaca `GET`/`HEAD`/`OPTIONS` lalu menutup koneksi tanpa menjawab menerimanya dua kali; ini tidak dapat dibuktikan sebaliknya dan tercatat di README Known limitations. Pembeda head parsial bergantung pada teks error Pingora 0.9.1 (`pingora-core` `protocols/http/v1/client.rs:404-431`): bila teks berubah, unit test gagal dan retry mati (tidak pernah melebar). Tanpa total deadline, retry dapat menggandakan lama slot `max_in_flight` dipegang. Backend `HTTP2` belum memiliki E2E; menaikkan `max_h2_streams` di atas 1 mengubah makna `client_reused`. **Revisit:** profil retry opt-in R4 (FR-80), setiap upgrade Pingora, perubahan `max_h2_streams`, atau bukti duplikasi request di produksi.

## ADR-020 — plugin server Python: satu proses systemd, handler async, gagal cepat

**Context:** spec C4 (`docs/design/specs/2026-12-16-python-plugin-c4-design.md`) menetapkan plugin Python sebagai proses terpisah dan opsional. C4c harus memilih model proses, cara menghentikan plugin yang menahan CPU, perilaku saat plugin tidak dapat dimuat, dan sejumlah hal yang spec tidak atur atau atur berbeda dari klien C4b yang sudah di-merge. Keputusan di bawah adalah default pemilik untuk C4c; tiap butir menyebut alasannya.

**Decision:** satu proses Python di bawah systemd (`gateway-plugin.service`, `Type=notify`) dengan satu event loop `grpc.aio`; handler wajib `async def` dan `@before_upstream` menolak fungsi biasa (D6). Plugin yang memblokir loop menghentikan ping `WATCHDOG=1` dan systemd (`WatchdogSec=10`) mematikan dan me-restart proses (D3); tidak ada pool worker pada C4c. `gatewayd` tidak pernah memulai atau menghentikan server (`Wants=`, bukan `Requires=`). Rincian:

1. **Batas `Describe`:** dibatasi 1 MiB, batas baca tetap klien C4b (`MAX_DESCRIBE_BYTES`); server menolak start di atasnya. `Execute` dibatasi `max_response_bytes`. Alasan: spec 9.2 mengikat semua jawaban pada `max_response_bytes`, tetapi klien yang sudah di-merge membaca `Describe` dengan batas sendiri; mengubah klien di luar lingkup C4c. Spec 9.2 diamandemen oleh C4d (bagian Amendments pada spec).
2. **Gagal cepat bila plugin tidak dapat dimuat (O1):** server keluar dengan status 78 (`EX_CONFIG`), begitu pula bila direktori socket tidak dapat dipakai; `install.sh` memeriksa plugin lebih dulu. Alasan: plugin yang dilewati diam-diam bersembunyi di balik `failure_mode: open`, dan konfigurasi yang salah tidak sembuh dengan menunggu.
3. **`RestartPreventExitStatus=78`** (tidak ada di spec 5.3): unit tidak me-restart pada status 78 sehingga konfigurasi salah tidak menghabiskan batas start. Ini tidak berlaku untuk kegagalan `ExecStartPre` (pemeriksaan `--check`): kegagalan itu di-restart sampai batas start (10 dalam 60 detik) lalu unit tetap gagal. Crash, kill dan restart watchdog tetap di-restart.
4. **Plugin satu file, dimuat sekali, tanpa hot reload (O2):** satu modul tanpa file saudara; perubahan memerlukan `systemctl restart gateway-plugin`. Alasan: spec diam soal impor saudara dan reload; memuat ulang modul Python dalam proses hidup tidak dapat membersihkan state dengan andal. Ditinjau lagi bersama C4e.
5. **File yang dapat ditulis grup atau others ditolak (O3):** loader menolak symlink, pemilik selain root (atau user server) dan bit tulis grup/others. Alasan: aturan ketat mudah dilonggarkan kemudian, tidak mudah diperketat; host dengan `umask 002` (checkout yang dapat ditulis grup) harus memperbaiki izin; runbook menyebut penolakan bit tulis grup dan other.
6. **Manifest:** tetap memakai `entrypoint` seperti manifest Lua dan tanpa `limits` (spec tidak mencantumkannya). Alasan: satu bentuk manifest untuk dua runtime; batas ada di `server.json` dan klien.
7. **Dua plugin referensi (O4):** `add-header` dan `tier`, karena contoh C4a mengikat keduanya.
8. **Handler yang melempar exception menjadi `INTERNAL`** (`plugin_failed`), yang dihitung circuit. Alasan: plugin yang gagal pada setiap panggilan membuka circuit-nya sendiri, perilaku yang lebih aman daripada status yang tidak dihitung.
9. **Ambang watchdog diturunkan dari `WATCHDOG_USEC`:** ping pada 0,3 dan stall pada 0,5 dari nilainya (3 detik dan 5 detik untuk `WatchdogSec=10`), dan stall bersifat latching: server tidak melanjutkan ping, sehingga pembunuhan tidak bergantung pada loop yang pulih.
10. **Kepemilikan konfigurasi:** `/etc/gateway-plugin` adalah `root:gateway-plugin` 0750 dan `server.json` 0640. Alasan: plugin yang terkompromi dapat membaca tetapi tidak mengubah batasnya sendiri (spec 5.4 semula hanya meminta dapat dibaca user plugin; C4d mengamandemennya: anggota grup `gateway-plugin`, termasuk `gatewayd` dan `gatewayd-managed`, juga dapat membacanya, sehingga rahasia tidak boleh ada di `server.json`).
11. **Pemasangan:** memerlukan `python3` 3.12 atau lebih baru dan package index (atau wheelhouse lewat `PIP_NO_INDEX` dan `PIP_FIND_LINKS`). `plugin_dir` bawaan menunjuk ke dalam rilis (`/opt/zaaf-gracia/current/plugins/python`); plugin milik operator harus berada di tempat lain agar tidak hilang saat upgrade. Menjalankan ulang installer dengan `VERSION` sama yang mengubah pohon plugin ditolak dengan exit 4.
12. **`--with-python-plugins` ditolak bersama `--managed`** sampai C4d, karena aturan path managed dimiliki C4d (O7). Penolakan ini dicabut oleh C4d (ADR-021).
13. **Tanpa `MemoryDenyWriteExecute`:** spec meminta dicoba, tetapi tidak dapat dibuktikan tanpa host Linux dengan `grpcio` terpin; percobaan di VM lab menentukan.
14. **CI memakai Python 3.12 milik runner saja (O5):** tidak ada revisi `setup-python` terpin yang tersedia dan tidak ada yang dikarang.
15. **Dua lock file:** `requirements.lock` (runtime, yang dipasang `install.sh`) dan `requirements-dev.lock` (test dan codegen), agar host tidak pernah memasang `grpcio-tools` atau `pytest`. Versi paket `gateway-plugin-server` naik ke 0.3.0 (dilaporkan `Describe`).
16. **Batas kredensial:** `gateway-plugin` tidak pernah ditambahkan ke grup `gateway` (spec 5.2); installer menolak user `gateway-plugin` yang sudah menjadi anggotanya (exit 3) dan runbook menyatakan user itu bukan anggota grup `gateway`; menambahkannya dengan tangan meruntuhkan batas. `socket_path` pada `server.json` dan `gateway.json` disamakan dengan tangan karena konfigurasi server tidak punya id server (spec 14); `gatewayd check --probe-plugins` menangkap ketidakcocokan.

**Alternatives:** thread atau pool proses per panggilan menambah kompleksitas dan memori sebelum ada ukuran beban (C4e); melewati plugin yang rusak dan tetap berjalan menyembunyikan konfigurasi yang salah di balik `failure_mode: open`; sandbox dalam proses tidak memberi jaminan nyata di Python; mengubah klien C4b agar `Describe` mengikuti `max_response_bytes` melebar dari lingkup C4c; status yang tidak dihitung circuit untuk exception handler membiarkan plugin rusak dipanggil terus; hot reload memerlukan pembersihan modul dan state yang tidak dapat dijamin.

**Consequences:** satu plugin yang menahan CPU menghentikan semua panggilan ke server itu sampai watchdog memulai ulang (sekitar 10 detik); isolasi antarplugin hanya lewat user, unit dan batas sumber daya, bukan sandbox; perubahan plugin memerlukan `systemctl restart gateway-plugin`; node managed dapat memakai plugin server sejak C4d (ADR-021). Dokumen desain teknis (§12, §17) dan baris tabel E1 diperbarui oleh C4d. **Status bukti:** hasil mentah run Linux pertama disimpan di `docs/evidence/python-plugin-c4d/` (folder itu belum ada, lihat ADR-021); changelog dokumentasi dan checkbox IMPLEMENTATION_PLAN menunjuk ke sana. Semua butir di atas yang bergantung pada Linux belum dibuktikan dan tidak boleh dibaca sebagai terverifikasi: perilaku systemd nyata (`Type=notify`, `WatchdogSec`, urutan `InaccessiblePaths`, `RestartPreventExitStatus`), test batas credential `python/plugin-server/tests/test_linux_boundary.py` (`SO_PEERCRED`), `deploy/tests/plugin-smoke.sh` dan filter path CI baru. Yang sudah dijalankan hanya di macOS: unit test server, loader, watchdog (logika), paket dan skenario E2E dengan server nyata. **Revisit:** hasil run Linux pertama (CI atau VM lab), percobaan `MemoryDenyWriteExecute`, ukuran beban nyata untuk C4e, dan C4d.

## ADR-021 — plugin Python pada node managed: socket dikonfinasi, server dipasang operator

**Context:** spec C4 (`docs/design/specs/2026-12-16-python-plugin-c4-design.md`, §12, D9) menunda integrasi managed sampai `files.allowed_roots` (C3b) ada. C4b menolak snapshot managed dengan `plugin_servers` (`PLUGIN_MANAGED_UNSUPPORTED`) agar tidak ada node yang melayani socket yang tidak dikonfinasi. C4c menyediakan server dan installer untuk node standalone. C4d harus mencabut penolakan itu dan menetapkan sejumlah hal yang spec tidak atur atau atur berbeda dari kode. Keputusan di bawah adalah default pemilik untuk C4d.

**Decision:** node managed menerima `plugin_servers` bila setiap `socket_path` berada di dalam `files.allowed_roots`; handshake D7 tetap berjalan di prepare untuk snapshot pertama, cache dan snapshot berikutnya. Rincian:

1. **`PLUGIN_MANAGED_UNSUPPORTED` dihapus total**, tanpa alias. Kode itu belum ada dalam rilis bertag mana pun (satu-satunya tag adalah `v0.1.0`) dan tidak disebut di catatan rilis, jadi tidak ada node di lapangan yang mengirimnya.
2. **`PATH_NOT_ALLOWED` untuk `/spec/plugin_servers/N/socket_path`**, dan socket admin node ditolak walau berada di dalam root. Alasan: bootstrap memiliki socket admin; snapshot yang menamainya sebagai socket plugin tidak terlihat oleh `ADDRESS_CONFLICT` bila path admin snapshot berbeda (nilai itu diabaikan), dan akan membuat klien plugin node memanggil API admin-nya sendiri. Penolakan membandingkan bentuk tertulis dan bentuk kanonik dari path admin; bentuk kanonik (untuk nama lain berupa symlink ke socket admin) diambil saat snapshot diperiksa dan ada karena node mengikat socket admin saat start, sebelum snapshot mana pun diterapkan. Bentuk tertulis ditolak walau socket belum ada.
3. **`PLUGIN_UNAVAILABLE` dan `PLUGIN_INVALID` tetap NACK permanen** (tidak termasuk `RELOAD_BUSY`, `PREPARE_TIMEOUT`, `NOT_READY`). Alasan: canary yang servernya tidak ada atau tidak punya plugin harus menghentikan rollout (C3), bukan menunggu. Akibatnya operator memasang plugin server pada semua node satu set sebelum snapshot yang menamainya dipublikasikan.
4. **Restart offline dengan server mati: node menunggu, bukan exit 3.** Cache yang gagal diterapkan mencatat `cache_apply_failed` (kode `PLUGIN_UNAVAILABLE`), node tetap hidup tanpa listener dan SIGHUP menerapkan cache setelah server kembali, sama seperti kegagalan cache lain (misalnya kunci TLS hilang). Spec §12 menulis "exit 3 dan retry systemd"; spec diamandemen. Alasan: mengikuti jalur cache yang sudah ada, dan loop restart menyembunyikan server yang hilang. Tidak ada retry otomatis, sehingga runbook meminta alert pada readiness `no_snapshot` yang berlangsung lebih dari lima menit dan menamai `systemctl reload gatewayd-managed` sebagai pemulihan; retry berkala yang dibatasi dapat ditambahkan kemudian bila pemilik menginginkannya.
5. **`RuntimeDirectoryPreserve=yes` pada `gateway-plugin.service`.** `/run/gateway-plugin` adalah root yang diizinkan pada node managed, dan `gatewayd check --managed` (dijalankan `ExecStartPre` sebelum tiap start node) menolak root yang tidak ada. Tanpa opsi ini, menghentikan atau gagal-startnya unit plugin menghapus direktori itu dan pemeriksaan `check --managed` pada `ExecStartPre` node gagal. Menurut komentar di `deploy/vm/gatewayd-managed.service`, kegagalan `ExecStartPre` tidak tercakup `RestartPreventExitStatus=1 2` (itu hanya untuk proses utama): unit dicoba ulang sampai batas start tercapai (5 start dalam 10 detik), lalu tetap gagal sampai `systemctl reset-failed gatewayd-managed`. Perilaku ini harus dibuktikan pada systemd nyata oleh `deploy/tests/plugin-managed-smoke.sh`; skrip itu belum dijalankan saat keputusan ini ditulis.
6. **Pemasangan:** `install.sh --managed --with-python-plugins` memasang unit plugin dan drop-in terpisah untuk `gatewayd-managed.service` (isi sama dengan drop-in standalone), membuat `/run/gateway-plugin` (0750, `gateway-plugin:gateway-plugin`) sebelum memeriksa file bootstrap agar bootstrap yang sudah menyebut root itu lolos `check --managed` pada instalasi pertama, `--no-start` dan instalasi ulang, me-restart server plugin sebelum unit managed, tidak menyentuh `gatewayd.service` dan tidak mengubah file bootstrap (dimiliki operator); installer mencetak petunjuk menambah `/run/gateway-plugin` ke `files.allowed_roots` hanya bila bootstrap belum menyebutnya. `uninstall.sh` kini juga menghapus `gatewayd-managed.service`, drop-in-nya dan `/run/gateway-plugin` (celah yang sudah ada sebelumnya; unit tidak menghapus direktori itu lagi saat berhenti).
7. **Profil latensi:** `tests/performance/plugin_profile.py` menilai tahap plugin dari `stage_ms.plugin` pada access log (tepat), bukan dari histogram `gatewayd_plugin_call_seconds` yang bucket-nya terlalu kasar untuk target 1,5 ms; batas bucket dilaporkan di sampingnya. Server plugin berjalan sebagai subprocess skrip, bukan lewat systemd; respons adalah respons upstream echo `baseline.py`. Jawaban penolakan pada skenario D diukur gateway (`duration_ms` di access log), bukan klien. Ambang skenario E yang tidak ditetapkan spec (margin pemulihan 2 detik, RSS proses gateway dalam 110 %, tambahan paling banyak 8 descriptor gateway, gateway yang tidak pernah pulih dinilai gagal) adalah pilihan skrip; memori dan descriptor plugin server yang baru di-restart hanya dilaporkan. Server upstream berjalan sebagai proses terpisah di host yang sama, atau di host lain lewat `--upstream`, dan penempatannya dicatat pada hasil.
8. **Bukti:** dua kotak C4 yang belum dicentang pada IMPLEMENTATION_PLAN dan FR-19 dinyatakan lengkap hanya setelah buktinya ada: kotak batas credential setelah `test_linux_boundary.py` dan `plugin-smoke.sh` lulus di Linux (`plugin-managed-smoke.sh` menambah sisi managed), dan kotak E2E setelah profil tercatat untuk amd64 dan arm64 di `docs/evidence/python-plugin-c4d/`, apa pun hasilnya.

**Alternatives:** tetap menolak snapshot managed dengan plugin server membiarkan C4 tidak berguna untuk node managed; menerima socket tanpa konfinasi membuka node terhadap socket lokal yang dipilih publisher; membuat `PLUGIN_UNAVAILABLE` sementara membuat canary menunggu server yang mungkin tidak pernah datang dan menunda halt rollout; exit 3 pada restart offline mengubah jalur cache yang dipakai semua kegagalan apply cache lain dan menimbulkan loop restart; menyimpan `/run/gateway-plugin` dengan cara lain (root di tempat lain, `ExecStartPre` yang membuat direktori) memisahkan direktori dari unit yang memilikinya; menilai profil dari histogram saja tidak dapat membuktikan target 1,5 ms.

**Consequences:** satu set node harus memasang plugin server dan plugin yang sama sebelum publish, atau canary berhenti; root `/run/gateway-plugin` ada hingga reboot walau unit plugin berhenti; operator menambah root pada bootstrap dan me-restart node; node tanpa plugin server tidak terpengaruh. **Status bukti:** tes Rust dan Python ada di suite yang dijalankan pada mesin pengembang dan di CI. `plugin-managed-smoke.sh` dan `plugin-smoke.sh` (langkah pada workflow Package, amd64 dan arm64), test batas credential Linux (workflow plugin-server) dan profil per arsitektur belum pernah dijalankan di Linux. Run CI pertama dari kedua workflow itu adalah run Linux pertama dan sekaligus bukti pertama; hasilnya, lulus maupun gagal, dicatat di `docs/evidence/python-plugin-c4d/` (folder yang belum ada). Run di VM lab tetap diperlukan untuk profil latensi dan skenario yang lebih panjang.

## ADR-022 — cache respons lokal: hanya jawaban publik, daftar header tertutup, satu store per proses

**Context:** spec E4 (`docs/design/specs/2026-12-24-response-cache-e4-design.md`) membutuhkan cache yang tidak pernah membagikan jawaban antar pemanggil dan tetap berfungsi di mode managed tanpa store bersama.

**Decision:** satu store di memori per proses (`response_cache_store`) dengan batas total byte dan entri yang ketat; kunci memuat sidik jari rute, epoch flush, host dan target efektif, kelas `Accept-Encoding` dan header `vary`; request dengan header di luar daftar tertutup, identitas (Authorization, Cookie), Range atau prasyarat tidak dicari dan tidak disimpan; `x-forwarded-for` tidak dikirim ke upstream untuk request yang dicari. Partisi identitas (E4b) menunggu E2. Tiga aturan ditetapkan pemilik pada 28 Desember 2026 dan sudah dibangun: (1) jawaban dengan `Content-Encoding` yang tidak diterima request tidak disimpan, karena kunci hanya memuat kelas `Accept-Encoding` dan gateway tidak mentranskode; token `Accept-Encoding` yang tidak dikenal diabaikan untuk kunci; (2) 304 revalidasi dinilai setelah response header modifier route, yang berjalan sekali, sehingga operator dapat mengarahkan penyimpanan dengan modifier itu tanpa membuat 304 menyegarkan apa yang tidak akan disimpan dari 200 dengan header yang sama; (3) entri basi dihapus bila origin menjawab 200 yang tidak dapat disimpan karena sifat jawabannya (misalnya `no-store`, `private`, `Set-Cookie`, `Vary: *`, status yang tidak disimpan selain 5xx dan 429) dan dipertahankan bila alasannya sesaat (batas fill, flush, kegagalan penyimpanan, 5xx, 429). Status: usulan kerja, dikonfirmasi pemilik saat rilis E4a.

**Alternatives:** store bersama (Redis) menambah dependensi dan jalur kegagalan; cache per rute menyulitkan batas total; daftar header terbuka (hanya header yang diketahui berbahaya) membiarkan header baru membuat jawaban bergantung pemanggil; menilai 304 dari header mentah upstream mengabaikan modifier yang sudah mengubah apa yang diterima klien; membiarkan entri basi setelah 200 yang tak dapat disimpan membuat setiap permintaan berikutnya merevalidasi entri yang sudah tidak dibela origin.

**Consequences:** cache per node (N node mengisi N kali; flush satu node, armada lewat `revision`); upstream tidak melihat alamat pemanggil pada request yang dicari; operator yang memakai header kustom harus memasukkannya ke `vary` atau `ignore_request_headers`; jawaban yang disimpan tetap terlihat sampai TTL habis atau flush walau origin sudah menulis ulang (menyimpang dari RFC 9111 bagian 4.4). **Status bukti:** unit, kontrak Pingora, E2E, test managed dan soak 40 dan 70 detik dijalankan lokal di macOS (build debug). Belum dijalankan dan tidak boleh dibaca sebagai terverifikasi: CI Linux (termasuk rss/fd soak dan pengukuran ulang `ENTRY_OVERHEAD_BYTES` = 352, yang terukur 263 sampai 285 byte di macOS) serta benchmark; tidak ada angka performa. Nama header API key yang kelak datang bersama E2 harus sampai ke pemeriksaan kelayakan cache sebelum header itu dilewati karena modifier route. **Revisit:** run CI Linux pertama, hasil benchmark, dan E4b.

## ADR-023 — subset OpenAPI dan JSON Schema untuk draft import dan validasi request (accepted)

**Status:** accepted oleh pemilik pada 28 Desember 2026; butir 5 dilengkapi pemilik pada 29 Desember 2026. E5a (crate `gateway-schema`) sudah diimplementasikan; field konfigurasi, penegakan dan importer (E5b1, E5b2, E5c) belum. Rancangan lengkap: `docs/design/specs/2026-12-28-openapi-e5-design.md`.

**Context:** E5 (FR-39) membutuhkan importer yang mengubah file OpenAPI menjadi draft konfigurasi, dan pemeriksaan body request yang opt-in di data plane. Keduanya membaca input yang tidak dikendalikan proyek. [IMPLEMENTATION_PLAN](../IMPLEMENTATION_PLAN.md) E5 mensyaratkan subset dipin lewat ADR sebelum implementasi, dengan input yang tidak didukung ditolak atau ditandai, tidak diinterpretasi diam-diam. Validasi domain tetap di backend.

**Decision:**

1. Input: OpenAPI 3.0.x dan 3.1.x sebagai satu dokumen JSON UTF-8 paling besar 2 MiB, tanpa key ganda. Swagger 2.0 dan OpenAPI 3.2 ditolak dengan nama. Tanpa YAML pada E5a–E5d (YAML hanya sebagai slice opsional E5e dengan aturan anchor/alias/merge key/tag ditolak).
2. Importer berjalan lokal sebagai `gatewayd import openapi` (dipakai local console sebagai proses anak, seperti `check`/`explain`). Tidak pernah mengikuti referensi di luar file, tidak memakai jaringan, dengan batas byte, depth, jumlah ref, node hasil ekspansi, waktu dan ukuran report. Hasilnya hanya draft yang digabung add-only ke draft saat ini, dengan provenance, report dan pemeriksaan compiler Rust. Tidak ada deploy otomatis. Contoh, default dan deskripsi tidak disalin. Path template (`/orders/{id}`) tidak diimpor kecuali diminta, karena rute prefix lebih lebar daripada operasinya; model routing tidak berubah.
3. Subset JSON Schema v1: `type`, `enum`, `const`, `required`, `properties`, `additionalProperties`, `items`, batas ukuran dan rentang, `pattern`, `allOf`, `anyOf`, `oneOf`, `$defs` dan `$ref` lokal tanpa siklus. `format`, `discriminator`, `readOnly` dan `writeOnly` dilaporkan dan tidak ditegakkan. Keyword assertion lain membuat schema tidak didukung; assertion tidak pernah dibuang diam-diam, annotation boleh dibuang dan dihitung.
4. Validator murni dan terbatas milik proyek (crate `gateway-schema`) dengan batas depth, anggaran langkah dan batas waktu. Library JSON Schema pihak ketiga hanya boleh dipakai sebagai oracle di test.
5. `pattern` memakai engine regex berwaktu linear dengan batas ukuran dan mengikuti ECMA 262 dengan flag `u` (keputusan pemilik 29 Desember 2026): compiler hanya menerima subset yang dibaca sama oleh kedua engine dan menulis ulangnya (`.` tanpa `\n`, `\r`, U+2028 dan U+2029; `\d`, `\w` dan `\b` ASCII; `\s` dan `\S` persis himpunan ECMA 262; `[\b]`, `\cX` dan `\0` didukung). Look-around, back-reference, flag inline dan konstruksi lain di luar subset ditolak sebagai `SCHEMA_PATTERN_INVALID`.
6. Validasi opt-in per rute lewat `spec.schemas` dan `routes[].request_validation`, dikompilasi saat `check` dan prepare, dijalankan setelah autentikasi dan rate limit. Body dibaca sebelum upstream dihubungi dan diputar ulang oleh engine proxy, sehingga tidak ada byte request yang sampai ke upstream sebelum lolos. Karena buffer putar ulang engine hanya 64 KiB, body tervalidasi dibatasi 64 KiB. Stream (WebSocket, gRPC) ditolak secara default dan di-bypass hanya lewat pengaturan eksplisit.
7. Penolakan memakai nama keyword tertutup dan pointer yang dibangun hanya dari nama properti yang dideklarasikan schema dan indeks array; 422 untuk pelanggaran schema, 400 untuk input rusak.

**Alternatives:** YAML lebih dulu; hanya 3.0; library JSON Schema penuh di runtime (tidak ada anggaran waktu/depth yang terdokumentasi, pohon dependensi lebih besar); engine regex dengan backtracking; policy kind baru atau schema inline di rute; import di control plane; mengganti rute live saat import ulang; tipe match template path baru; menahan chunk setelah head upstream terkirim; engine proxy yang dipatch untuk body lebih besar. Alasan ada di §4 dan §8.1 spec.

**Consequences:** rilis pertama mendukung subset kecil dan menandai sisanya. Operasi dengan path template dilewati kecuali diminta. Rute tervalidasi mem-buffer body sampai 64 KiB. Dokumen dengan field baru memerlukan node dengan capability `request_validation`; node lama menolaknya (`UNKNOWN_FIELD`). Ekspor OpenAPI (E11, FR-53) di luar E5 dan memakai ulang rumusan subset ini. Tidak ada angka performa yang diklaim; budget E5 tercatat "not measured". **Revisit:** permintaan YAML, body di atas 64 KiB, `uniqueItems`/`multipleOf`/`format`, template match, validasi response, atau bukti bahwa subset menolak terlalu banyak spec nyata.

## ADR-024 — sumber Kubernetes: ledger di ConfigMap, tolak sumber lain di node, gerbang sumber di inti dan di host

**Context:** controller Kubernetes dan control plane memakai inti distributor yang sama (K1a) tetapi tidak boleh memberi konfigurasi ke deployment set yang sama, dan controller tidak punya database. Revisi `(epoch, generation)` tidak boleh mundur walau ledger hilang atau pemimpin berganti.

**Decision:** (1) Ledger adalah satu ConfigMap yang dibuat operator; setiap alokasi ditulis dahulu dengan compare-and-swap pada `resourceVersion` dan hanya oleh pemimpin yang Lease-nya segar, sebelum snapshot dikirim. Pemulihan memakai revisi tertinggi yang dilaporkan node, dibatasi satu hari di atas jam dinding; `fence` adalah bentuk manual. (2) Node menerima hanya snapshot yang `source_id`-nya berawalan `source` pada bootstrap, di stream dan dari cache. (3) Inti distributor memeriksa gerbang sumber saat stream diterima, pada tiap detak heartbeat dan sebelum setiap tawaran, pengiriman dan pengiriman ulang, sehingga tidak ada snapshot yang ditulis sesudah gerbang tertutup; host tidak menawarkan snapshot saat gerbang tertutup dan, saat kepemimpinan hilang atau sumber menjadi tidak sehat, menarik semua tawaran dan menutup semua stream dalam satu langkah sinkron, supaya tawaran lama tidak terkirim bila gerbang terbuka lagi. (4) `kubernetes_source` dihitung sebagai kapabilitas khusus managed, di samping `secret_bundle` (dan, sejak E2b2, `credential_sets` dan `api_key`: 28 nama pada node managed); node standalone tidak melaporkannya. (5) Versi pin secret adalah bilangan bulat (8 byte pertama dari SHA-256), mengikuti tipe `PinRef.version` di inti. (6) Alasan kondisi hanya yang didefinisikan Gateway API: Gateway yang tidak dipetakan, melewati batas, sumber yang tidak sehat dan Gateway tanpa node siap memakai `Pending` dengan pesan yang diawali situasinya (`not mapped`, `limit exceeded`, `source unhealthy`, `no ready node`), menggantikan alasan khusus di §12 spec K1; protokol listener selain HTTP dan HTTPS ditolak per listener (`listener_protocol_unsupported`, alasan `ListenersNotValid`), bukan di tingkat Gateway seperti §10.1. (7) Controller mengirim dokumen native `gateway.example.org/v1alpha1`, bukan runtime IR; ADR-004 berlaku dengan pengecualian ini sampai K2.

**Alternatives:** ledger di Lease atau CRD (batas ukuran dan RBAC lebih luas); gerbang hanya diperiksa di host (menyisakan jendela sampai detak berikutnya); menambah `kubernetes_source` ke daftar 24 nama bersama (mengubah node standalone tanpa alasan).

**Consequences:** satu ConfigMap membatasi ledger ke sekitar 200 set (sekitar 400 byte per entri); `fence` baru dikenali pemimpin yang berjalan pada penulisan berikutnya (atau pada percobaan ulang set yang ditolak batas satu hari), restart pemimpin menerapkannya segera; node yang mengharapkan control plane menolak controller dengan `SOURCE_KIND_MISMATCH` dan sebaliknya. **Status bukti:** semua perilaku diuji terhadap fake API server dan `gatewayd` nyata di macOS; belum terhadap API server nyata (K1d). Tidak ada angka performa yang diklaim. **Revisit:** hasil `kind` K1d dan butir yang harus diperiksa di §24 spec K1 (`docs/design/specs/2026-12-24-kubernetes-k1-design.md`).
