# gateway-distributor: the distributor core

The `ConfigurationService.Connect` stream server that the control plane (`python/control-plane`) and
the Kubernetes controller (`python/controller`) share. Import name: `gateway_distributor`. It has no
database and no knowledge of rollouts or Kubernetes. See the design in
`docs/design/specs/2026-12-24-kubernetes-k1-design.md` (§4.3).

A host installs its own third-party packages from its hash-checked lock file first, then this package
without dependencies:

```sh
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e ../distributor-core
```

Tests (no database, no gatewayd): `../control-plane/.venv/bin/python -m pytest -q` from this directory.
