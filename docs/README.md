# Indeks dokumentasi ZAAF Gracia API Gateway

Versi paket dokumentasi 0.4 — 12 Desember 2026. Versi dokumen ini bukan klaim software release M4/v0.4 sudah tersedia. Produk open-source untuk perusahaan, komunitas dan personal, ditargetkan berjalan pada VM dan Kubernetes. UI memakai browser; standalone file/CLI tetap tanpa UI/Python wajib.

## Dokumen yang berlaku

| Dokumen | Kegunaan |
|---|---|
| [PRD v0.4](PRD.md) | Tujuan, 85 FR/21 NFR, release scope, provenance BC-01–14 dan batas produk |
| [Review Kong/Tyk/Apigee/Traefik](research/GATEWAY_VENDOR_REVIEW_2026-12-12.md) | Review fitur/kelebihan/batas edisi, gap dan implikasi ZAAF dengan sumber primer |
| [Reverse Proxy & Ingress Controller](REVERSE_PROXY_INGRESS.md) | Architecture/provider/protocol/safety profile R1–R8 |
| [Menu baru](ui/REVERSE_PROXY_INGRESS_MENU.md) | Exact group+12 submenu, shared model dan acceptance UX |
| [Cakupan dua screenshot tambahan](SCREENSHOT_COVERAGE_V0.3.md) | Environment/plans/quota/burst/HA serta seluruh gap AWS dan batas profil |
| [Analisis gap enam unggahan](CAPABILITY_GAP_ANALYSIS.md) | Provenance per poster, existing/new/backlog dan koreksi semantik |
| [UI/UX terbaru](ui/WEB_CONSOLE_DESIGN.md) | Navigasi, workflow, state, arsitektur browser/API dan fase U1–U4 |
| [Design system](ui/DESIGN_SYSTEM.md) | Color palette, DT Flow, layout, komponen dan accessibility gates |
| [Konsep API Routes v2](ui/concepts/zaaf-gracia-routes-purple-v2.png) | Sidebar ungu, workspace lavender, kartu putih, tabel/inspector |
| [Catatan konsep/prompt](ui/concepts/zaaf-gracia-routes-purple-v2.md) | Provenance generation dan batas gambar |
| [Rancangan teknis](TECHNICAL_DESIGN.md) | Data/control plane, pipeline, HTTP/identity/security, UI dan perluasan kontrak |
| [Rencana implementasi](IMPLEMENTATION_PLAN.md) | 44 task F/V/C/K/H/U/E/R beserta dependensi/gate |
| [Acceptance matrix](ACCEPTANCE_MATRIX.md) | 106 requirement → task → bukti minimum |
| [Struktur project](PROJECT_STRUCTURE.md) | File yang ada vs source target; owner dan batas modul |
| [ADR](adr/DECISIONS.md) | Keputusan inti, browser/design system dan capability-based extension |
| [Referensi](REFERENCES.md) | Sumber primer dan batas bukti |
| [Changelog dokumentasi](DOCUMENTATION_CHANGELOG.md) | Riwayat v0.2–v0.4 dan batas bukti |

## Status yang harus dibaca terpisah

| Area | Status |
|---|---|
| F0/F1/V1 lokal | Parser/compiler/matcher, CLI check/explain dan proxy eksperimen diuji lokal; 39 Rust tests/14 wire probes dalam laporan historis |
| Linux amd64/arm64 | Workflow disiapkan; hasil eksekusi CI belum tersedia |
| Production serve/native policy/reload/telemetry | Belum diimplementasikan pada task runtime yang direncanakan |
| Browser console U1–U4 | Konsep dan spesifikasi ada; frontend interaktif/API belum dibuat |
| Managed CP/controller Kubernetes | Rencana, belum aplikasi yang dapat dijalankan |
| E1–E5, E7–E13, R1–R8 | Tranche ekstensi planned dan capability-gated; bukan kemampuan schema saat ini |
| E6 / sisa BC dan BC-09–14 | Studi kandidat; BC-03/04 dan lifecycle/hosted BC-07 sudah menjadi FR/task planned |

Tema yang berlaku adalah ungu/lavender dan **DT Flow 400/500/600/700**. Konsep v1 tersimpan sebagai riwayat, bukan acuan aktif. Font binary belum dibundel dan rendering font aktual belum dibuktikan di browser. [README project](../README.md) memuat penggunaan CLI yang sudah tersedia.

Pemeriksaan `python3 tools/check_blueprint.py` memvalidasi kontrak/contoh/link/task trace; tidak menjalankan backend atau browser. Hasil terbaru berada pada [blueprint validation](../artifacts/blueprint-validation.json). Bukti implementasi F0/F1/V1 di [artifacts](../artifacts/README.md) tetap historis dan tidak diubah menjadi bukti kapabilitas baru.
