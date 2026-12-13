import shutil
import subprocess
from pathlib import Path

import pytest


def test_live_dashboard_with_synthetic_dom_and_timers():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to run the standalone frontend tests")
    test_file = Path(__file__).with_name("live_frontend.test.mjs")
    result = subprocess.run(
        [node, "--test", str(test_file)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
