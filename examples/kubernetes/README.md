# Contoh Gateway API

gateway-api-demo.json adalah Kubernetes List berisi namespace, GatewayClass, Gateway, Service, dan HTTPRoute. Prasyarat: CRD v1.7.0, controller dengan controllerName yang sama, DP Deployment/Service yang diprovisikan operator, dan backend test app berlabel app=gateway-test-echo mendengarkan port 9000. Backend Pod, controller, dan gateway binary tidak disertakan sebagai aplikasi yang sudah tersedia.

Route di demo dapat menempel pada Gateway di gateway-system karena allowedRoutes mengizinkan namespace All pada listener. Referensi backend tetap berada di namespace route sehingga contoh ini tidak memerlukan ReferenceGrant. Uji lintas namespace dan grant revocation dilakukan pada task K3.

Manifest JSON diterima kubectl; penyusunan blueprint ini tidak menerapkan resource ke cluster.

## Sinkronisasi dokumentasi — 12 Desember 2026

Contoh resource bukan bukti UI/controller berjalan. UI U4 menampilkan source owner/provenance secara read-only; tidak menulis konfigurasi K8s melalui jalur Admin API paralel.

Lihat [PRD terbaru](../../docs/PRD.md), [UI/UX](../../docs/ui/WEB_CONSOLE_DESIGN.md), [palette/font/design system](../../docs/ui/DESIGN_SYSTEM.md) dan [rencana implementasi](../../docs/IMPLEMENTATION_PLAN.md). Requirement baru masih planned.

## controller-config.json (K1b, K1c)

Konfigurasi `gateway-controller`: satu set (Gateway `gateway-system/public`, dilayani pod StatefulSet `public-dp`), dua listener dan satu Secret TLS-nya, serta alamat listen dan sertifikat distributor. Periksa dengan `gateway-controller check --config examples/kubernetes/controller-config.json`. ConfigMap ledger (`zaaf-gracia-ledger`), Lease, GatewayClass, StatefulSet dan Secret dibuat oleh operator; manifest yang membuatnya menyusul di K1d.
