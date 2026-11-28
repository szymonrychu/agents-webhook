import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    ("args", "code", "out"),
    [
        (["branch", "main", "abcdef1234567"], 0, "0.1.0-main.abcdef1"),
        (["tag", "v0.1.0", "abcdef1234567"], 2, ""),
        (["tag", "v9.9.9", "abcdef1234567"], 2, ""),
        (["branch", "feature", "abcdef1234567"], 2, ""),
    ],
)
def test_chart_version_script(args, code, out):
    r = subprocess.run(
        [str(ROOT / "scripts/chart-version.sh"), *args], capture_output=True, text=True
    )
    assert r.returncode == code
    assert r.stdout.strip() == out
    if code == 2:
        assert r.stdout == ""
