# Struktur project dan kepemilikan modul

Monorepo dipilih agar perubahan kontrak Rust, Lua, Python, dan contoh dapat direview bersama. Pembaruan dokumentasi 12 Desember 2026 mengikuti PRD v0.4, UI ungu/DT Flow dan task U/E; path target tetap dibedakan dari file yang sudah ada.

## Struktur yang sudah dibuat

```text
api-gateway-mvp/
├── README.md
├── Cargo.toml / Cargo.lock / rust-toolchain.toml
├── .github/workflows/{rust,control-plane,package,nightly}.yml  # nightly.yml: outage CP 30 menit (C3)
├── .editorconfig
├── .gitignore
├── apps/
│   ├── gatewayd/{Cargo.toml,src/,tests/,README.md}
│   └── web-console/README.md  # konsep tersedia, source frontend belum dibuat
├── crates/
│   ├── gateway-config/{Cargo.toml,src/,tests/,README.md}
│   ├── gateway-schema/{Cargo.toml,src/,tests/,README.md}  # E5a: subset JSON Schema, checker dan validator terbatas; belum dipakai crate lain
│   ├── gateway-distribution/{Cargo.toml,src/,tests/}  # C2 managed client
│   ├── gateway-runtime/{Cargo.toml,src/lib.rs,README.md}
│   ├── gateway-policy/{Cargo.toml,src/lib.rs,README.md}
│   ├── gateway-lua/{Cargo.toml,src/lib.rs,README.md}
│   └── gateway-telemetry/{Cargo.toml,src/lib.rs,README.md}
├── python/
│   ├── control-plane/{pyproject.toml,requirements.lock,src/gateway_control/,tests/,README.md}  # C1, C2
│   ├── distributor-core/{pyproject.toml,README.md,scripts/gen_proto.sh,src/gateway_distributor/,tests/}  # K1a: inti stream distributor, satu-satunya salinan kode proto yang di-generate
│   ├── controller/{pyproject.toml,requirements.lock,requirements-runtime.lock,src/gateway_controller/,tests/,README.md}  # K1b: kerangka (settings, kube, watch, queue, leader, health, metrics); K1c: ownership, adapter, ledger, distribution, status, reconcile, service
│   └── plugin-server/{pyproject.toml,requirements.lock,requirements-dev.lock,src/{gateway_plugin_sdk/,gateway_plugin_server/},scripts/gen_proto.sh,tests/,README.md}  # C4a: kontrak; C4c: server, SDK, loader, limits, watchdog
├── experiments/pingora-spike/{Cargo.toml,src/,README.md}
├── contracts/
│   ├── config/native-v1alpha1.schema.json
│   ├── config/lua-plugin-v1.schema.json
│   ├── config/python-plugin-v1.schema.json
│   ├── config/managed-bootstrap-v1alpha1.schema.json
│   ├── config/controller-v1alpha1.schema.json  # K1b: konfigurasi controller
│   └── proto/gateway/{control,plugin}/v1/*.proto
├── plugins/lua/add-header/{manifest.json,plugin.lua}
├── plugins/python/{add-header,tier}/{manifest.json,plugin.py}  # C4c: plugin referensi
├── examples/
│   ├── standalone/{gateway.json,gateway-lua.json,gateway-jwt.json}
│   └── kubernetes/{gateway-api-demo.json,controller-config.json}  # controller-config.json: K1b
├── deploy/vm/{gatewayd.service,gatewayd-managed.service,gateway-plugin.service,gatewayd.service.d/python-plugins.conf,gatewayd-managed.service.d/python-plugins.conf,gateway-control.service,gateway-distributor.service,plugin-server.json,install.sh,uninstall.sh}  # gatewayd-managed.service: C3; gateway-plugin.service dan drop-in: C4c (install.sh --with-python-plugins); drop-in node managed: C4d (install.sh --managed --with-python-plugins); gateway-control.service dan gateway-distributor.service: unit contoh untuk control plane (E2a), tidak dipasang oleh install.sh
├── deploy/kubernetes/
├── tests/{contract,integration,protocol,kubernetes}/README.md
├── tests/integration/{managed_cache.py,fake_control_plane.py,requirements.lock,test_cp_outage*.py,test_secret_bootstrap.py,test_secret_bundle.py}  # C3b; test_secret_bundle.py: node nyata, rotasi sertifikat, versi yang dicabut dan canary redaksi (E2a)
├── tests/integration/{plugin_servers.py,test_plugin_servers.py,test_python_plugin.py}  # C4b: fake server Python (stdlib + grpcio) dan skenario E2E plugin Python
├── tests/integration/{real_plugin_server.py,test_real_plugin_server.py,test_python_plugin_real.py,python_plugins/chaos/}  # C4c: server nyata sebagai subprocess dan skenario E2E-nya
├── tests/integration/{test_python_plugin_managed.py,test_plugin_profile.py}  # C4d: skenario managed (fake control plane dan control plane nyata) dan uji helper profil
├── tests/integration/{introspection_server.py,test_introspection.py,test_jwt_profile.py}  # E2c: endpoint introspeksi HTTPS lokal (stdlib), skenario managed (control plane nyata, `gatewayd --managed`) dan skenario standalone untuk profil token JWT
├── tests/performance/plugin_profile.py  # C4d: profil latensi plugin Python, skenario A sampai E (spec C4 §16); dijalankan manual di VM lab
├── deploy/tests/{install-managed-dryrun.sh,plugin-smoke.sh,plugin-managed-smoke.sh,units-hardening.sh}  # plugin-smoke.sh: uji host Linux untuk plugin server (C4c); plugin-managed-smoke.sh: node managed dengan plugin server (C4d); units-hardening.sh: memeriksa baris hardening (LimitCORE=0 dan sandbox dasar) pada unit systemd (E2a)
├── docs/evidence/python-plugin-c4d/  # C4d: catatan bukti; run Linux CI pertama sudah tercatat, hasil profil per arsitektur dari VM lab belum
├── tools/{check_blueprint.py,proto-gen/,schema-oracle/}  # schema-oracle: E5a, crate uji dengan workspace dan Cargo.lock sendiri (pustaka JSON Schema acuan), di luar workspace gateway
├── scripts/{check-tls-backend.sh,check-schema-limits.sh}  # check-schema-limits.sh: cek mutasi manual untuk setiap batas dan aturan gateway-schema (bukan bagian CI)
├── artifacts/README.md
└── docs/
    ├── README.md
    ├── PRD.md
    ├── CAPABILITY_GAP_ANALYSIS.md
    ├── SCREENSHOT_COVERAGE_V0.3.md
    ├── REVERSE_PROXY_INGRESS.md
    ├── research/GATEWAY_VENDOR_REVIEW_2026-12-12.md
    ├── ui/REVERSE_PROXY_INGRESS_MENU.md
    ├── DOCUMENTATION_CHANGELOG.md
    ├── ui/{WEB_CONSOLE_DESIGN.md,DESIGN_SYSTEM.md,concepts/}
    ├── TECHNICAL_DESIGN.md
    ├── IMPLEMENTATION_PLAN.md
    ├── ACCEPTANCE_MATRIX.md
    ├── PROJECT_STRUCTURE.md
    ├── runbooks/managed.md  # C3
    ├── REFERENCES.md
    └── adr/DECISIONS.md
```

Cargo workspace, parser/compiler/matcher `gateway-config`, CLI `gatewayd check/explain`, serta proxy eksperimen Pingora/Lua sudah diimplementasikan. Library policy, runtime produksi, Lua produksi dan telemetry baru berupa entrypoint terdokumentasi. Direktori Python masih berupa scaffold tanggung jawab. Aplikasi Python, command produksi `gatewayd serve`, image container dan Helm chart belum tersedia.

## Peta source yang dibuat saat implementasi

Semua path berikut relatif terhadap root project. Path ini adalah peta target keseluruhan; file F0/F1/V1 sudah tersedia, sementara file dari task berikutnya tetap kontrak handoff untuk implementation plan.

| Modul | File target | Tanggung jawab / batas |
|---|---|---|
| Workspace | `Cargo.toml`, `Cargo.lock`, `rust-toolchain.toml` | Exact dependency dan toolchain; tidak menambah semua feature TLS |
| Binary | `apps/gatewayd/Cargo.toml`, `apps/gatewayd/src/{main,cli,lifecycle,admin}.rs` | Wiring dan proses; algoritma routing tidak berada di CLI |
| Config | `crates/gateway-config/Cargo.toml`, `crates/gateway-config/src/{lib,model,error,parse,structure,compile,route,path,request,cidr,cors,filters,duplicate,protected,secret,python_plugin,response_cache}.rs` | Native config → compiled/runtime model; bebas Pingora/Lua |
| Schema | `crates/gateway-schema/Cargo.toml`, `crates/gateway-schema/src/{lib,limits,keyword,problem,text,pointer,pattern,totals,compile,validate}.rs`, `crates/gateway-schema/tests/`, `scripts/check-schema-limits.sh`, `tools/schema-oracle/` | E5a: pemeriksa subset "ZAAF request schema subset v1" (ADR-023) dan validator terbatas (kedalaman, anggaran langkah, tenggat); murni, tanpa I/O, hanya bergantung pada `serde_json` dan `regex`; `pattern` mengikuti ECMA 262 dengan flag `u` untuk subset yang diterima; pustaka referensi `jsonschema` hanya ada di `tools/schema-oracle`, di luar workspace; dipakai nanti oleh `gateway-config` (E5b1), `gateway-runtime` (E5b2) dan `apps/gatewayd` (E5c) |
| Policy | `crates/gateway-policy/Cargo.toml`, `crates/gateway-policy/src/{lib,identity,jwt,jwks,rate_limit,decision,introspection}.rs` | Native policy dan state; JWT fetcher terpisah dari pure evaluation |
| Runtime | `crates/gateway-runtime/Cargo.toml`, `crates/gateway-runtime/src/{lib,proxy,context,snapshot,upstream,tls,distribution,plugin_step,python_set,python_plugin,introspection,introspection_http}.rs`, `crates/gateway-runtime/src/python_plugin/{circuit,client,describe,error,gate,output,request,socket}.rs`, `crates/gateway-runtime/src/cache/{admin,admission,eligibility,hooks,key,route,store}.rs` | Adapter Pingora, resource registry dan bounded I/O; cache respons lokal (E4a): kunci, kelayakan request, admisi respons, store ber-batas, hook Pingora |
| Distribution | `crates/gateway-distribution/src/{bootstrap,identity,connector,client,envelope,fence,backoff,status}.rs`, `apps/gatewayd/src/managed.rs` | C2: managed node; tonic over the OpenSSL connector, no Pingora; applies snapshots through the `Apply` trait |
| Offline and staleness | `crates/gateway-distribution/src/{cache,clock,staleness,paths}.rs`, `crates/gateway-runtime/src/serve_gate.rs`, `crates/gateway-telemetry/src/server.rs` | C3b: disk cache and persisted fencing, startup wait and cache fallback, staleness limit and 503 `config_stale`, allowed roots, readiness endpoint on the metrics server's handler |
| Lua | `crates/gateway-lua/Cargo.toml`, `crates/gateway-lua/src/{lib,manifest,executor,capability,output}.rs` | Executor, budget, SDK output; tanpa route mutation |
| Telemetry | `crates/gateway-telemetry/Cargo.toml`, `crates/gateway-telemetry/src/{lib,metrics,logs,redaction}.rs` | Observability dan redaction; tidak menyimpan credential |
| Web console | `apps/web-console/{package.json,src/,tests/}` | U1–U4; browser UI, design tokens/DT Flow mapping, forms, diff dan capability-aware state; source belum dibuat |
| Managed console | `python/managed-console/{pyproject.toml,README.md,src/zaaf_console_managed/,tests/,tests/real_fleet.py}`, `apps/web-console/{src/managed,src/pages/managed,scripts/managed-*-stack.py,tests/e2e-managed*}`, `contracts/diff/golden.json` | U3m-a, U3m-b and U3m-c: console server (OIDC sign-in, sessions, allow-listed forwarder to the control plane, SPA), the managed views, the editors, the review and the publish flow, and the rollout operations with the step-up (halt, force promote, rollback, policy, Skip canary); one `zaaf-console-managed` per control plane |
| Local console | `python/local-console/` | U2; adapter opsional tanpa PostgreSQL, subprocess Rust bounded dan draft versioned; source belum dibuat |
| Ekstensi | Config/schema/IR + policy/runtime adapters dan CP/UI sesuai E1–E5 | CORS/transform/IP, identity, health, cache, OpenAPI; file dan field baru hanya setelah implementasi+test |
| CP | `python/control-plane/pyproject.toml`, `python/control-plane/src/gateway_control/{app,cli,settings,services,auth,rbac,validate,publish,nodes,audit,problems,logs}.py`, `python/control-plane/src/gateway_control/store/{pool,sets,drafts,validations,revisions,roles,audit,outbox,migrate,epochs,node_identities,node_status}.py`, `python/control-plane/src/gateway_control/distributor/{server,outbox_consumer,plan_cache,rollout_monitor,secret_provider,capabilities,status}.py` | C1: admin API, OIDC/RBAC, draft/validasi/publish, audit dan outbox; C2: registry node, fence, nodes view dan distributor mTLS gRPC; sejak K1a bagian yang memakai PostgreSQL saja (host dari inti distributor); plugin tidak berjalan di proses ini |
| Inti distributor | `python/distributor-core/{pyproject.toml,README.md,scripts/gen_proto.sh}`, `python/distributor-core/src/gateway_distributor/{server,sessions,snapshot,interfaces,identity,health,codes,digest,errors,logs,testing}.py`, `python/distributor-core/src/gateway_distributor/proto/`, `python/distributor-core/tests/` | K1a: server stream `Connect` yang dipakai bersama oleh control plane dan controller Kubernetes (K1c); tanpa database, tanpa rollout, tanpa Kubernetes; empat interface (`SnapshotSource`, `NodeRegistry`, `StatusSink`, `SourceGate`) dan `SecretProvider` opsional; dipasang dengan `pip install --no-deps --no-build-isolation -e ../distributor-core` setelah lock file host |
| Quota service opsional | `python/quota-service/`, quota RPC contract+Rust runtime adapter, migrations/tests | E8; proses admission terpisah dari CP, PostgreSQL authority hanya bila consumer-cluster quota diaktifkan; belum dibuat |
| Operations/cloud/SDK | `deploy/` HA/HPA, `docs/runbooks/`, integration/exporter/SDK adapter paths | E9–E13; path rinci dipin pada task; bukan cloud provisioning atau SaaS yang tersedia |
| Reverse proxy source/model | provider event/registry, file/Docker/Swarm adapters, native schema/IR/source types | R1/R2; target only, preserve pure compiler and one owner |
| Ingress/migration | controller Ingress/IngressClass/EndpointSlice adapters, own policy CRD/ExtensionRef and importer | R3; target only, no vendor CRD ownership claim |
| Edge transport/issuer | service graph/chain/ForwardAuth/transport adapters, cert resolver, optional L4/QUIC adapter paths | R4–R7; code not yet created; pin dependency/TLS boundary during feasibility |
| CP schema | `python/control-plane/src/gateway_control/migrations/{0001_initial,0002_distribution}.sql` | C1: deployment set, draft, validasi, revision, audit, outbox dan role override; C2: set_epochs, node_identities, node_status |
| Controller | `python/controller/pyproject.toml`, `python/controller/src/gateway_controller/{main,watch,queue,leader,service,reconcile,ownership,adapter,validate,tls_secrets,ledger,distribution,status,translate,permissions}.py` | Adapter Kubernetes, tanpa PostgreSQL wajib. K1c: `service` (menyambung controller, ledger, distributor dan status), `ownership` (set id, class claim, otorisasi pod), `adapter` (Gateway menjadi dokumen native), `validate` (`gatewayd check`), `tls_secrets`, `ledger` (ConfigMap), `distribution` (host untuk inti distributor), `status`; `translate` dan `permissions` menyusul di K2/K3 |
| Plugin server | `python/plugin-server/pyproject.toml`, `python/plugin-server/src/gateway_plugin_server/{main,config,limits,schema,strict_json,manifest,loader,uds,server,watchdog}.py`, `python/plugin-server/src/gateway_plugin_sdk/{types,hook}.py`, `contracts/config/python-plugin-v1.schema.json` | Runtime plugin terpisah (C4c), tanpa DB/admin credential; satu proses, satu event loop; plugin dimuat sekali saat start |
| Generated contracts | `crates/gateway-distribution/src/proto/gateway.control.v1.rs` dan `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs` (`cargo run -p proto-gen`), `python/distributor-core/src/gateway_distributor/proto/` dan `python/plugin-server/src/gateway_plugin_server/proto/` (`scripts/gen_proto.sh` pada masing-masing) | Dihasilkan dari `contracts/proto`, di-commit, diperiksa drift di CI. Menaikkan `grpcio-tools` berarti membangkitkan ulang kedua pohon Python |
| Linux packaging | `deploy/vm/{gatewayd.service,gatewayd-managed.service,gateway-plugin.service,gatewayd.service.d/python-plugins.conf,gatewayd-managed.service.d/python-plugins.conf,gateway-control.service,gateway-distributor.service,plugin-server.json,install.sh,uninstall.sh}` | User, directories, permissions, lifecycle; uninstall tidak menghapus config tanpa opsi eksplisit; `gatewayd-managed.service` untuk node managed (C3, `docs/runbooks/managed.md`); opsi `--with-python-plugins` memasang plugin server dan hanya itu yang dihapus `uninstall.sh` (C4c, `docs/runbooks/python-plugins.md`); pada node managed dipasang bersama drop-in `gatewayd-managed.service.d` (C4d, bagian 8 runbook yang sama); `gateway-control.service` dan `gateway-distributor.service` adalah unit contoh untuk control plane dan distributor dengan core dump mati (E2a, `docs/runbooks/managed.md` bagian 14a), tidak dipasang dan tidak ikut tarball rilis |
| Container | `deploy/Dockerfile.gatewayd`, `deploy/Dockerfile.control-plane`, `deploy/Dockerfile.controller` | Non-root multi-stage build dengan base image terpin |
| Kubernetes | `deploy/kubernetes/base/{deployment,service,rbac,controller}.yaml`, `deploy/helm/` | Preview pre-provisioned, kemudian packaging setelah uji |
| CI | `.github/workflows/{rust,python,contracts,protocol,kubernetes,controller,release,nightly}.yml` (`nightly.yml`: outage CP 30 menit dengan timeline sebagai artifact, C3) | Pemeriksaan sesuai scope, tidak melewati gate konformansi |

## Kepemilikan dan interface

- Rust data-plane owner: binary, config, runtime, policy, Lua, telemetry.
- Python management owner: CP, publikasi, auth admin, distributor, migrasi.
- Kubernetes owner: reconcile, dependency graph, permissions, status dan suite.
- Frontend/local console owner: app shell, token dan DT Flow, forms/a11y, local adapter U2 dan state sinkron dengan backend.
- Quality/release owner: contract matrix, protocol fixtures, failure tests, artefak.

Ini peran, bukan asumsi jumlah orang. Satu orang dapat memegang beberapa peran. Contract change harus memperbarui produsen dan konsumen dalam satu perubahan yang dapat direview.

Library yang dipisahkan hanya yang memiliki batas konkret. Tidak ada service terpisah untuk router, policy engine, logger, atau compiler. Integrasi eksternal menggunakan typed result dan deadline, bukan abstraction layer untuk setiap function.

Acuan visual: [UI/UX](ui/WEB_CONSOLE_DESIGN.md), [design system](ui/DESIGN_SYSTEM.md), [konsep v2](ui/concepts/zaaf-gracia-routes-purple-v2.png). Font binary tidak berada dalam repo. Penambahan UI tidak mengubah arah dependency compiler Rust atau membuat Python wajib bagi standalone CLI.

E7 memerlukan model/migration environment/artifact/promotion pada CP dan UI; E8 consumer/plan/subscription/ledger serta quota service optional. K8s-native tetap tanpa CP database wajib; quota cluster menambahkan dependency sendiri bila dipilih. [Cakupan v0.3](SCREENSHOT_COVERAGE_V0.3.md).

Reverse proxy views R8 memakai app-console canonical resource IDs/ETags dan shared source registry; tidak ada kedua route/upstream database. Lihat [workstream](REVERSE_PROXY_INGRESS.md) dan [menu](ui/REVERSE_PROXY_INGRESS_MENU.md). Additional adapter packages/processes hanya dibuat bila gate dan boundary membutuhkannya.
