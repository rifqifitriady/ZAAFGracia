"""The `gateway-control` command. It lives outside the `gateway_control` package on purpose: importing
that package checks that the distributor core is installed and raises `ModuleNotFoundError` when it is
not, and a command inside the package could not catch that. Here the error becomes one line on stderr
and exit status 4, with no traceback."""

from __future__ import annotations

import sys

# `gateway_control.cli` uses 0 to 3; it cannot be imported here, because it is the module whose import fails.
EXIT_CORE_MISSING = 4


def main() -> int:
    try:
        from gateway_control.cli import main as run
    except ModuleNotFoundError as error:
        if error.name != "gateway_distributor":
            raise
        print(f"gateway-control: error: {error}", file=sys.stderr)
        return EXIT_CORE_MISSING
    return run()
