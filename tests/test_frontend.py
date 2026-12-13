import shutil
import subprocess
from pathlib import Path

import pytest


def test_frontend_module_with_node():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to run the standalone frontend tests")
    test_file = Path(__file__).with_name("frontend.test.mjs")
    completed = subprocess.run(
        [node, "--test", str(test_file)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
