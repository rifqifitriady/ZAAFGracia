# Changelog dokumentasi

## E5a — subset JSON Schema dan crate `gateway-schema` — 30 Desember 2026

- Crate baru `crates/gateway-schema` (murni, tanpa I/O, tanpa `unsafe`; bergantung pada `serde_json` dan `regex`). `compile` memeriksa satu skema terhadap subset "ZAAF request schema subset v1" (ADR-023, spec E5 §5) beserta batasnya (32 KiB per skema, 100 `$ref`, rantai referensi 16, 1.000 node setelah referensi diperluas, kedalaman 16, 64 nilai `enum`, 16 cabang, 256 `properties`, 128 `required`; `pattern` 128 byte, 16 per skema, `size_limit` 256 KiB dan `dfa_size_limit` 256 KiB). Hasilnya `CompiledSchema` yang tidak berubah dan tidak menyimpan state, atau masalah dengan kode `SCHEMA_*` dan pointer yang tepat (pemakai yang mencetaknya memakai `sanitize_text`) dan tidak memuat nilai dokumen. `check_totals` menjumlahkan `Stats` seluruh skema satu konfigurasi terhadap batas per konfigurasi (200 skema, 1 MiB, 128 pola) untuk dipakai E5b1. `CompiledSchema::validate` memeriksa satu nilai JSON dengan batas kedalaman, anggaran langkah dan tenggat, hanya melaporkan pelanggaran pertama (nama kata kunci dari daftar tertutup dan pointer RFC 6901 dari nama properti yang dideklarasikan skema dan indeks array, maksimum 256 byte, dipotong di batas segmen), melaporkan `allOf`/`anyOf`/`oneOf` pada combinator-nya dan skema `false` dengan nama `false`. Anggaran yang habis di dalam cabang tetap berupa anggaran, bukan "cabang tidak cocok".
- `pattern` mengikuti ECMA 262 dengan flag `u` dan dijalankan oleh mesin `regex` Rust (waktu linear). Atas keputusan pemilik pada 29 Desember 2026, compiler membaca seluruh pola, hanya menerima subset yang kompatibel dengan ECMA dan menulis ulangnya: `.` tidak mencakup `\n`, `\r`, U+2028 dan U+2029; `\d`, `\w` dan `\b` bermakna ASCII; `\s` dan `\S` persis himpunan white space ECMA 262; `[\b]`, `\cX` dan `\0` didukung. Yang lain ditolak sebagai `SCHEMA_PATTERN_INVALID` tanpa menyalin teks pola: flag inline, look-around, back-reference, `&&`/`--`/`~~`, rentang dengan kelas escape (`[\w-.]`), nama `\p` di luar General_Category, nama grup non-ASCII dan identity escape yang tidak diizinkan mode `u`. Catatan `PATTERN_UNICODE_CLASS` kini hanya untuk `\p{..}` dan `\P{..}`. Batas `size_limit` per pola dinaikkan ke 256 KiB. Ukuran program hasil kompilasi (diukur dengan mesin yang terkunci): pola e-mail yang umum 696 byte dan `^[\w-]{3,32}$` 4.712 byte; `^.{1,100}$` muat (perkiraan 138.184 byte), `^.{1,255}$` ditolak karena terlalu besar (352.212 byte) dan N = 186 adalah N terbesar untuk `^.{1,N}$` yang muat; `^[\p{L}\p{N}_-]{1,64}$` sekitar 3 MiB ditolak sebagai `SCHEMA_LIMIT_EXCEEDED` (operasi itu diimpor tanpa validasi). Perkiraan memori regex (program ditambah cache DFA per thread) ada di `limits::regex_memory_bound`: 320 MiB untuk 128 pola dan 4 thread; ini perkiraan program terkompilasi dan cache yang dibatasi dua batas itu, dari batas mesin, bukan pengukuran dan bukan batas atas seluruh memori.
- Tidak ada perubahan perilaku: tidak ada field konfigurasi, jalur runtime atau perintah CLI yang memakai crate ini. Field `spec.schemas`/`request_validation` (E5b1), penegakan (E5b2) dan importer (E5c) menyusul. `docs/OPERATIONS.md` sengaja tidak berubah karena belum ada yang ditegakkan; baris FR-39 dan NFR-12 di `docs/ACCEPTANCE_MATRIX.md` mendapat satu kalimat masing-masing.
- Spec E5 diubah di tempat yang dibangun berbeda dari teksnya (§5.2 pembacaan biaya langkah, saudara `$ref`, `$defs` hanya di root, aturan `pattern` dan aturan lain; §8.5 nama kata kunci `false`, pelanggaran di bawah properti tak dideklarasikan, pemotongan pointer; D4 dan §5.3 aturan `pattern` ECMA 262, `size_limit` 256 KiB dan paragraf memori regex beserta ukurannya; D5, §13 dan L3 oracle di crate terpisah; §14 paragraf penutup tentang OPERATIONS dan baris akseptansi); ADR-023 butir 5 mendapat satu kalimat tentang `\d \w \b`.
- Bukti (test): unit dan `crates/gateway-schema/tests/{constants,compile_keywords,compile_limits,compile_refs,totals,validate_keywords,validate_budget,pattern}.rs` (setiap kata kunci, setiap batas pada nilainya dan satu di atasnya, jumlah langkah persis, anggaran yang habis di dalam cabang, rantai `$defs` panjang, pola e-mail dan slug yang umum, setiap bentuk `pattern` yang diterima dan ditolak, batas program tepat 256 KiB); korpus sendiri `tests/corpus/cases/*.json` (48 grup, 155 kasus); file JSON Schema Test Suite resmi tanpa perubahan di `tests/corpus/suite/` termasuk file opsional `ecmascript-regex` dan `non-bmp-regex` (commit `5010d028b8ad1ae1cce4ee85e495730cd38f374a`, lisensi MIT; 135 grup dan 455 test dijalankan, sisanya dilewati dengan alasan yang dicetak); `tests/hostile.rs` (instans dalam, lebar dan berulang tetap dalam anggaran, skema yang dirusak satu node dan skema acak tidak membuat panic dan tetap dalam batas, 50.000 array bersarang tidak menambah stack, skema dipakai bersama banyak thread); `scripts/check-schema-limits.sh` (108 mutasi: setiap batas dilepas atau dikurangi satu, dan setiap pembanding utama, aturan `pattern` dan penulisan ulang diubah satu per satu, untuk membuktikan bahwa test menggagalkannya; dijalankan manual, bukan di CI).
- Pustaka acuan `jsonschema` `=0.68.0` (MIT, tanpa fitur bawaan sehingga tanpa HTTP, file, TLS atau IDNA) hanya ada di crate uji `tools/schema-oracle`, yang punya workspace dan `Cargo.lock` sendiri dan dikecualikan dari workspace gateway; `Cargo.lock` gateway hanya mendapat entri `gateway-schema`. Crate itu menjalankan korpus (155 dari 155 sama), suite resmi (455 dari 455 sama) dan 3.000 skema acak dengan 8 instans masing-masing (23.984 perbandingan sama, 2 skema dilewati karena melewati batas) lewat pustaka acuan dan gagal pada selisih apa pun (nol selisih); CI menjalankannya sebagai job `Schema oracle`. `cargo deny check advisories` tidak melaporkan advisory untuk lock-nya; lisensi paketnya MIT, Apache-2.0, BSD, Unicode-3.0, Zlib, MIT-0 atau Unlicense (kompatibel dengan GPL-3.0).
- Batas yang diketahui: `pattern` hanya menerima subset ECMA 262 yang disebut di atas dan memakai tabel Unicode mesin `regex` untuk `\p{..}`; pola yang memerlukan lebih dari 256 KiB (kelas Unicode berulang, `^.{1,255}$`) ditolak, dan `maxLength` adalah gantinya. Pustaka acuan membaca `\b` dan `\B` sebagai Unicode, berbeda dari ECMA 262; tidak ada kasus uji yang mengenainya. Tidak ada angka kinerja yang diukur; anggaran NFR-12 untuk E5 tetap "tidak diukur".
- IMPLEMENTATION_PLAN: kotak pertama E5 dicentang dengan bukti; kotak lain tidak berubah. Bukti CI Linux adalah run `rust.yml` pada PR slice ini.

## U5b — Traffic Map: riwayat beban per jam dan grafik hari × jam — 29 Desember 2026

- Console lokal merekam riwayat per jam: setiap 60 detik ia membaca `gatewayd_requests_total` dari `telemetry.metrics_address` (aturan loopback dan batas fetch yang sama dengan tampilan live), menghitung kenaikan per route (semua request, 4xx dan 5xx; counter yang turun dihitung nilai barunya) dan menambahkannya ke jam UTC dari scrape yang lebih baru. Jarak antar scrape lebih dari 150 detik adalah celah dan tidak dihitung. Data disimpan di `STATE_DIR/traffic-history.sqlite` (mode 0600, hanya id route dan jumlah, retensi 36 hari, paling banyak 1.000 id route per jam, sisanya masuk `(other)`). Gagal menulis dicatat satu kali per jam dan perekam tetap berjalan.
- Endpoint baru `GET /api/runtime/traffic/history?route=` mengembalikan jam-jam yang tercakup dalam 35 hari terakhir dan daftar route yang pernah terlihat; bila file tidak dapat dipakai jawabannya `history_unavailable`; id route yang kosong atau lebih dari 128 karakter dijawab 400 `invalid_route`.
- Traffic Map mendapat kartu "Traffic load": grid 7 × 24 (rata-rata 35 hari, request per jam atau error rate 5xx), pemilih route yang tersambung ke seleksi tabel, legenda, tabel tersembunyi untuk pembaca layar dan navigasi keyboard. Mode contoh memakai fixture 35 hari dengan pola tetap; console managed tidak menampilkan kartu.
- Diselaraskan: OPERATIONS (bagian "Traffic history (local console)"), README console lokal, `docs/ui/REDESIGN_2026-12.md` (bagian 9) dan `docs/IMPLEMENTATION_PLAN.md` (kotak U5b).

## U5a — Traffic Map: jarak kolom, grup listener dan tabel topologi — 29 Desember 2026

- Jarak antara kolom Clients, Listeners, Gateway dan Routes pada peta kini 120 px dan melebar 8 px per edge di atas empat, sampai 240 px, dihitung per celah dari jumlah edge-nya; jarak ke Upstreams tetap 120 px. Listener digambar di dalam kotak grup berlabel HTTPS, HTTP dan gRPC / HTTP/2, diurutkan menurut alamat.
- "Topology as a list" diganti tabel "Topology": route di bawah baris judul listener, kolom pencarian dengan hitungan "N of M routes", chip pipeline, bar bobot upstream dan angka live (tanda "—" bila tidak diukur, tidak pernah 0), lalu kartu per upstream. Menyorot atau memfokuskan baris route menyorot jalurnya pada peta (urutan: pointer, lalu fokus keyboard, lalu seleksi); klik memilih route (klik kedua atau Esc melepas); di bawah 900 px tiap route menjadi blok bertumpuk, dan pada mode warna paksa (forced colors) baris terpilih dan baris yang menyala ditandai dengan warna sistem.
- Diselaraskan: `docs/ui/REDESIGN_2026-12.md` (bagian 9) dan `docs/IMPLEMENTATION_PLAN.md` (kotak U5a).

## Rancangan U5 — Traffic Map — 29 Desember 2026

- Rancangan baru `docs/design/specs/2026-12-29-traffic-map-design.md`: jarak kolom dan grup listener pada peta, tabel topologi menggantikan daftar bertingkat, grafik beban trafik hari × jam (rata-rata 35 hari) dari riwayat per jam di console lokal, field `clients` pada route dan kelas client teramati dari User-Agent. `docs/IMPLEMENTATION_PLAN.md` mendapat bagian U5 dengan empat kotak.

## CI: pemindaian image gateway mingguan — 28 Desember 2026

- Workflow `Package` kini juga berjalan setiap Senin pukul 04:37 UTC (sama seperti pemindaian image controller), sehingga temuan baru pada base image atau paket yang terkunci muncul tanpa perubahan kode. Runbook rilis diselaraskan.

## E2b1 — identity JWT dan otorisasi — 28 Desember 2026

- Policy `jwt` mendapat blok `identity`, `allow_any_authenticated` dan `forward_credential`; policy baru `authorization` (`require` dan `deny`, 403 `forbidden`); kunci rate limit `consumer`; header `x-zaaf-auth*` dari klien selalu dibuang dan `identity.forward` mengisinya dari identity yang sudah diverifikasi. Console menampilkan policy `authorization` hanya-baca dan menjaga blok `identity`, `allow_any_authenticated` dan `forward_credential` tetap utuh saat policy `jwt` diedit.
- Perubahan perilaku untuk dokumen yang sudah ada: `auth_method`, `consumer_id` dan `jwt_policy` kini tercatat di access log untuk setiap request yang diautentikasi policy `jwt`, dengan atau tanpa blok `identity`, termasuk pada 403 dan pada 429 (sebelumnya 429 tidak membawa field itu); `consumer_id` adalah data pribadi bila subjek berupa orang (retensi log tugas operator); field log baru `auth_reason`; label `reason` pada `gatewayd_auth_rejections_total` mendapat nilai `identity`; id consumer boleh diawali angka; peringatan `AUTHORIZATION_NOT_BOUND` pada setiap start dan pada `gatewayd check`.
- Ketidakcocokan dengan dokumen lama: dokumen yang menyebut varian nama `x-zaaf-auth*` (huruf besar atau kecil, `_` sebagai `-`) pada filter route atau pada `owned_headers` plugin Python tidak lagi lolos validasi; ubah dokumennya sebelum upgrade.
- Aturan `consumers_any` yang memakai method yang tidak diautentikasi route (misalnya `api_key:x` selama hanya JWT yang ada) ditolak dengan `MISSING_DEPENDENCY`, pada `require` maupun `deny`.
- Catatan rilis `docs/releases/v0.3.0.md` dibuka sebagai draf (bagian E2b1). Catatan v0.2.0 yang sudah final tidak diubah.
- `examples/standalone/gateway-demo.json` kini menghasilkan 11 peringatan `AUTHORIZATION_NOT_BOUND` pada `gatewayd check` (valid, exit code 0); penjelasannya ada di README contoh standalone.
- Digabung dengan cache respons (E4a): daftar `CAPABILITIES` berisi 22 nama (23 pada node managed, dengan `secret_bundle`); control plane meminta `response_cache`, `jwt_identity` dan `authorization` hanya bila dokumen memakainya. Request dengan identity JWT selalu membawa `Authorization`, sehingga selalu melewati cache dan tidak disimpan di dalamnya. `examples/standalone/gateway-demo.json` memuat 31 policy (dua `authorization`, dua `response_cache`). Vektor kapabilitas bersama mendapat tiga kasus `response_cache`. Catatan rilis v0.3.0 digabung menjadi satu berkas draf.
- Diselaraskan: OPERATIONS (bagian "Identity and authorization (E2b1)", kolom log, metrik), README, ACCEPTANCE_MATRIX (FR-33), IMPLEMENTATION_PLAN dan README contoh standalone.


## Rancangan E5 — 28 Desember 2026

- Spec baru `docs/design/specs/2026-12-28-openapi-e5-design.md` (import draft OpenAPI dan validasi skema request), diterima pemilik: OpenAPI 3.0.x dan 3.1.x dalam JSON, subset JSON Schema (kata kunci inti, `allOf`/`anyOf`/`oneOf`, `pattern` dengan batas keras; `format` dilaporkan tanpa ditegakkan), validator terbatas milik proyek, body tervalidasi maksimal 64 KiB (batas buffer Pingora 0.9.1), WebSocket dan gRPC ditolak secara default pada rute tervalidasi, import lewat `gatewayd import openapi` yang hanya menambah. Irisan E5a, E5b1, E5b2, E5c dan E5d; E5e (YAML, import managed) hanya atas permintaan.
- ADR-023 (accepted, belum diimplementasikan). IMPLEMENTATION_PLAN E5 menunjuk spec dan ADR; belum ada kotak yang dicentang.

## E4a — 28 Desember 2026

- Cache respons lokal opt-in untuk jawaban publik `GET` dan `HEAD`: objek `response_cache_store` dan policy `response_cache`, batas byte dan entri yang ketat untuk satu proses (overhead tetap 352 byte per entri), daftar header request yang diizinkan (selain itu cache dilewati), tanpa cache untuk request yang membawa identitas, satu permintaan upstream untuk banyak miss bersamaan, revalidasi, flush rute atau seluruh store lewat `POST /v1/cache/flush` (lazy: entri tak terjangkau seketika, hitungan turun setelah sweep sekitar satu detik), objek `cache` pada `/v1/status`, metrik `gatewayd_cache_*`, field access log `cache*` dan blok `cache` pada `gatewayd explain`.
- Keputusan pemilik 28 Desember 2026: jawaban dengan `Content-Encoding` yang tidak diterima request tidak disimpan (`encoding_not_accepted`; token `Accept-Encoding` yang tidak dikenal diabaikan untuk kunci); 304 revalidasi dinilai setelah response header modifier route, yang berjalan sekali; entri basi dihapus bila origin menjawab 200 yang tidak dapat disimpan karena sifat jawabannya (alasan sesaat mempertahankannya).
- Kapabilitas baru `response_cache` (daftar `CAPABILITIES` kini 20 nama; control plane meminta nama itu untuk dokumen yang memuat store atau policy). `partition` selain `none` ditolak dengan `CAPABILITY_UNAVAILABLE` sampai E2.
- Fitur `cache` Pingora diaktifkan; dependensi baru `httpdate` pada `gateway-runtime`.
- Diselaraskan: OPERATIONS (bagian Response cache, tabel metrik dan access log, batas admin socket, batasan), README, ACCEPTANCE_MATRIX (FR-37 sebagian), IMPLEMENTATION_PLAN (E4), ADR-022, spec E4 (7.1, 7.2, 7.4, 7.6, 10.1, 10.3 dan baris V7 mengikuti yang dibangun), contoh `gateway-cache.json` dan `gateway-demo.json` (29 policy).
- Status bukti: unit, kontrak Pingora, E2E lokal, test managed dengan PostgreSQL lokal dan soak 40 dan 70 detik dijalankan di macOS (build debug). Di CI Linux amd64 dan arm64 semua workflow lulus pada commit `e7d61f7`, termasuk test overhead entri dan soak cache pada job Package dengan pemeriksaan rss/fd. Belum dijalankan: benchmark (pengukuran performa ditunda, jadi tidak ada angka performa) dan soak 24 jam.

## K1a — inti distributor — 28 Desember 2026

- `python/distributor-core` (paket `gateway-distributor`, import `gateway_distributor`): server stream `Connect` yang diekstrak dari control plane supaya controller Kubernetes (K1c) dapat memakainya tanpa `psycopg`, `fastapi` dan `PyJWT`. Isinya: `server` (listener mTLS gRPC, health, handler stream, opsi server), `sessions`, `snapshot` (`SetSnapshot` dengan pin secret, `SetView`), `identity`, `health`, empat interface (`SnapshotSource`, `NodeRegistry`, `StatusSink`, `SourceGate`) dan `SecretProvider` opsional, serta `testing` (pengganti in-memory untuk tes). Bundle secret: snapshot membawa pin, nilai dibuka oleh `SecretProvider` hanya saat pesan dibuat, dan stream di bawah TLS 1.3, versi yang di-revoke dan provider yang tidak ada ditahan dengan `held_reason` yang sama seperti sebelumnya.
- Dua opsi baru yang tidak dipakai control plane: `SourceGate` (`not_leader` dan `source_unhealthy` pada `Hello` dan pada setiap tick heartbeat) dan heartbeat pertama segera setelah `Hello` diterima; keduanya mati secara default, jadi tidak ada perubahan perilaku bagi pengguna.
- Kode proto hasil generate kini hanya punya satu salinan, `python/distributor-core/src/gateway_distributor/proto/`, dibuat oleh satu skrip, `python/distributor-core/scripts/gen_proto.sh` (menggantikan `python/control-plane/scripts/gen_proto.sh`); langkah drift di `control-plane.yml` memeriksanya. Nama file di dalam descriptor berubah (`gateway_distributor/proto/...`), jadi konstanta `DESCRIPTOR_SHA256` di `python/control-plane/tests/test_proto.py` berubah; skema kabel tidak berubah, dan `python/distributor-core/tests/test_proto.py` membuktikannya dengan nilai lama.
- Control plane memasang paket saudara itu setelah lock file (`pip install --no-deps --no-build-isolation -e ../distributor-core`) di `control-plane.yml`, `managed-console.yml` dan `nightly.yml`; filter path `control-plane.yml` dan `managed-console.yml` memuat `python/distributor-core/**`; `control-plane.yml` menjalankan test inti tanpa database.
- Suite test control plane berjalan tanpa perubahan selain import; daftar file yang berubah importnya ada di riwayat commit slice ini. Jalur import lama (`gateway_control.proto`, `gateway_control.distributor.identity`, `.health`, `.sessions`) tidak punya alias lagi.
- Control plane yang dipasang dari checkout membutuhkan satu perintah tambahan setelah instalnya sendiri: `pip install --no-deps --no-build-isolation -e ../distributor-core`. Tanpa itu `import gateway_control` melempar `ModuleNotFoundError` yang pesannya menyebut perintah tersebut, dan perintah `gateway-control` (kini `gateway_control_entry:main`) mencetaknya sebagai satu baris di stderr lalu keluar dengan kode 4 (0 sampai 3 sudah dipakai perintahnya). Lingkungan yang sudah dipasang sebelum K1a menjalankan `pip install --no-deps --no-build-isolation -e .` sekali lagi, karena skrip perintahnya dibuat saat instal. README `python/control-plane` dan `python/managed-console` mencantumkannya.

## CI: pemindaian image gateway — 28 Desember 2026

- `.github/workflows/package.yml`: setelah langkah "Container test", job Package (amd64 dan arm64) memindai image gateway yang baru dibangun dengan Trivy, memakai action, versi dan pengaturan yang sama persis dengan image controller di `controller.yml` (severity HIGH,CRITICAL, `ignore-unfixed`, exit code 1, keluaran tabel). Temuan HIGH atau CRITICAL yang sudah punya perbaikan menggagalkan Package, dan karena `release.yml` memanggil `package.yml`, juga menggagalkan rilis. Permission tetap `contents: read` dan semua action tetap terpin dengan SHA; filter path sudah mencakup `deploy/**` (termasuk `Dockerfile.gatewayd`) dan `package.yml`.
- `docs/runbooks/release.md`: daftar isi run Package pada rilis kini menyebut pemindaian image gateway beserta akibatnya. Sebelumnya hanya image controller yang dipindai.
- Status bukti: Docker dan action tidak dijalankan secara lokal; hanya sintaks YAML yang diperiksa. Bukti satu-satunya adalah run Package di CI untuk amd64 dan arm64.

## Rilis v0.2.0 — 28 Desember 2026

- Catatan rilis `docs/releases/v0.2.0.md` ditulis final (judul `# ZAAF Gracia v0.2.0`, tanpa teks draf): isi rilis (M2: C1, C2, C3a, C3b, C4a sampai C4d, U3m-a sampai U3m-c, E2a, ditambah E3, E1a dan E1b), instalasi, upgrade dari v0.1.0, perubahan perilaku, batas yang diketahui dan tabel bukti. Pernyataan jumlah kapabilitas dikoreksi menurut kode (`apps/gatewayd/src/serve.rs`): 19 nama pada node standalone (v0.1.0: 11) dan 20 pada node managed, yang menambah `secret_bundle`.
- Batas yang dicatat apa adanya: audit aksesibilitas manual (NFR-11) untuk console belum dikerjakan seorang pun, sign-in diuji hanya terhadap penyedia identitas tiruan, profil latensi plugin Python (p95 dan p99) dan semua anggaran performa lain tidak diukur, serta uji pengguna (NFR-01), soak 24 jam (NFR-10) dan baseline 1.000 req/s (NFR-02/03) tetap tidak diukur.
- Versi workspace di `Cargo.toml` dan `Cargo.lock` menjadi 0.2.0; contoh versi di `deploy/package.sh` dan `deploy/Dockerfile.gatewayd` disesuaikan.
- IMPLEMENTATION_PLAN: kotak C1 dan C2 dicentang, masing-masing dengan penunjuk bukti (test dan PR). Di C1, fungsi `validate_draft` dan `publish_draft` dan validator stdin/stdout berbentuk endpoint Admin API dan file sementara menurut spec C1 §13, dan test source ownership berjalan di C2. Kotak milestone lain tidak diubah.
- Diselaraskan: README (lencana, subjudul, Quick start, baris status C1, Roadmap, Limits), OPERATIONS (batas yang diketahui), runbook rilis.

## Image gateway: upgrade paket base — 28 Desember 2026

- `deploy/Dockerfile.gatewayd`: tahap akhir kini menjalankan `apt-get upgrade` dari pocket keamanan Ubuntu sebelum memasang `ca-certificates` dan `libssl3t64`, dengan alasan dan gaya komentar yang sama seperti `deploy/Dockerfile.controller` (base image tetap terpin dengan digest, daftar apt tetap dihapus). Sebabnya: pemindaian image controller menemukan temuan HIGH yang sudah punya perbaikan di base yang sama (libc6/libc-bin, login/passwd), dan image gateway memakai digest dan paket yang sama.
- Hanya `Dockerfile.gatewayd` dan `Dockerfile.controller` yang ada di `deploy/`; tidak ada Dockerfile lain. Tidak ada tes yang menegaskan daftar paket atau ukuran image: `deploy/tests/container-smoke.sh` (langkah "Container test" di `package.yml`) memeriksa uid, kesehatan, reload dan shutdown. Belum ada workflow yang memindai image gateway.
- Status bukti: Docker tidak dijalankan secara lokal; bukti satu-satunya adalah langkah "Container test" di CI untuk amd64 dan arm64.

## K1b — 28 Desember 2026

- Kerangka controller Kubernetes (K1b): `python/controller` (`gateway_controller`: settings, klien REST Kubernetes tipis, informer dengan list/watch/410/relist dan batas store, antrean kunci dengan deduplication dan retry ber-backoff, leader election dengan Lease yang dilepas saat shutdown, health, metrik) dan kontrak `contracts/config/controller-v1alpha1.schema.json` (hanya kunci yang dipakai K1b; `classes` dan `pods` menyusul di K1c). Belum ada reconcile, ledger, class claim, stream node maupun status: itu K1c; manifest dan suite `kind` adalah K1d.
- `deploy/Dockerfile.controller` (image runtime tanpa pip dan alat uji, base image terpin dengan digest), `examples/kubernetes/controller-config.json` dan `.github/workflows/controller.yml` (test dengan fake API server, build image dan pemindaian image).
- Status bukti: 173 test dijalankan di macOS dengan Python 3.12 terhadap fake API server. Job `controller` di `controller.yml` lulus di CI Linux; pemindaian image pada run pertama gagal pada temuan base image, dan setelah tahap akhir Dockerfile meng-upgrade paket base, job `image` lulus seluruhnya (termasuk pemindaian) pada commit `710cc8a`. Perilaku terhadap API server Kubernetes nyata belum dijalankan; lihat `docs/evidence/kubernetes-k1b/README.md`.

## E2a — 28 Desember 2026

- Secret write-only per deployment set: endpoint admin `/deployment-sets/{id}/secrets` (buat, tambah versi, retire, revoke, hapus, daftar metadata), nilai dienkripsi dengan envelope (data key per versi dibungkus key-encryption key dari file `secrets.keks`) dan tidak pernah dikembalikan, ditulis ke log atau audit. Perintah baru `gateway-control rewrap-secrets [--dry-run]` untuk rotasi key. Migrasi `0004_secrets.sql` (tanpa down-migration).
- Listener HTTPS dapat menamai sertifikat dan key dengan `tls.certificate_ref` dan `tls.private_key_ref`; publish mem-pin versi secret per revision (dan menolak secret yang jenisnya tidak cocok dengan referensinya), snapshot membawa bundle dan `secrets_sha256` (field proto 9), dan node dengan kapabilitas `secret_bundle` memeriksanya (kode NACK `SECRET_*`), menyimpannya hanya di memori, dan mengganti sertifikat untuk handshake berikutnya tanpa restart. Node standalone menolak referensi dengan `CAPABILITY_UNAVAILABLE`.
- Node managed terhubung ke distributor dengan TLS 1.3 sebagai minimum; distributor tidak mengirim snapshot ber-secret lewat stream yang bukan TLS 1.3 (`held_reason: "tls_version"`) dan tidak mengirim versi yang di-revoke (`held_reason: "secret_revoked"`).
- Hardening proses: flag dumpable dimatikan pada node dan pada proses Python `serve`, `distributor` dan `rewrap-secrets`; `LimitCORE=0` pada unit gateway; dua unit contoh baru `deploy/vm/gateway-control.service` dan `gateway-distributor.service` (tidak dipasang `install.sh`); `deploy/tests/units-hardening.sh` memeriksa baris hardening (nilai terakhir yang berlaku).
- Test: `tests/integration/test_secret_bundle.py` (node nyata, rotasi tanpa restart, versi yang di-revoke tidak pernah dikirim, canary redaksi pada semua output) dan `tests/test_secret_*.py`, `tests/test_rewrap.py`, `tests/test_harden.py` pada control plane; CI (`control-plane.yml`, `rust.yml`, `package.yml`) diperluas.
- Status bukti: run CI pertama (PR 26, commit 9f24c51, 28 Desember 2026) lulus di semua workflow: test Rust di Linux amd64 dan arm64 (termasuk cabang `prctl`), control plane dengan PostgreSQL 17 (termasuk test dumpable Linux), test end-to-end managed termasuk `test_secret_bundle.py`, dan `units-hardening.sh` di workflow Package; angka dan id run di `docs/evidence/credentials-e2a/README.md`.
- Diselaraskan: OPERATIONS, runbook managed (bagian 14a), README, README control plane, TECHNICAL_DESIGN (§8), PROJECT_STRUCTURE, spec E2 (keputusan D-D, D-H, D-I) dan rencana E2a; bukti di `docs/evidence/credentials-e2a/`. Setelah run CI pertama lulus, kotak secret bundle di IMPLEMENTATION_PLAN dicentang dan baris "Implemented (E2a)" pada README berlaku.

## U3-managed, bagian c — 26 Desember 2026

- Console managed kini punya operasi rollout dan step-up: halt (publisher), force promote dengan konfirmasi ketik nama set (admin), rollback ke revisi dengan opsi mengganti draft (admin), editor kebijakan rollout (admin) dan "Skip canary" pada publish (admin), semuanya dengan rekonsiliasi saat jawaban hilang. Step-up IdP (`prompt=login`, `max_age=0`, `auth_time` paling lama 60 detik, `sub` sama) menjaga force promote, publish immediate, rollback dan kebijakan; dikonfigurasi lewat `step_up.enabled` dan `step_up.window_seconds`. Console server menambah empat route ke allow-list dan `GET /auth/step-up`. Rollout yang halted tetap di-poll tiap 5 detik. Uji skenario nyata memakai distributor, node skrip dan satu node `gatewayd` asli. Panduan uji aksesibilitas manual (NFR-11) ada di `docs/evidence/console-u3-managed/README.md`; ujinya belum dijalankan.
- Diselaraskan: OPERATIONS, README console server dan web console, PROJECT_STRUCTURE, IMPLEMENTATION_PLAN, ACCEPTANCE_MATRIX, WEB_CONSOLE_DESIGN; bukti browser di `docs/evidence/console-u3-managed/`.

## C4d, bukti Linux pertama — 26 Desember 2026

- Run CI pertama pada commit `a1b38cc` (PR draft 23, 25 Desember 2026) lulus dan dicatat di `docs/evidence/python-plugin-c4d/README.md` (id run dan nama langkah, tanpa log): workflow Package (`plugin-smoke.sh` dan `plugin-managed-smoke.sh`, amd64 dan arm64), workflow plugin-server (422 test lulus, 2 dilewati; `test_linux_boundary.py` sebagai root, 2 lulus, amd64 saja) dan workflow Rust, control-plane dan console (amd64; Rust juga arm64).
- Kotak batas credential pada C4 di IMPLEMENTATION_PLAN dicentang. Kotak E2E dengan p95/p99 tetap kosong.
- Diselaraskan: ACCEPTANCE_MATRIX (FR-19), OPERATIONS ("What has been checked"), PROJECT_STRUCTURE, rencana C4d (status bukti pada ADR). Belum ada: profil latensi di VM lab per arsitektur, skenario C, D dan E, soak 24 jam; FR-19 tetap belum lengkap.

## U3-managed, bagian b — 24 Desember 2026

- Console managed kini bisa mengedit draft (editor yang sama dengan console lokal, autosave dengan `If-Match`), validasi dengan `gatewayd` control plane, review diff pointer terhadap revisi saat ini, publish canary-only, "Use as draft", "Compare with draft" dan "New deployment set" (global admin). Console server menambah lima route ke allow-list (buat set, baca dan simpan draft, validate, publish). Rollback, publish immediate, halt, promote, kebijakan rollout dan step-up dibuat kemudian di U3m-c (bagian c di atas).
- Diselaraskan: OPERATIONS, README console server dan web console, PROJECT_STRUCTURE, IMPLEMENTATION_PLAN, ACCEPTANCE_MATRIX; bukti browser di `docs/evidence/console-u3-managed/`.

## C4d — 24 Desember 2026

- Node managed memakai plugin Python (C4d): snapshot dengan `plugin_servers` kini diterima bila setiap `socket_path` berada di dalam `files.allowed_roots` (`PATH_NOT_ALLOWED` pada `/spec/plugin_servers/N/socket_path` bila tidak); socket admin node ditolak walau di dalam root. Kode sementara `PLUGIN_MANAGED_UNSUPPORTED` dihapus (tidak pernah dirilis). Handshake D7 berjalan pada snapshot pertama, cache dan snapshot berikutnya; `PLUGIN_UNAVAILABLE` dan `PLUGIN_INVALID` tetap NACK permanen sehingga canary tanpa server menghentikan rollout.
- Packaging: `install.sh --managed --with-python-plugins` memasang unit plugin dan drop-in `gatewayd-managed.service.d/python-plugins.conf`; `gateway-plugin.service` memakai `RuntimeDirectoryPreserve=yes`; `uninstall.sh` kini juga menghapus `gatewayd-managed.service` dan drop-in-nya.
- Test: `tests/integration/test_python_plugin_managed.py` (fake control plane dan satu rollout dengan control plane nyata), test `PATH_NOT_ALLOWED` di `test_distribution.py`, `deploy/tests/plugin-managed-smoke.sh` dan perluasan `install-managed-dryrun.sh`. Skrip `tests/performance/plugin_profile.py` (skenario A sampai E, spec C4 §16) dengan test helper `tests/integration/test_plugin_profile.py`.
- Diamandemen: spec C4 §5.4, §9.2 (batas `Describe` 1 MiB), §11.1, §12 (restart offline menunggu dan SIGHUP, bukan exit 3) dan bagian baru 23 (yang juga mencatat penyimpangan profil dari §16); baris 10 tabel E1; TECHNICAL_DESIGN §12 dan §17; ADR-020 dan ADR-021; OPERATIONS, runbook `python-plugins.md` (bagian 8) dan `managed.md`, README, PROJECT_STRUCTURE, IMPLEMENTATION_PLAN, ACCEPTANCE_MATRIX (FR-19).
- Status bukti: `docs/evidence/python-plugin-c4d/` belum ada; folder itu dibuat saat hasil Linux pertama dicatat. Hasil itu datang dari run CI pertama workflow Package (`plugin-smoke.sh` dan `plugin-managed-smoke.sh`, amd64 dan arm64) dan workflow plugin-server (`test_linux_boundary.py`), yang belum pernah dijalankan di Linux; hasilnya dicatat lulus maupun gagal. Profil latensi per arsitektur dan skenario yang lebih panjang tetap membutuhkan run di VM lab. Sebelum itu FR-19 dan dua kotak C4 yang belum dicentang tetap belum lengkap: kotak batas credential (menunggu `test_linux_boundary.py` dan `plugin-smoke.sh` lulus di Linux) dan kotak E2E dengan profil p95/p99.

## C4c — 21 Desember 2026

- Plugin server Python (C4c): paket `python/plugin-server` kini berisi server gRPC (`gateway_plugin_server`: konfigurasi, limits, loader dengan validasi manifest, socket Unix 0660 yang diverifikasi, `Describe` dan `Execute`, watchdog `sd_notify`) dan SDK `gateway_plugin_sdk` (`Request`, `Continue`, `Reject`, `Mutation`, `@before_upstream`). Handler wajib `async`; plugin dimuat sekali saat start dan ditolak bila berupa symlink atau dapat ditulis grup/others.
- Kontrak baru `contracts/config/python-plugin-v1.schema.json`; plugin referensi `plugins/python/{add-header,tier}`.
- Packaging: unit `gateway-plugin.service` ber-hardening (`Type=notify`, `WatchdogSec=10`, tanpa capability, `AF_UNIX` saja), drop-in `gatewayd.service.d/python-plugins.conf`, opsi `install.sh --with-python-plugins` (venv per rilis dari lock ber-hash, pemeriksaan plugin sebelum `current` berpindah), `uninstall.sh` yang hanya menghapus yang dipasangnya, dan runbook `docs/runbooks/python-plugins.md`. Node managed menolak opsi ini sampai C4d.
- Test: `tests/integration/test_python_plugin_real.py` menjalankan skenario C4b terhadap server nyata (fault 10 dan 11 hanya di Linux root), `deploy/tests/plugin-smoke.sh` menguji instalasi di host Linux, dan CI (`plugin-server.yml`, `rust.yml`, `package.yml`) diperluas.
- Status bukti: server, loader, watchdog (logika), paket dan skenario E2E dijalankan di macOS saja. Perilaku systemd nyata (`Type=notify`, `WatchdogSec`, urutan `InaccessiblePaths`), test batas credential `SO_PEERCRED`, `plugin-smoke.sh` dan filter path CI baru belum dijalankan di Linux; hasilnya dicatat di changelog ini dan pada checkbox IMPLEMENTATION_PLAN setelah run Linux pertama.
- Diselaraskan: OPERATIONS, README, PROJECT_STRUCTURE, IMPLEMENTATION_PLAN, ACCEPTANCE_MATRIX (FR-19, bukti belum lengkap sampai C4d), README `examples/standalone`, ADR-020. Dokumen desain teknis (§12, §17) dan baris tabel E1 tidak diubah; keduanya bergerak bersama C4d.

## U3-managed, bagian a — 21 Desember 2026

- Tambah `python/managed-console` (`zaaf-console-managed`: OIDC code flow + PKCE, session in-memory, forwarder allow-list ke control plane) dan view managed read-only di `apps/web-console` (sets, state fleet, revisi, rollout, policy, node, activity, My access). Publish, rollback, kebijakan rollout, buat set dan step-up (U3m-b/c) belum ada.
- Diselaraskan: IMPLEMENTATION_PLAN U3/U4, PROJECT_STRUCTURE, OPERATIONS, WEB_CONSOLE_DESIGN §8, spec U3 lokal (pointer X2), ACCEPTANCE_MATRIX (bukti), README control plane. Bukti browser terpisah dari konsep di `docs/evidence/console-u3-managed/`.

## C4b — 17 Desember 2026

- Klien runtime plugin Python (C4b): `gatewayd` memanggil plugin server lewat Unix socket (gRPC `gateway.plugin.v1`) dengan koneksi persisten, batas in-flight dan antrean per server, deadline per panggilan, circuit breaker, validasi output (header milik plugin saja, reject terbatas) dan mode fail-closed/fail-open per entri. `serve` dan reload memverifikasi server (`PLUGIN_UNAVAILABLE`, `PLUGIN_INVALID`); `CAPABILITY_UNAVAILABLE` untuk plugin Python dihapus.
- Observability: outcome access log `rejected` dan `bypassed`, field `plugin_id`, `plugin_error`, `stage_ms.plugin`; metrik `plugin_bypassed_total`, `plugin_rejections_total`, `plugin_call_seconds` dan metrik per server (`plugin_server_up`, `plugin_circuit_state`, dan lainnya); `/v1/status` menampilkan `python_plugins`.
- `gatewayd check --probe-plugins` (D11); `gatewayd` mengiklankan capability `python_plugins` (19 nama). Node managed menolak snapshot dengan `plugin_servers` (`PLUGIN_MANAGED_UNSUPPORTED`) sampai C4d.
- Pemutusan koneksi klien tidak membatalkan panggilan plugin yang sedang berjalan; panggilan dibatasi `deadline_ms` (paling lama 1000 ms) serta batas in-flight dan antrean server.
- Test: fake server Python di `tests/integration/plugin_servers.py`, skenario E2E di `tests/integration/test_python_plugin.py`, dan test integrasi Rust `crates/gateway-runtime/tests/python_plugin.rs` (dijalankan CI dengan `--ignored`).

## C4a — 16 Desember 2026

- Kontrak plugin Python (C4a): `plugin.proto` menambah `MUTATION_OPERATION_APPEND` dan RPC `Describe`; `proto-gen` kini menghasilkan pohon Rust plugin dan `python/plugin-server` menghasilkan pohon Python (keduanya di-commit, drift diperiksa CI).
- Schema `native-v1alpha1` menambah `plugin_servers` dan bentuk plugin `kind: "python"`; `check`/`explain` menampilkan server dan plugin Python secara statis; klien runtime untuk memanggil plugin server ditambahkan pada C4b (lihat di atas). Contoh `examples/standalone/gateway-python.json`.
- Kasus paritas konfigurasi plugin (`contracts/config/test-vectors/plugin-config-parity-v1.json`) dipakai bersama oleh schema JSON dan parser Rust; kasus yang vonisnya berbeda wajib menuliskan alasannya.

## C3b — 15 Desember 2026

- Node managed (C3b): disk cache snapshot terakhir yang di-ACK beserta state fencing, tunggu CP 15 detik saat start lalu cache, batas staleness opsional per deployment set (503 `config_stale`, readiness `snapshot_stale`), `files.allowed_roots` (`PATH_NOT_ALLOWED`), endpoint readiness HTTP opsional dan unit `deploy/vm/gatewayd-managed.service`.
- Runbook baru `docs/runbooks/managed.md` (instalasi node, rollout dan rollback, outage CP, restart tanpa CP, rotasi sertifikat, pindah set, restore dan fence, cache, health check LB, troubleshooting, contoh curl).
- `docs/OPERATIONS.md` §Managed mode dan Known limitations; TECHNICAL_DESIGN §8/§11/§22: tanpa TTL route default, secret hanya file yang di-mount (bundle CP pindah ke E2); IMPLEMENTATION_PLAN C3 checkbox 3, E2 dan U4.
- CI: `nightly.yml` (outage CP 30 menit, timeline sebagai artifact); dependency E2E terkunci dengan hash di `tests/integration/requirements.lock`.

## v0.4 — 12 Desember 2026

- Review empat vendor Kong/Tyk/Apigee/Traefik menggunakan primary docs, membedakan product families/OSS/commercial/add-ons; tidak mengklaim benchmark atau feature parity.
- Tambah FR-58–85, NFR-17–21 dan R1–R8: **85 FR/21 NFR (106 total), 44 task**. BC-09–14 mencatat discovery portal/catalog/governance/GraphQL/events/AI/plugin ABI.
- Exact menu **Reverse Proxy & Ingress Controller** +12 submenu; API Routes/HTTP Routers dan Upstreams/Services memakai shared IDs/source/validator/runtime. Palette ungu/DT Flow tetap sama; belum UI yang beroperasi.
- Provider bundle/authority, file watch, Docker/Swarm, Ingress/IngressClass/EndpointSlice, Gateway API profiles/extension, middleware/service graphs, forward auth, cert automation, transport, safe retry, TCP/UDP/QUIC/gRPC-Web serta source topology mempunyai capability/test gates masing-masing.
- Monotonic restrictive dependency denial melindungi revoke dari invalid unrelated object; multi-provider tidak menjadi dual writer. Cert HA tidak memakai shared acme file; L4/QUIC tidak diwarisi F1 HTTP probes. M1 tetap baseline semula.
- PRD/roadmap/technical/acceptance/UI/index/ADR/references/module handoffs sinkron; runtime/contracts fixtures tetap tidak diubah. Checker task vocabulary kini termasuk R.

## v0.3 — 12 Desember 2026

- Dua screenshot tambahan (S7/S8) ditelusurkan per item pada SCREENSHOT_COVERAGE_V0.3.md. Fungsi inti yang sudah ada tetap dipakai; gap vendor menjadi profile requirement tanpa klaim AWS parity otomatis.
- Tambah FR-41–57 dan NFR-13–16: **57 FR/16 NFR**, total73 requirement. Tambah E7–E13: total36 task. Burst lokal V4/FR-07 diperjelas; tidak mengubah implementation/schema sekarang.
- Environment/promotion: artifact immutable, reviewed target mapping, secret/capability preflight, approvals/ETag, audit/canary/ACK, K8s source owner dan rollback generation baru.
- Consumer usage plans/quota: stable identity, UTC day/month, atomic authoritative admission, rate/burst scope, rotation/scale/restart tidak reset quota; 429 budget vs503 unavailable; strict durability/fencing/fail-closed.
- Operations+: data/control plane HA, failure-domain/LB/readiness/warm-up/drain, leader/DB fencing, HPA min/max/stabilization dan VM external-scaler lifecycle. NFR target lab, bukan SLA.
- E10–E13 mencakup IAM-aware/Cognito/Lambda+SQS/CloudWatch, OpenAPI export+TS/Python client SDK, WAF+JSON body transform, dan hosted/metering opsional setelah v1.0.
- BC-03/04 dan sebagian BC-07 dipromosikan ke requirement; sisa backlog masih E6. UI, README, struktur, references, ADR, roadmap dan acceptance diperbarui. Bukti runtime historis tetap tidak diubah.

## v0.2 — 12 Desember 2026

Permintaan pengguna: perbarui seluruh dokumen dengan UI/UX terbaru, konsep desain, color palette dan DT font; pelajari enam poster dan tambahkan feature/capability yang belum ada pada PRD.

### Produk dan fitur

- PRD naik dari 24 FR/10 NFR menjadi **40 FR/12 NFR**; 16 FR dan dua NFR baru.
- Tambahan: console/design system, semantik HTTP/error, CORS, transform/version routing, request limits, API key lifecycle, opaque-token/IdP integration, coarse authz, IP/CIDR, client mTLS, health/breaker, cache lokal, analytics integrations, OpenAPI dan interoperability guides.
- FR-06 diperkuat untuk JWT algorithm/key/type verification dan batas revocation. Delapan BC mencatat Basic legacy, signatures, WAF, distributed quota, translation, BFF, portal dan shared cache untuk studi E6.
- M1 tetap standalone pertama; M1.1/M2-extension adalah tranche opt-in setelah dependensi, bukan tanggal komitmen atau gate M1 tambahan untuk semua fitur.
- 52 requirements dipetakan pada acceptance matrix; task U1–U4 dan E1–E6 membawa total task menjadi 29. Checker task vocabulary diperluas agar U/E ikut diverifikasi.

### UI/UX

- Arah aktif: sidebar ungu gelap, workspace lavender terang, kartu putih, tabel/detail dan DT Flow 400/500/600/700.
- Konsep v2 disertakan dalam project. Design system memuat palet, hierarchy font, spacing/radius, komponen/state, responsive, accessibility dan font-loading gates.
- UI draft/active/ACK, preview/disconnected, capability-gating dan K8s read-only diperjelas. Tidak ada fake telemetry atau apply sukses pada konsep.
- File font lokal tidak dibundel sebagai binary open-source; gambar konsep tidak diklaim sebagai bukti font aktual.

### Dokumen yang diselaraskan

README dan indeks, PRD, gap analysis, technical design, implementation plan, acceptance matrix, project structure, references, ADR, UI/UX/design system, current module/deploy/test/example README serta progress pointer. Historic task reports/artifacts tetap mempertahankan hasil yang tercatat.

### Koreksi semantik

If-Match gagal memakai 412, sedangkan konflik domain dapat 409. 304 diperlakukan sebagai conditional response tanpa content; status upstream dipertahankan. JWT decode bukan verification; OAuth/IdP/access/ID/refresh token dibedakan. Next.js route handler/database bisnis tetap backend, bukan runtime gateway.

### Batas bukti

Tidak menambah implementasi runtime/frontend atau mengklaim ulang pengujian Rust/wire. Schema/proto dan fixture tetap sesuai implementasi yang tersedia; field ekstensi baru belum ditambahkan. Pemeriksaan dokumentasi terbaru dan review konsistensi disimpan di [artifacts](../artifacts/README.md). [Indeks paket](README.md).
