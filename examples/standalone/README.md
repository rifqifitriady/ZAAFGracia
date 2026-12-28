# Contoh standalone

Konfigurasi JSON sudah dapat diperiksa dengan `gatewayd check` dan digunakan oleh `gatewayd explain` untuk pemilihan route offline. `gatewayd serve` menerapkan policy JWT dan limit lokal sejak V4, dan plugin Lua sejak V5. Contoh menargetkan loopback HTTP dan Service echo di port 9000. Route /api mengonfigurasi limit lokal 100 request/detik dengan burst 200. Ini bukan konfigurasi benchmark tanpa policy.

Contoh Lua menyelesaikan plugin_root relatif terhadap lokasi file konfigurasi. Bundle add-header hanya mengubah header x-gateway. Plugin dibatasi sandbox (budget 10 ms, 100 000 instruksi, 8 MiB; panggilan library string/tabel dibatasi ukuran dan biayanya; `string.dump`, `pack`, `packsize` dan `unpack` dihapus); lihat bagian Lua di README utama untuk batas lengkap dan ukuran `max_in_flight` terhadap `threads + queue_capacity`. Direktori /run/gateway harus disiapkan operator/installer sebelum runtime dimulai; untuk pengembangan non-root ubah admin.socket_path ke direktori pribadi yang dapat ditulis (mode 0700 atau 0750; direktori yang dapat ditulis semua pengguna ditolak) dan jalankan `gatewayd reload --socket PATH` atau `gatewayd status --socket PATH` dengan path yang sama (V8 menyertakan contoh pengembangan).

Untuk produksi, bind/TLS/certificate dan batas resource harus ditetapkan operator; template ini tidak membuka trafik publik.

Contoh gateway-jwt.json memakai issuer/JWKS pada domain dokumentasi example.test. Ganti dengan IdP dan audience yang Anda kelola saat implementasi; checker paket tidak menghubungi IdP atau memverifikasi token.

## Sinkronisasi dokumentasi — 12 Desember 2026

Contoh saat ini tetap sesuai schema V1. Konsep UI v2 menggunakan echo-route/echo/rate-limit dengan label configuration example. Field CORS/API-key/cache/OpenAPI belum ditambahkan karena E1–E5 belum diimplementasikan.

Lihat [PRD terbaru](../../docs/PRD.md), [UI/UX](../../docs/ui/WEB_CONSOLE_DESIGN.md), [palette/font/design system](../../docs/ui/DESIGN_SYSTEM.md) dan [rencana implementasi](../../docs/IMPLEMENTATION_PLAN.md). Requirement baru masih planned.

## gateway-minimal.json — contoh yang dapat di-`serve` (V5)

`gatewayd serve` pada V5 menjalankan semua contoh di direktori ini, termasuk listener HTTPS, upstream TLS, policy JWT (RS256), limit lokal dan plugin Lua. `gateway-minimal.json` adalah contoh paling sederhana yang dapat di-`serve`: listener HTTP 127.0.0.1:8080, route `api.localhost` + `/api`, upstream 127.0.0.1:9000. `gateway.json`, `gateway-jwt.json` dan `gateway-lua.json` juga dapat di-`serve`; route JWT menjawab 503 `jwks_unavailable` sampai `jwks_url` berhasil diambil, tetapi hanya untuk request yang membawa token Bearer; request tanpa token mendapat 401 lebih dulu (domain example.test pada contoh tidak dapat dihubungi). `gateway-lua.json` mengikat limit `ip-limit` dan plugin `add-gateway-header`; plugin berjalan setelah routing dan policy route, sehingga request yang ditolak policy (401, 429 atau 503) tidak pernah menjalankan plugin. Bundle plugin dibaca saat startup dan pada setiap reload: file yang tidak ada atau tidak bisa dibaca menghasilkan `PLUGIN_UNAVAILABLE` (exit 3); manifest, skrip atau `config` plugin yang tidak valid menghasilkan `PLUGIN_INVALID` (exit 1). `telemetry.metrics_address`, `telemetry.log_level` dan `timeouts.total_ms` diterapkan sejak V7; `admin.socket_path` dibuka oleh `serve` sejak V6a (jika path-nya sudah dipakai proses lain atau berupa file biasa, `serve` berhenti dengan `ADMIN_UNAVAILABLE`, exit 3). File sertifikat dan kunci listener dibaca saat startup (rotasi sertifikat memerlukan restart; `ca_file` upstream dibaca ulang pada setiap reload): file yang tidak ada atau tidak bisa dibaca menghasilkan `TLS_UNAVAILABLE` (exit 3); PEM rusak, kunci yang tidak cocok atau sertifikat listener kedaluwarsa menghasilkan `TLS_INVALID` (exit 1).

Saat startup, port listener diperiksa dan ditahan sampai tepat sebelum Pingora melakukan bind. Alamat listener yang sudah dipakai atau saling tumpang tindih (misalnya 0.0.0.0:P bersama 127.0.0.1:P) gagal dengan `LISTENER_UNAVAILABLE` dan exit code 3. Setelah semua listener menerima koneksi TCP, gateway mencatat satu baris `{"event":"ready"}` (maksimal 35 detik; jika tidak, `LISTENER_UNAVAILABLE` dan exit code 3).

Batas policy V4: limit lokal berlaku per node, bukan kuota cluster; bucket `jwt_subject` dipisah per policy dan subject. Key JWKS yang dicabut tetap dipercaya sampai fetch berikutnya berhasil, dan fetch ulang dimulai pada `min(refresh_seconds, 3/4 · max_stale_seconds)`. `jwks_url` harus memakai nama DNS (bukan IP atau host numerik). Token diambil hanya dari tepat satu header `Authorization: Bearer` (ASCII yang terlihat saja; beberapa header atau nilai lain menghasilkan 401), paling banyak 8192 byte; `sub` wajib ada, tidak kosong, paling banyak 256 byte dan tanpa karakter kontrol. Batas 100 000 key per policy adalah 16 shard × 6 250, sehingga key baru bisa mendapat 429 lebih awal; key `client_ip` adalah alamat lengkap (IPv6 tidak dikelompokkan per /64). Field access log `jwt_policy` berisi id policy JWT yang memvalidasi token, selain itu null (juga null pada 401, 503 dan 429). Penjelasan lengkap ada di [README utama](../../README.md).

Contoh Python (C4a): `gateway-python.json` mendefinisikan satu plugin server (`plugin_servers`, socket Unix `/run/gateway-plugin/enrich.sock`) dan dua plugin `kind: "python"` yang diikat ke route `echo-route`. `gatewayd check` dan `gatewayd explain` menerimanya secara statis tanpa membuka socket; `gatewayd serve` memanggil plugin server lewat gRPC di socket Unix itu; ia membuka socket dan melakukan handshake `Describe` saat start (D7), jadi tanpa plugin server yang berjalan di `/run/gateway-plugin/enrich.sock` serve berhenti dengan `PLUGIN_UNAVAILABLE` (exit 3, pointer `/spec/plugin_servers/0/socket_path`). Server dan SDK Python ada di `python/plugin-server` (C4c, lihat paragraf berikut); node managed memakai plugin server yang sama bila `socket_path`-nya berada di dalam `files.allowed_roots` pada bootstrap (C4d, lihat `docs/runbooks/python-plugins.md`, bagian 8).

Plugin `add-header` dan `tier` yang dipakai `gateway-python.json` ada di `plugins/python/` dan dijalankan oleh plugin server (`python/plugin-server`, C4c): `install.sh --with-python-plugins` memasangnya, mengisi `/etc/gateway-plugin/server.json` dengan `plugin_dir` ke `/opt/zaaf-gracia/current/plugins/python` dan menyalakan `gateway-plugin.service`. Socket `/run/gateway-plugin/enrich.sock` harus sama dengan `socket_path` pada `server.json`. Langkah lengkap ada di `docs/runbooks/python-plugins.md`.

Reload (V6b): reload (`POST /v1/reload`, `gatewayd reload` atau SIGHUP) mempertahankan state yang definisinya tidak berubah: bucket limit lokal dan cache JWKS dari policy dengan `id` dan setelan yang sama yang masih diikat oleh suatu route, serta executor Lua selama daftar bundle dan `lua_executor` sama (perubahan `config` plugin saja tidak mengganti executor). Policy yang berubah mulai dengan bucket penuh atau cache JWKS kosong, dan perubahan bundle atau `lua_executor` memulai executor baru; setiap reset dicatat dengan satu event `state_reset` (`info`, `kind` `rate_limit`, `jwks` atau `lua_pool`) yang mengikuti `telemetry.log_level` dan tidak memiliki metrik. Sebelum generasi dipublikasikan, reload menunggu sampai 5 detik hingga setiap cache JWKS memiliki key yang masih berlaku; bila gagal, route JWT-nya menjawab 503 `jwks_unavailable` sampai key tiba. Satu thread `jwks-refresh` memperbarui semua cache JWKS. Executor Lua yang diganti tetap berjalan selama generasi lama yang memakainya masih ada, sehingga jumlah thread Lua bisa melebihi `lua_executor.threads` selama itu.

Batasan yang diketahui: `timeouts.total_ms` (dan `total_timeout_ms` per route, yang diutamakan; 0 berarti nonaktif) diterapkan sebagai best effort untuk request non-stream: sebelum header respons terkirim hasilnya 504 `deadline_exceeded`, sesudahnya koneksi ditutup, dan batas dapat terlampaui hingga `upstream_header_ms` jika upstream berhenti setelah potongan respons pertama; request stream (header `Upgrade: websocket`, `content-type: application/grpc*` atau `Accept: text/event-stream`) memakai `timeouts.stream_idle_ms` (default 300000) sebagai batas jeda (tidak terkena `total_ms`), sedangkan request lain tetap dibatasi `upstream_header_ms` di antara potongan body dari upstream; SIGINT menghentikan proses seketika (hanya SIGTERM yang melakukan drain); upstream HTTP/2 (h2c) diverifikasi oleh E2E CI di Linux dan secara lokal di macOS arm64. Pakai path absolut untuk `certificate_file`, `private_key_file` dan `ca_file`: path relatif diselesaikan terhadap direktori kerja gatewayd, bukan direktori file konfigurasi. Kedaluwarsa hanya diperiksa untuk sertifikat listener; sertifikat di `ca_file` yang kedaluwarsa gagal saat handshake sebagai `upstream_tls`.

## Metrics, access log dan log level (V7)

Semua contoh memakai `telemetry.metrics_address` `127.0.0.1:9090`. `gatewayd serve` membuka endpoint itu saat startup: `curl http://127.0.0.1:9090/metrics` mengembalikan teks Prometheus 0.0.4 (hanya `GET`, tanpa autentikasi, satu koneksi sekali waktu, batas 2 detik per koneksi). Jika port sudah dipakai, gateway berhenti dengan `METRICS_UNAVAILABLE` (exit code 3); ubah port, atau pakai `127.0.0.1:0` agar sistem memilih port bebas (event `starting` melaporkan alamat yang dipakai). Alamat non-loopback menghasilkan peringatan `METRICS_EXPOSED` karena endpoint tidak memiliki autentikasi.

Setiap request menulis satu baris JSON (schema 1) ke stderr; `telemetry.log_level` memilih baris yang ditulis (`error`: hanya 5xx buatan gateway, `warn`: juga semua respons di luar 2xx/3xx, `info`: semua request, `debug`: menambah field `stream` dan peringatan Pingora). Baris `starting` dan `ready` selalu ditulis. Event reload (`reload`, `state_reset`, `generation_drained`) juga mengikuti `log_level`, sehingga pada `warn` reload yang berhasil tidak dicatat; reload menerapkan `log_level` baru saat konfigurasi dipublikasikan, sedangkan perubahan `metrics_address` memerlukan restart (`RESTART_REQUIRED`). Series metrik untuk route atau backend yang dihapus oleh reload baru dibuang setelah generasi lama yang memakainya di-drain dan dilepas, bukan saat reload. Field `client_ip` adalah data pribadi (NFR-08): retensi log menjadi tanggung jawab operator. Path dicatat tanpa query dan dipotong pada 512 byte; header dan body tidak pernah dicatat. Daftar metrik, field log dan batas kardinalitas ada di [README utama](../../README.md).

## gateway-dev.json — pengembangan lokal tanpa root

`gateway-dev.json` sama dengan `gateway-minimal.json`, kecuali `admin.socket_path` menunjuk ke `/tmp/zaaf-gracia-dev/admin.sock` sehingga `gatewayd serve` dapat dijalankan sebagai user biasa. Buat direktorinya lebih dulu dengan mode 0700 (socket admin menolak direktori induk yang dapat ditulis semua user, seperti `/tmp` itu sendiri):

```bash
mkdir -m 0700 -p /tmp/zaaf-gracia-dev
target/release/gatewayd serve --config examples/standalone/gateway-dev.json
target/release/gatewayd status --socket /tmp/zaaf-gracia-dev/admin.sock
```

Untuk instalasi VM gunakan `deploy/vm/install.sh` (lihat `docs/runbooks/vm.md`); konfigurasi produksi memakai `/run/gateway/admin.sock`.

## gateway-health.json — upstream health (E3)

`gateway-health.json` menambahkan blok `health` pada backend `echo` dengan dua endpoint (127.0.0.1:9000 dan 127.0.0.1:9001):
- probe aktif `GET /healthz` setiap 5 detik (timeout 1 detik; tidak sehat setelah 3 kegagalan, sehat kembali setelah 2 keberhasilan);
- deteksi pasif: eject setelah 5 kegagalan berturut-turut, selama 30 detik yang berlipat ganda hingga 300 detik, dengan 1 request half-open;
- `max_ejected_percent: 50`, sehingga paling sedikit satu endpoint selalu menerima trafik.

Endpoint yang tidak menjawab `/healthz` dengan status 200–399 dianggap tidak sehat. Lihat bagian "Upstream health" di [README utama](../../README.md).

## gateway-edge.json — client IP, IP access dan CORS (E1a)

`gateway-edge.json` memperluas contoh minimal:
- listener `http` mempercayai proxy di `10.0.0.0/8` dan `2001:db8:10::/48` (`client_ip`, header `X-Forwarded-For`, paling banyak 2 hop); dari peer lain, header forwarding diabaikan dan dihapus;
- policy `office-only` (`ip_access`) mengizinkan `127.0.0.0/8`, `::1`, `203.0.113.0/24` dan `2001:db8:ff::/48`, dan menolak `203.0.113.66` (deny selalu menang) dengan 403 `ip_denied`;
- policy `web-app` (`cors`) mengizinkan origin `https://app.example.com` dan `http://localhost:5173` dengan credentials; preflight dijawab gateway sendiri (204 atau 403 `cors_preflight_denied`) dan tidak pernah diteruskan ke upstream;
- rate limit `ip-limit` memakai IP client hasil resolusi.

Coba `gatewayd explain --config examples/standalone/gateway-edge.json --host api.localhost --method OPTIONS --path /api/orders --header "Origin: https://app.example.com" --header "Access-Control-Request-Method: DELETE" --output json`: hasilnya memuat `cors_preflight` dengan `status` 204. Lihat bagian "Client IP, IP access and CORS" di [OPERATIONS](../../docs/OPERATIONS.md).

## gateway-versioning.json — filter route dan routing versi (E1b)

`gateway-versioning.json` memakai host `api.example.com` dan policy JWT `orders-jwt`:
- `orders-v1` dan `orders-v2` memilih versi dari path (`/v1/orders`, `/v2/orders`); masing-masing punya backend dan policy sendiri, dan `url_rewrite` (`replace_prefix_match`) mengubah path ke `/orders`, sehingga upstream tidak melihat versi;
- `orders-v2-header` memilih `/orders` dengan header `api-version: 2` (satu predikat lebih banyak, jadi menang atas rute default pada path yang sama) dan menghapus header itu sebelum diteruskan (`request_header_modifier`); `orders-default` menerima `/orders` tanpa header atau dengan versi yang tidak dikenal.

Rewrite tidak pernah memicu pencocokan rute kedua: policy yang berjalan selalu milik rute yang cocok. Coba `gatewayd explain --config examples/standalone/gateway-versioning.json --host api.example.com --method GET --path '/v2/orders/7?x=1' --output json`: blok `rewrite` memuat `original_target` `/v2/orders/7?x=1` dan `effective_target` `/orders/7?x=1`. Lihat bagian "Route filters and version routing" di [OPERATIONS](../../docs/OPERATIONS.md).

## gateway-demo.json — data contoh yang besar untuk konsol web

`gateway-demo.json` dipakai oleh mode contoh konsol web (`pnpm dev` di `apps/web-console` tanpa API konsol yang menjawab), supaya setiap halaman punya data yang cukup untuk diperiksa: 21 listener, 30 route, 26 upstream, 29 policy, 8 plugin (4 Lua, 4 Python) dan 2 plugin server. Isinya satu skenario per route (toko, katalog, pesanan, pembayaran, pengguna, pencarian, media, WebSocket dan SSE, webhook, gRPC, admin, mitra, API lama, canary dan pemisahan berbobot) dan memakai semua jenis policy, plugin dan filter route yang didukung schema. Semua nama memakai domain example.org, alamat memakai rentang privat atau loopback, dan sertifikat hanya berupa path file; tidak ada kredensial.

File ini lolos `gatewayd check --config examples/standalone/gateway-demo.json` (jalankan dari direktori kerja mana pun; `plugin_root` relatif terhadap lokasi file). Konfigurasi ini adalah contoh tampilan, bukan konfigurasi yang dijalankan: route `staging-orders`, `billing-grpc` dan lainnya menunjuk alamat 10.x yang tidak ada, dan plugin server Python membutuhkan socket di `/run/gateway-plugin`. Contoh kecil `gateway.json` tetap dipakai oleh pengujian, paket dan dokumentasi; jangan menggantinya dengan file ini.

`gateway-cache.json` menunjukkan cache respons lokal (E4a): satu route `GET`/`HEAD` yang terikat policy `catalog-cache` (`ttl` bawaan 60 detik dan maksimum 300 detik, `vary` pada `accept-language`) dan objek `response_cache_store` dengan nilai bawaan. Jawaban upstream yang memakai `Cache-Control: max-age` disimpan dan disajikan ulang; request dengan `Authorization`, `Cookie` atau header di luar daftar tertutup tidak memakai cache. `gatewayd explain --config examples/standalone/gateway-cache.json --host api.localhost --method GET --path /api/items --header "Authorization: x"` menyebut alasan bypass. Lihat bagian Response cache di `docs/OPERATIONS.md`.
