"""The spatial-ladder colour panel and fill in the design page (tests/test_ladder_editor.mjs): the method switch,
the model status and actions, and the colour.method = spatial-ladder a fill writes."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_web_ladder_panel_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    out = subprocess.run([node, str(ROOT / "tests/test_ladder_editor.mjs")], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
