"""A source checkout without the distributor core stops with the command that installs it (K1 design 4.1)."""

from __future__ import annotations

import subprocess
import sys


def test_a_missing_core_is_named_with_the_install_command() -> None:
    code = "import sys\nsys.modules['gateway_distributor'] = None\nimport gateway_controller\n"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "pip install --no-deps -e ../distributor-core" in result.stderr
    assert "ModuleNotFoundError" in result.stderr


def test_the_core_that_is_installed_imports_cleanly() -> None:
    result = subprocess.run([sys.executable, "-c", "import gateway_controller, gateway_distributor"], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
