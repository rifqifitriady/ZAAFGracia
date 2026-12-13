# ZAAF Gracia — design system v0.2

Diperbarui 13 Desember 2026 ([redesign Desember 2026](REDESIGN_2026-12.md): token, layout dan asal tiap elemen). Keputusan pengguna: dashboard bergaya referensi Properties/Maintenance/Leasing dengan keluarga font DT. Keluarga yang ditemukan lokal adalah **DT Flow**. Ini spesifikasi implementasi, bukan klaim browser app selesai atau font asli screenshot telah diidentifikasi.

## 1. Arah visual dan konsep

Sidebar ungu gelap, canvas lavender terang, kartu putih membulat, outline icons dengan label, navigasi aktif pill dan tabel rapat yang tetap terbaca. Header berisi judul/context, search dan satu aksi utama. Ringkasan objek di atas; area kerja utama dan inspector sekitar 2:1. Gradient halus dibatasi pada sidebar/banner, tanpa outer promotional frame pada viewport aplikasi.

![Konsep API Routes v2](concepts/zaaf-gracia-routes-purple-v2.png)

[Konsep dan prompt](concepts/zaaf-gracia-routes-purple-v2.md) · [Alur dan kontrak UI](WEB_CONSOLE_DESIGN.md). Konsep v1 tersimpan sebagai riwayat; v2 menggantikannya. Font pada raster generatif belum merupakan rendering DT Flow yang dapat diverifikasi.

## 2. Color palette

Nilai adalah pilihan untuk ZAAF Gracia, diperkirakan dari karakter visual referensi; bukan ekstraksi CSS situs asli. Tabel ini diselaraskan dengan rancangan UI/UX.

| Token | Nilai | Fungsi |
|---|---|---|
| canvas | `#F3F2F7` | Area kerja abu-abu terang, sedikit ke arah violet |
| surface | `#FFFFFF` | Kartu, tabel dan form |
| surface-subtle | `#F0EBF9` | Header tabel dan area sekunder |
| sidebar-top | `#3B2190` | Isi sidebar ungu (solid, bukan gradient) |
| sidebar-bottom | `#2C1870` | Panel inspector ungu dan state pressed di atas ungu |
| sidebar-raised | `#4A2FA3` | Panel user di atas sidebar |
| primary | `#6941C6` | Aksi utama dan focus |
| primary-hover | `#5530AA` | Hover aksi utama |
| selection | `#EDE5FA` | Selection pada permukaan terang |
| sidebar-selection | `#5536B0` | Hover dengan teks putih pada sidebar; item aktif memakai tab warna canvas |
| ink | `#201A32` | Teks utama |
| muted | `#655B78` | Teks sekunder |
| sidebar-muted | `#D2C8E8` | Label sekunder sidebar |
| border | `#E5DFEF` | Pemisah visual; bukan satu-satunya batas kontrol |
| control-border | `#9485AF` | Batas kontrol yang perlu dibedakan dari latar |
| success | `#176B4A` | Status sukses dengan label/icon |
| warning | `#805500` | Peringatan dengan label/icon |
| danger | `#B42336` | Error dengan label/icon |
| kpi-teal | `#0B7A99` | Kartu KPI listener, teks putih |
| kpi-blue | `#2754F5` | Kartu KPI upstream, teks putih |
| kpi-green | `#17804F` | Kartu KPI policy, teks putih |
| kpi-lime | `#4D7C0F` | Kartu KPI plugin, teks putih |

Warna status selalu disertai teks/icon. Badge sukses memakai teks success pada tint hijau terang; warning/danger memakai tint yang sesuai, dengan contrast diuji pada pasangan aktual. Teks sidebar sekunder memakai sidebar-muted, bukan opacity rendah. Border dekoratif boleh lembut; batas field/focus harus memenuhi kebutuhan kontras komponen.

## 3. Font dan skala

| Peran | Font / bobot | Ukuran awal |
|---|---|---|
| Heading halaman | DT Flow Semibold / 600 | 28–32 px |
| Heading panel | DT Flow Semibold / 600 | 18–20 px |
| Nilai ringkasan | DT Flow Semibold / 600 | 30–32 px |
| Body dan form | DT Flow Regular / 400 | 14–16 px |
| Navigasi dan tombol | DT Flow Medium / 500 | 14 px |
| Penekanan singkat | DT Flow Bold / 700 | Sesuai konteks |
| Label sekunder | DT Flow Regular / 400 | 12–13 px |

DT Flow dipakai untuk UI termasuk path/hostname; raw code/config editor boleh system monospace agar alignment tepat. Line height body sekitar 1.45–1.6, heading 1.15–1.3. Tabular figures digunakan bila tersedia. Tidak memakai Hairline/Thin untuk body, all-caps hanya label grup pendek. Label form tetap terlihat dan tidak digantikan placeholder.

File DTFlow-Regular/Medium/Semibold/Bold OTF ditemukan pada instalasi lokal. Implementasi harus memetakan weight 400/500/600/700 ke file yang tepat, menghindari faux bold, memverifikasi font load/computed font dan wrap. Preview lokal memakai installed font; fallback `system-ui, sans-serif` wajib terbaca. Binary font belum dimasukkan ke source open-source; bundling WOFF2/self-host hanya setelah aset penggunaan/distribusinya tersedia. Hindari mengunggah font lokal ke layanan eksternal untuk membuat konsep.

## 4. Ukuran dan layout

| Elemen | Target awal |
|---|---|
| Spacing | 4/8/12/16/24/32 px |
| Sidebar | 256 px, inset 16 px dari tepi jendela di desktop |
| Workspace padding | 24–32 px desktop, 16 px mobile |
| Grid gap | 20–24 px |
| Card radius | 20 px; panel sidebar/inspector 28 px |
| Field/button radius | Field 12 px; tombol, search, badge dan filter berbentuk pill |
| Table row | Minimal 52 px; metadata sekunder tidak dipadatkan tak terbaca |
| Form/control | Tinggi lazim 40–44 px; target interaksi memenuhi WCAG termasuk pengecualian |
| Shadow | Lembut dan tipis; tidak menjadi satu-satunya pembeda state |

Desktop ≥1200 px: sidebar+workspace, main/inspector 2:1. 768–1199 px: sidebar dapat dilipat, inspector di bawah. <768 px: navigasi drawer dengan focus management, kartu route/list dan form satu kolom. Tabel kompleks boleh memiliki scroll region terlabel untuk kebutuhan dua dimensi, bukan overflow seluruh halaman. Uji 1440/1024/768/390 px dan zoom/reflow; tidak mengandalkan raster desktop sebagai bukti.

## 5. Komponen dan perilaku

| Komponen | State dan aturan |
|---|---|
| Workspace selector | Nama/mode/source owner jelas; tidak berpura-pura terhubung |
| Sidebar | Label+icon, active terlihat selain warna, keyboard dan focus |
| Summary cards | Jumlah konfigurasi ketika disconnected; telemetry memerlukan source/window/freshness |
| Route table | Search/filter, selection eksplisit, empty/no-result/loading/error, inspector terkait row |
| Route editor | Identitas → match → upstream → policy; field errors, help, unsaved changes |
| Request explanation | Method/host/path; hasil statis tanpa mengirim trafik; hasil terikat revision draft |
| Banner | Prioritas satu tindakan; draft/disconnected/partial state diberi copy yang spesifik |
| Buttons | Primary hanya aksi utama; secondary/quiet; disabled dengan alasan, pending mencegah double submit |
| Badge/status | Draft/invalid/validated/pending/active/stale/read-only terpisah dari connectivity |
| Dialog/drawer | Judul, label, Escape bila aman, focus trap dan return focus |
| Validation/diff | Pointer ke field, safe message, hash/revision, conflict recovery; tidak kehilangan input |
| Chart | Source, time range/unit/legend/freshness/no-data; alternatif tabel/teks; tanpa fake traffic |
| Credential creation | Raw key sekali tampil hanya setelah backend lifecycle tersedia; copy aman, tidak masuk audit/log |

Draft→Validate→Review diff→Apply→ACK. Save draft boleh invalid; publish hanya valid untuk hash yang sama dan authorization yang sesuai. U1 preview tidak menerapkan perubahan; U2 check/explain tidak mengklaim health/credential/plugin execution. Resource Kubernetes read-only dengan provenance.

## 6. Accessibility, motion dan verifikasi

Target NFR-11: WCAG 2.2 AA pada alur yang dirilis; teks normal ≥4.5:1, teks besar ≥3:1, komponen/focus relevan ≥3:1, ukuran target sesuai aturan 24 CSS px dan pengecualiannya. Gunakan heading/landmark/table semantics, label eksplisit, aria-live untuk hasil validation tanpa membanjiri pembaca layar, focus visible, keyboard lengkap, error tidak hanya warna. Motion reference tidak diketahui karena screenshot statis; rancangan memakai transisi warna/opacity 120–180 ms dan reduced-motion, tanpa animasi operasional dekoratif.

Gate U1–U4: screenshot browser nyata, font loading aktual/fallback, keyboard+screen reader, contrast pasangan komponen, empty/loading/error/conflict/disconnected/read-only, zoom/reflow dan reduced-motion. Automated checks dilengkapi review manual; dokumen ini tidak menyatakan audit aksesibilitas sudah lulus. [WCAG 2.2](https://www.w3.org/TR/WCAG22/)

## 7. Komponen tambahan PRD v0.3

Environment selector/promotion review, consumer plans/usage table dan HA/autoscaling inspector memakai token/font/state yang sama; tidak ada perubahan palet atau DT Flow. Render scope/period/as_of/enforcement mode eksplisit. Target environment approval, known429, dependency503, partial ACK dan stale metrics memiliki copy/state berbeda; jangan menyederhanakannya menjadi satu status sukses. Seluruh komponen ini masih planned dan mengikuti E7–E13 pada [roadmap](../IMPLEMENTATION_PLAN.md).

## 8. Navigation group v0.4

**Reverse Proxy & Ingress Controller** menggunakan parent collapsible berlabel dua baris bila perlu, focus/expanded semantics dan active child yang terlihat. Tidak memakai icon-only atau font kecil untuk menghemat lebar. Dua belas submenu pada [menu specification](REVERSE_PROXY_INGRESS_MENU.md) memakai token/font/state yang sama; badges menunjukkan preview/unsupported/stale/source-owned, bukan status hijau dekoratif. Tidak ada perubahan palette/DT Flow pada v0.4.

## 9. Redesign v0.5 (Desember 2026)

Arah visual diperbarui atas permintaan pemilik dengan tiga referensi dashboard (Jobie, Flight, Smart Home); rincian dan alasannya ada di [REDESIGN_2026-12.md](REDESIGN_2026-12.md). Ringkas: sidebar ungu solid yang inset dan membulat, item aktif berupa tab warna canvas yang "memotong" sidebar, canvas abu-abu terang, kartu putih radius 20 px, tombol/badge/search berbentuk pill, deret kartu KPI berwarna dari jumlah draft nyata, baris daftar sebagai "tiket" dengan takik samping, dan panel inspector ungu. Gradient sidebar/banner pada §1 diganti warna solid. Ungu tetap warna utama dan DT Flow tetap satu-satunya font UI (ADR-009); tidak ada metrik runtime sebelum V7.
