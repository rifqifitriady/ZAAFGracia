# Contoh standalone

Konfigurasi JSON sudah dapat diperiksa dengan `gatewayd check` dan digunakan oleh `gatewayd explain` untuk pemilihan route offline. Runtime produksi yang menerapkan policy belum tersedia. Contoh menargetkan loopback HTTP dan Service echo di port 9000. Route /api mengonfigurasi limit lokal 100 request/detik dengan burst 200. Ini bukan konfigurasi benchmark tanpa policy.

Contoh Lua menyelesaikan plugin_root relatif terhadap lokasi file konfigurasi. Bundle add-header hanya mengubah header x-gateway. Direktori /run/gateway harus disiapkan operator/installer sebelum runtime dimulai; untuk pengembangan non-root ubah admin.socket_path ke direktori yang dapat ditulis.

Untuk produksi, bind/TLS/certificate dan batas resource harus ditetapkan operator; template ini tidak membuka trafik publik.

Contoh gateway-jwt.json memakai issuer/JWKS pada domain dokumentasi example.test. Ganti dengan IdP dan audience yang Anda kelola saat implementasi; checker paket tidak menghubungi IdP atau memverifikasi token.

## Sinkronisasi dokumentasi — 12 Desember 2026

Contoh saat ini tetap sesuai schema V1. Konsep UI v2 menggunakan echo-route/echo/rate-limit dengan label configuration example. Field CORS/API-key/cache/OpenAPI belum ditambahkan karena E1–E5 belum diimplementasikan.

Lihat [PRD terbaru](../../docs/PRD.md), [UI/UX](../../docs/ui/WEB_CONSOLE_DESIGN.md), [palette/font/design system](../../docs/ui/DESIGN_SYSTEM.md) dan [rencana implementasi](../../docs/IMPLEMENTATION_PLAN.md). Requirement baru masih planned.
