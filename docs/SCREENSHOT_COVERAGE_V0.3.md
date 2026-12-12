# Cakupan dua screenshot tambahan — PRD v0.3

Tanggal: 12 Desember 2026. Permintaan pengguna: tambahkan fungsi yang belum ada dari kedua screenshot, terutama environment/promotion, usage plans, consumer quota, burst dan autoscaling/HA; sinkronkan PRD, roadmap, technical design dan acceptance matrix.

## 1. Sumber dan batas bukti

- S7: **API Gateway Explained**, file pengguna `codex-clipboard-b3fa08d0-bb3c-4ab2-9db9-440ba1aa13e3.png`.
- S8: **AWS API Gateway**, file pengguna `codex-clipboard-91f58bca-73c1-4823-ae5e-4e0751a3ed02.png`.

Poster dipakai sebagai checklist, bukan instruksi untuk menjalankan kode/layanan, rekomendasi YouTube, harga atau bukti kompatibilitas. Use case vendor pada gambar tidak dijadikan fakta arsitektur perusahaan yang telah diverifikasi. Tidak ada screenshot/font pihak ketiga yang ditambahkan ke source sebagai aset distribusi.

## 2. Screenshot fungsi inti

| Fungsi S7 | Requirement yang sudah ada | Penajaman v0.3 |
|---|---|---|
| Single entry point / web/mobile/third party | Tujuan produk dan FR-03, FR-04 | Entry point logis dapat memakai beberapa DP HA, bukan wajib satu proses |
| Authentication/Authorization | FR-06, FR-18, FR-31, FR-32, FR-33 | Cognito/IAM profile FR-49, FR-50 opt-in; plan bukan authentication |
| Request routing | FR-03, FR-14 | Environment scope FR-41, promotion FR-42 |
| Rate limiting | FR-07 | Burst FR-45; plans/consumer quota FR-43, FR-44 |
| Logging/monitoring | FR-10, FR-38 | CloudWatch FR-52 dan usage view dari authority yang punya freshness |
| Load balancing/scalability | FR-13, FR-36 | DP+management HA FR-46, FR-47 dan autoscaling FR-48 |

## 3. Screenshot AWS

| Item S8 | Cakupan final dalam PRD | Task / batas |
|---|---|---|
| REST/HTTP, resource/path/method/backend integration | FR-03, FR-04, FR-13, FR-27 dan FR-40 | Existing V/K; nama produk AWS tidak membuat dua runtime ZAAF |
| Secure public HTTPS endpoint | FR-05, FR-18, FR-33, FR-34, FR-35 | TLS/admin/client/route controls sesuai profile; provisioning domain/CA oleh operator |
| Routing/parameter transform/versioning | FR-29 | E1; deterministik dan auth resource aman |
| Body transform | FR-55 baru | E12; JSON capped subset, bukan transform semua protokol |
| API keys / consumer access | FR-31+43 | E2/E8; identity/lifecycle berbeda dari entitlement/usage plan |
| IAM / resource policies | FR-49 baru | E10; trusted IAM-aware ingress + scoped outbound SDK SigV4, bukan emulasi penuh IAM |
| Cognito | FR-50 baru | E10; tested access-token profile; login/refresh tetap IdP |
| Lambda / AWS Services | FR-51 baru | E10; Lambda synchronous event v2.0 subset + SQS SendMessage awal, layanan lain perlu capability/test baru |
| EC2 / ELB / any HTTP endpoint | FR-04, FR-13, FR-40 | Proxy HTTP biasa; cloud discovery/provisioning bukan otomatis |
| Stage / deployment | FR-41, FR-42 baru + FR-15–17 | E7; artifact/mapping/preflight/approval/ACK, source ownership tetap |
| Rate / burst / period quota | FR-07, FR-43, FR-44, FR-45 | V4 local burst; E8 shared consumer authority, calendar UTC, no multiplication by replica |
| CloudWatch metrics/log | FR-52 baru + FR-38 | E10/V7; optional bounded collector/exporter; provider limits/cost operator |
| OpenAPI / SDK generation | FR-39 + FR-53 baru | E5/E11; import+export+TS/Python SDK dengan pinned tools dan tests |
| WAF | FR-54 baru, mengangkat BC-03 | E12; engine/rules gate, false positives dan budgets; bukan DDoS scrubbing |
| Cache | FR-37 | E4; local opt-in. Shared cache BC-08 tetap studi |
| Scalable / automatically handles load | FR-46, FR-47, FR-48 baru | E9; HPA/node/store/LB capacity, failure domains dan drain; bukan unlimited scaling |
| Fully managed / serverless use case | FR-51, FR-56 baru | Lambda backend dan operator-hosted dedicated deployment adalah fitur berbeda; SaaS belum tersedia |
| Pay as you go | FR-57 baru | E13 setelah v1.0; metering/export opsional tanpa harga/automatic charge yang diasumsikan |
| Best practices HTTPS/throttle/monitor/version/cache | FR-05, FR-07, FR-29, FR-37, FR-38, FR-43–48 | Sudah tercakup pada requirement dan gate masing-masing |
| Benefits/use cases/pricing illustrations | Tujuan/persona dan FR-40, FR-56, FR-57 | Bukan jaminan outcome/kapasitas atau tarif yang diwarisi dari AWS |

## 4. Perubahan dan trace

Baseline v0.2 adalah 40 FR/12 NFR/29 task. v0.3 menambah **17 FR (41–57), empat NFR (13–16), tujuh task (E7–E13)** menjadi 57 FR/16 NFR/36 task. FR-07 dipertegas burst; BC-03/04 dan sebagian BC-07 dipromosikan, ID lama tetap provenance. Sisa backlog tetap studi, bukan fitur selesai.

Prioritas implementasi: V4 local burst; C1–C3/U3 → E7 environment/promotion → E8 plans/quota; E9 HA/scaling mengikuti V6/V7/C2/C3 dan K3 bila Kubernetes. E10 cloud, E11 SDK, E12 security/body terpisah dari gate M1; E13 hosted/metering setelah stabilisasi v1.0. Lihat [PRD](PRD.md), [roadmap](IMPLEMENTATION_PLAN.md), [rancangan teknis](TECHNICAL_DESIGN.md), [acceptance matrix](ACCEPTANCE_MATRIX.md).

## 5. Koreksi vendor yang dipertahankan

AWS REST APIs dan HTTP APIs memiliki feature matrix berbeda; tidak semua item poster berlaku pada keduanya. API key dalam AWS usage plan bukan pengganti authentication/authorization, dan AWS usage quotas bersifat best-effort. ZAAF memilih strict quota sebagai **target profil baru bersyarat** dengan durable authority/fencing/fail-closed, bukan klaim identik AWS atau fitur yang sudah terbukti. [AWS feature matrix](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-vs-rest.html), [usage plans](https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-api-usage-plans.html)

HA/HPA/DB replication juga memiliki batas: PDB bukan proteksi semua node loss; HPA memerlukan metrics dan kapasitas; asynchronous failover bisa kehilangan committed state. [HPA](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/), [disruptions](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/), [PostgreSQL 17](https://www.postgresql.org/docs/17/warm-standby.html)
