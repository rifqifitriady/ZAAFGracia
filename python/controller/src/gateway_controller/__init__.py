"""ZAAF Gracia Kubernetes controller."""

try:
    import gateway_distributor  # noqa: F401  (the shared distributor core; it is a separate package)
except ModuleNotFoundError as error:
    if error.name != "gateway_distributor":
        raise
    raise ModuleNotFoundError(
        "the distributor core is not installed: run `pip install --no-deps -e ../distributor-core` "
        "from python/controller before installing the controller (the controller image has it already)",
        name="gateway_distributor",
    ) from None

__version__ = "0.1.0"
