"""A control plane started without the distributor core says what to install, in one line, instead of a
`ModuleNotFoundError` from whichever module imports it first."""

from __future__ import annotations

import subprocess
import sys

from gateway_control.cli import EXIT_OK, EXIT_PENDING, EXIT_UNAVAILABLE, EXIT_USAGE

COMMAND = "pip install --no-deps --no-build-isolation -e ../distributor-core"
# `sys.modules[name] = None` makes `import name` fail as if the package were not installed.
HIDE_THE_CORE = "import sys; sys.modules['gateway_distributor'] = None\n"


def run(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)


def test_importing_the_package_without_the_core_raises_one_line_that_names_the_install_command() -> None:
    result = run(HIDE_THE_CORE + "try:\n    import gateway_control\nexcept ModuleNotFoundError as error:\n    print(error.name)\n    print(error)\n")
    name, message = result.stdout.splitlines()
    assert (result.returncode, result.stderr, name) == (0, "", "gateway_distributor")
    assert COMMAND in message


def test_the_command_prints_that_line_and_exits_4_without_a_traceback() -> None:
    call = "import sys, gateway_control_entry\nsys.exit(gateway_control_entry.main())\n"
    missing = run(HIDE_THE_CORE + call)
    lines = missing.stderr.strip().splitlines()
    assert missing.returncode == 4 and len(lines) == 1, missing.stderr
    assert 4 not in (EXIT_OK, EXIT_PENDING, EXIT_USAGE, EXIT_UNAVAILABLE), "the status is its own, not one of the commands'"
    assert lines[0].startswith("gateway-control: error:") and COMMAND in lines[0]
    assert missing.stdout == ""
    present = run("import sys\nsys.argv = ['gateway-control', '--help']\n" + call)
    assert present.returncode == 0 and present.stdout.startswith("usage: gateway-control"), present.stderr
