# ZAAF Gracia — konsep logo Ribbon Z v1

Versi terbaru: [simbol v3 tanpa tulisan dan tanpa celah gerbang hitam](concepts/zaaf-gracia-ribbon-z-symbol-v3.png). [Catatan perbaikan](concepts/zaaf-gracia-ribbon-z-symbol-v3.md). Versi sebelumnya di bawah adalah riwayat konsep.

Revisi terbaru: [simbol tanpa tulisan v2](concepts/zaaf-gracia-ribbon-z-symbol-v2.png), sesuai permintaan pengguna menghapus wordmark dan subtitle. [Catatan revisi](concepts/zaaf-gracia-ribbon-z-symbol-v2.md). Konsep v1 di bawah dipertahankan sebagai riwayat.

Tanggal: 12 Desember 2026. Konsep logo dibuat sesuai permintaan pengguna dengan referensi pita tiga dimensi bergradasi ungu–biru. Bentuk baru memakai huruf Z, lipatan pita dan ruang negatif menyerupai gerbang. Status: konsep untuk ditinjau; belum diterapkan sebagai logo final pada aplikasi.

![Konsep Ribbon Z](concepts/zaaf-gracia-ribbon-z-v1.png)

Pita menyimbolkan aliran request; Z menegaskan nama ZAAF, sedangkan ruang negatif gerbang menghubungkan bentuk dengan API Gateway. Ungu–biru–cyan adalah aksen logo; palet kontrol UI tetap mengikuti [design system](../ui/DESIGN_SYSTEM.md).

Output PNG berlatar gelap, bukan file vektor atau aset transparan. (Pembaruan 14 Desember 2026: `assets/brand/zaaf-gracia-logo.png` dan mark 128 px konsol kini berlatar transparan: alpha dihitung dari jarak warna ke latar hitam, tepi di-unpremultiply, dan bayangan gelap di dalam lipatan pita tetap opak; favicon konsol dibuat dari mark itu.) Wordmark generatif mendekati sans modern; belum merupakan komposisi font DT Flow aktual. Versi produksi perlu wordmark dari font sebenarnya serta pengujian monochrome, ukuran kecil, favicon dan background terang/gelap. Tidak ada klaim pemeriksaan merek atau keunikan hukum.

Dibuat dengan image generation bawaan, bukan fallback CLI. Sumber gambar asli tetap disimpan; salinan konsep berada dalam project. Referensi pengguna: codex-clipboard-702c41d6-b2e7-4669-945b-d5a6a9981645.png, dipakai untuk arah gaya dan tidak disalin sebagai bentuk logo.

## Prompt lengkap

```text
Use case: logo-brand
Asset type: premium logo concept for "ZAAF Gracia", an open-source API Gateway.
Input image: visual style reference only. Borrow the flowing wide ribbon, sculptural folded depth, precise smooth contours and luminous violet-to-electric-blue gradients against near-black. Create a NEW silhouette for ZAAF Gracia, not the reference's triangular A-loop.
Primary request: one polished, distinctive brand symbol built from a continuous folded ribbon suggesting a capital Z and a gateway passage through its negative space. The Z should have a clear upper sweep, a descending diagonal and lower sweep, with softly rounded turns and deliberate over/under folds. Balanced and compact; readable as a strong technology mark at app-icon size, without hairline details. Express connected traffic flowing through a single gateway. Use no literal network nodes, shields, padlocks or arrows.
Composition: square 1536x1536 brand presentation; single large centered emblem occupying about 60 percent of canvas width and upper central area; ample calm negative space. Center the exact wordmark "ZAAF Gracia" beneath the emblem, with a smaller widely tracked subtitle "API GATEWAY".
Color: near-black background #090512; ribbon transitions deep violet #5420CC to purple #8B35F2 and magenta-purple highlights #B951F2, then electric blue #2754F5 with a restrained cyan #25BCE8 edge at the forward-facing right fold. Controlled satin gradient and subtle self-shadow only to describe the ribbon, crisp clean edges. No background glow or lens effects.
Typography: refined modern sans similar to DT Flow; wordmark off-white #F6F4FB, semibold with careful kerning and natural capitalization exactly "ZAAF Gracia"; subtitle muted lavender #B9ADCE. Keep type flat, not 3D. This is a concept, not an exact font file rendering.
Style: elegant minimal brand identity, vector-like precision with tasteful dimensional ribbon shading, professional enterprise infrastructure product, memorable and calm. No extra mockups, no alternatives grid, no watermarks, no texture, no illegible microtext. Do not duplicate the reference emblem geometry.
```
