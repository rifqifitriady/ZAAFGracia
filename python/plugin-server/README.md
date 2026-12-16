# gateway-plugin-server

Optional external Python plugins for ZAAF Gracia (milestone C4, spec
`docs/design/specs/2026-12-16-python-plugin-c4-design.md`). A plugin runs in this
separate, local process; `gatewayd` calls it over a Unix domain socket at one point of the
request path (before the upstream is chosen) and never starts it.

Status: C4a only. This directory holds the generated wire contract
(`src/gateway_plugin_server/proto`, from `contracts/proto/gateway/plugin/v1/plugin.proto`).
The server, the loader, the limits, the `gateway_plugin_sdk` package and the systemd unit
arrive with C4c.

Regenerate the contract after changing `plugin.proto` (needs the `codegen` extra):

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[codegen,test]'
scripts/gen_proto.sh .venv/bin/python
.venv/bin/python -m pytest -q
```
