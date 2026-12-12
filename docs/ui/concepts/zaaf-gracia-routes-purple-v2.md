# ZAAF Gracia API Routes — konsep ungu v2

Tanggal: 12 Desember 2026. Dibuat dengan image generation bawaan, menggunakan screenshot Properties dari pengguna sebagai referensi gaya. Tidak memakai fallback CLI. Screenshot Maintenance dan Leasing dipakai untuk kajian pola UX pada dokumen rancangan.

Output: [konsep v2](zaaf-gracia-routes-purple-v2.png). Status: konsep raster, bukan screenshot aplikasi browser yang berjalan. DT Flow adalah font untuk implementasi; rendering generatif tidak menjamin bentuk font aktual. Tidak ada aset font atau screenshot sumber yang didistribusikan bersama konsep ini.

Pemeriksaan visual: identitas produk, empat jumlah objek konfigurasi 1/1/1/0, satu route, label draft/disconnected, dan hasil explain ilustratif terlihat. Tampilan mengikuti sidebar ungu, canvas lavender, kartu putih dan inspector kanan. Pengujian browser belum berlaku untuk gambar statis ini.

## Prompt lengkap

```text
Use case: ui-mockup
Asset type: high-fidelity desktop browser application design concept, landscape 1536x1024.
Primary request: Design ZAAF Gracia API Gateway's API Routes screen with the same visual language as the supplied reference, adapting the structure to gateway administration.
Input image: style reference ONLY, a property-management dashboard. Use its dark purple left sidebar, lavender paper, clean white rounded cards, fine separators, purple selection and restrained violet gradients. Do not copy its brand, logo, photos, avatars or property content.
Composition: full application screen edge-to-edge, sidebar approx 225px, main canvas #F6F4FB. No decorative outer pastel gradient surround, no device or browser chrome. Sidebar subtle #35236B to #24164F gradient. White cards radius20px, spacing20px, compact readable table. Use clean neutral sans typography resembling DT Flow. Headings 28px semibold, body14px, legible contrast. This is a conceptual typography rendering, not a font specimen.
Sidebar brand exact text "ZAAF Gracia", subtitle "API Gateway". Workspace "Local workspace", small "Standalone". Navigation group WORKSPACE: Overview, API Routes (selected lavender pill), Upstreams, Policies, Plugins. CONFIGURE: Gateways, Configuration, Settings. Bottom honest status "No gateway connected", "Design preview".
Main header "API Routes", subtitle "standalone-demo · Configuration example". Search field "Search routes", primary purple action "+ New route".
Four compact summary cards: "Routes" value "1"; "Upstreams" value "1"; "Policies" value "1"; "Plugins" value "0". Small elegant line icons, no invented traffic sparklines or performance metrics.
Wide restrained purple notice strip below cards with "Draft configuration" and "Changes are not live." button "Review draft".
Main two-column layout 2:1. Left white card "Routes" with filter pill "All routes 1", table columns Route / Match / Upstream / Status. Exactly ONE route row: "echo-route", hostname "api.localhost", methods "GET" and "POST", "PathPrefix /api", upstream "echo", status "Draft". Footer "1 route in this configuration". Enough spacing to read.
Below left table, another white card heading "Explain a request", subtitle "Static routing preview". Three labeled controls Method GET, Host api.localhost, Path /api/orders, button "Explain". Example result explicitly labeled "Illustrative result" containing "Matched: echo-route", and simple horizontal flow "Request → echo-route → echo". A small line "Does not send traffic to the upstream." No fake check or successful validation.
Right stacked white cards: "Selected route" with echo-route, "Matching" api.localhost, PathPrefix /api; "Upstream" echo, "127.0.0.1:9000"; "Policy" Local rate limit, "100 req/s · Burst 200". Lower small card "Gateway connection", neutral hollow circular connection glyph, "Not connected", "Connect a gateway to see runtime status."
Top or bottom visible small "Concept · not a running application". Buttons and UI text precise, polished, uncluttered operational console. No property imagery, maintenance tickets, people, AI agents, donuts without data, fake RPS, fake latency or fake live health.
```

Spesifikasi implementasi terbaru ada pada [design system](../DESIGN_SYSTEM.md) dan [UI/UX](../WEB_CONSOLE_DESIGN.md); prompt di atas dipertahankan sebagai rekam asal gambar, bukan seluruh kontrak perilaku aplikasi.
