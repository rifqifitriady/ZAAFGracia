"""ZAAF Gracia control plane: drafts, validation, publication and audit for managed gateways."""

__version__ = "0.2.0"

# The control plane imports the distributor core (`python/distributor-core`), a sibling package that is
# installed by its own command: it is not a dependency in pyproject.toml, because pip would look for it
# on an index and the hash-checked `--no-deps` install would stop working. A checkout updated without
# that command fails here, with one line that names it, instead of with a ModuleNotFoundError from a
# later import. The `gateway-control` command (`gateway_control_entry`) prints that line.
try:
    import gateway_distributor  # noqa: F401
except ModuleNotFoundError as error:
    if error.name != "gateway_distributor":
        raise
    raise ModuleNotFoundError(
        "the distributor core package is not installed; from python/control-plane run `pip install --no-deps --no-build-isolation -e ../distributor-core`",
        name="gateway_distributor",
    ) from None
