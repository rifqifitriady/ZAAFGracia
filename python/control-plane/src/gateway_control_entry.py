"""The `gateway-control` command. It lives outside the `gateway_control` package on purpose: importing
that package checks that the distributor core is installed and raises `ModuleNotFoundError` when it is
not, and a command inside the package could not catch that. Here the error becomes one line on stderr
and exit status 1, with no traceback."""

from __future__ import annotations

import sys


def main() -> int:
    try:
        from gateway_control.cli import main as run
    except ModuleNotFoundError as error:
        if error.name != "gateway_distributor":
            raise
        print(f"gateway-control: error: {error}", file=sys.stderr)
        return 1
    return run()
