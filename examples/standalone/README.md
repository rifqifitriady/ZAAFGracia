# Contoh standalone

Konfigurasi JSON sudah dapat diperiksa dengan `gatewayd check` dan digunakan oleh `gatewayd explain` untuk pemilihan route offline. Runtime produksi yang menerapkan policy belum tersedia. Contoh menargetkan loopback HTTP dan Service echo di port 9000. Route /api mengonfigurasi limit lokal 100 request/detik dengan burst 200. Ini bukan konfigurasi benchmark tanpa policy.

Contoh Lua menyelesaikan plugin_root relatif terhadap lokasi file konfigurasi. Bundle add-header hanya mengubah header x-gateway. Direktori /run/gateway harus disiapkan operator/installer sebelum runtime dimulai; untuk pengembangan non-root ubah admin.socket_path ke direktori yang dapat ditulis.

Untuk produksi, bind/TLS/certificate dan batas resource harus ditetapkan operator; template ini tidak membuka trafik publik.

Contoh gateway-jwt.json memakai issuer/JWKS pada domain dokumentasi example.test. Ganti dengan IdP dan audience yang Anda kelola saat implementasi; checker paket tidak menghubungi IdP atau memverifikasi token.

## Sinkronisasi dokumentasi — 12 Desember 2026

Contoh saat ini tetap sesuai schema V1. Konsep UI v2 menggunakan echo-route/echo/rate-limit dengan label configuration example. Field CORS/API-key/cache/OpenAPI belum ditambahkan karena E1–E5 belum diimplementasikan.

Lihat [PRD terbaru](../../docs/PRD.md), [UI/UX](../../docs/ui/WEB_CONSOLE_DESIGN.md), [palette/font/design system](../../docs/ui/DESIGN_SYSTEM.md) dan [rencana implementasi](../../docs/IMPLEMENTATION_PLAN.md). Requirement baru masih planned.

## gateway-minimal.json — contoh yang dapat di-`serve` (V2)

`gatewayd serve` pada V2 hanya menjalankan konfigurasi tanpa policy, plugin dan TLS. `gateway-minimal.json` adalah contoh tersebut: listener HTTP 127.0.0.1:8080, route `api.localhost` + `/api`, upstream 127.0.0.1:9000. Contoh lain tetap valid untuk `check`/`explain`, tetapi `serve` menolaknya dengan `CAPABILITY_UNAVAILABLE` sampai V4 (policy) dan V5 (Lua). Field `admin`, `telemetry` dan `timeouts.total_ms` dilaporkan sebagai `NOT_ENFORCED` saat startup.

Saat startup, port listener diperiksa dan ditahan sampai tepat sebelum Pingora melakukan bind. Alamat listener yang sudah dipakai atau saling tumpang tindih (misalnya 0.0.0.0:P bersama 127.0.0.1:P) gagal dengan `LISTENER_UNAVAILABLE` dan exit code 3. Setelah semua listener menerima koneksi TCP, gateway mencatat satu baris `{"event":"ready"}` (maksimal 35 detik; jika tidak, `LISTENER_UNAVAILABLE` dan exit code 3).

Batasan yang diketahui: `timeouts.total_ms` tidak diterapkan (`NOT_ENFORCED`); `upstream_header_ms` juga membatasi jeda antar potongan body dari upstream; SIGINT menghentikan proses seketika (hanya SIGTERM yang melakukan drain); upstream HTTP/2 (h2c) baru terbukti di macOS arm64 secara lokal dan perlu dikonfirmasi oleh E2E CI di Linux.
