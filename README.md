# ZAAF Gracia API Gateway

![ZAAF Gracia](assets/brand/zaaf-gracia-logo.png)

Open-source API Gateway for VM and Kubernetes: a Rust/Pingora data plane, bounded Lua plugins, and optional Python management components.

## Status

This repository starts from the **v0.4 documentation baseline** (PRD, technical design, ADRs, implementation plan, UI/brand specs, config schema, and proto contracts). The implementation is being written fresh against these documents.

The documents describe F0/F1/V1 as "tested locally": that evidence refers to an earlier prototype and **does not apply to the code in this repository**. Treat every capability in `docs/` as a target until it has code and tests here.

| Component | State |
|---|---|
| Web console U1 (`apps/web-console`) | Prototype: edits one in-memory draft of the example config; structure-only schema check; not connected to a gateway. Validate/Explain/Apply disabled (need U2/U3). |

## Layout

| Path | Contents |
|---|---|
| `docs/` | PRD, technical design, ADRs, implementation plan, acceptance matrix, UI and brand specs |
| `contracts/` | Native config JSON Schema, Lua plugin manifest schema, control/plugin proto |
| `examples/` | Standalone and Kubernetes example configurations |
| `assets/brand/` | Logo |

Start with [docs/PRD.md](docs/PRD.md), then [docs/TECHNICAL_DESIGN.md](docs/TECHNICAL_DESIGN.md) and [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md).

## License

GNU General Public License v3.0. See [LICENSE](LICENSE).
