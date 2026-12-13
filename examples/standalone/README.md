# Contoh standalone

Konfigurasi JSON sudah dapat diperiksa dengan `gatewayd check` dan digunakan oleh `gatewayd explain` untuk pemilihan route offline. `gatewayd serve` menerapkan policy JWT dan limit lokal sejak V4. Contoh menargetkan loopback HTTP dan Service echo di port 9000. Route /api mengonfigurasi limit lokal 100 request/detik dengan burst 200. Ini bukan konfigurasi benchmark tanpa policy.

Contoh Lua menyelesaikan plugin_root relatif terhadap lokasi file konfigurasi. Bundle add-header hanya mengubah header x-gateway. Direktori /run/gateway harus disiapkan operator/installer sebelum runtime dimulai; untuk pengembangan non-root ubah admin.socket_path ke direktori yang dapat ditulis.

Untuk produksi, bind/TLS/certificate dan batas resource harus ditetapkan operator; template ini tidak membuka trafik publik.

Contoh gateway-jwt.json memakai issuer/JWKS pada domain dokumentasi example.test. Ganti dengan IdP dan audience yang Anda kelola saat implementasi; checker paket tidak menghubungi IdP atau memverifikasi token.

## Sinkronisasi dokumentasi — 12 Desember 2026

Contoh saat ini tetap sesuai schema V1. Konsep UI v2 menggunakan echo-route/echo/rate-limit dengan label configuration example. Field CORS/API-key/cache/OpenAPI belum ditambahkan karena E1–E5 belum diimplementasikan.

Lihat [PRD terbaru](../../docs/PRD.md), [UI/UX](../../docs/ui/WEB_CONSOLE_DESIGN.md), [palette/font/design system](../../docs/ui/DESIGN_SYSTEM.md) dan [rencana implementasi](../../docs/IMPLEMENTATION_PLAN.md). Requirement baru masih planned.

## gateway-minimal.json — contoh yang dapat di-`serve` (V4)

`gatewayd serve` pada V4 menjalankan konfigurasi tanpa plugin, termasuk listener HTTPS, upstream TLS, policy JWT (RS256) dan limit lokal. `gateway-minimal.json` adalah contoh yang dapat di-`serve`: listener HTTP 127.0.0.1:8080, route `api.localhost` + `/api`, upstream 127.0.0.1:9000. `gateway.json` dan `gateway-jwt.json` juga dapat di-`serve`; route JWT menjawab 503 `jwks_unavailable` sampai `jwks_url` berhasil diambil, tetapi hanya untuk request yang membawa token Bearer; request tanpa token mendapat 401 lebih dulu (domain example.test pada contoh tidak dapat dihubungi). `gateway-lua.json` tetap valid untuk `check`/`explain`, tetapi `serve` menolaknya dengan `CAPABILITY_UNAVAILABLE` sampai V5 (Lua). Field `admin`, `telemetry` dan `timeouts.total_ms` dilaporkan sebagai `NOT_ENFORCED` saat startup. File sertifikat, kunci dan `ca_file` dibaca saat startup: file yang tidak ada atau tidak bisa dibaca menghasilkan `TLS_UNAVAILABLE` (exit 3); PEM rusak, kunci yang tidak cocok atau sertifikat listener kedaluwarsa menghasilkan `TLS_INVALID` (exit 1).

Saat startup, port listener diperiksa dan ditahan sampai tepat sebelum Pingora melakukan bind. Alamat listener yang sudah dipakai atau saling tumpang tindih (misalnya 0.0.0.0:P bersama 127.0.0.1:P) gagal dengan `LISTENER_UNAVAILABLE` dan exit code 3. Setelah semua listener menerima koneksi TCP, gateway mencatat satu baris `{"event":"ready"}` (maksimal 35 detik; jika tidak, `LISTENER_UNAVAILABLE` dan exit code 3).

Batas policy V4: limit lokal berlaku per node, bukan kuota cluster; bucket `jwt_subject` dipisah per policy dan subject. Key JWKS yang dicabut tetap dipercaya sampai fetch berikutnya berhasil, dan fetch ulang dimulai pada `min(refresh_seconds, 3/4 · max_stale_seconds)`. `jwks_url` harus memakai nama DNS (bukan IP atau host numerik). Token diambil hanya dari tepat satu header `Authorization: Bearer` (ASCII yang terlihat saja; beberapa header atau nilai lain menghasilkan 401), paling banyak 8192 byte; `sub` wajib ada, tidak kosong, paling banyak 256 byte dan tanpa karakter kontrol. Batas 100 000 key per policy adalah 16 shard × 6 250, sehingga key baru bisa mendapat 429 lebih awal; key `client_ip` adalah alamat lengkap (IPv6 tidak dikelompokkan per /64). Field access log `jwt_policy` berisi id policy JWT yang memvalidasi token, selain itu null (juga null pada 401, 503 dan 429). Penjelasan lengkap ada di [README utama](../../README.md).

Batasan yang diketahui: `timeouts.total_ms` tidak diterapkan (`NOT_ENFORCED`); request stream (header `Upgrade: websocket`, `content-type: application/grpc*` atau `Accept: text/event-stream`) memakai `timeouts.stream_idle_ms` (default 300000) sebagai batas jeda, sedangkan request lain tetap dibatasi `upstream_header_ms` di antara potongan body dari upstream; SIGINT menghentikan proses seketika (hanya SIGTERM yang melakukan drain); upstream HTTP/2 (h2c) diverifikasi oleh E2E CI di Linux dan secara lokal di macOS arm64. Pakai path absolut untuk `certificate_file`, `private_key_file` dan `ca_file`: path relatif diselesaikan terhadap direktori kerja gatewayd, bukan direktori file konfigurasi. Kedaluwarsa hanya diperiksa untuk sertifikat listener; sertifikat di `ca_file` yang kedaluwarsa gagal saat handshake sebagai `upstream_tls`.
