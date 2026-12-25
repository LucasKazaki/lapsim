"""Windows source launchers must not silently use a different editable tree."""

import importlib.util
import json
import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "scripts/check_desktop.py"


def test_wrong_tree_refused_before_app_import(tmp_path):
    # Running an actual copy of the preflight against this test installation
    # must refuse the mismatch before any attempt to open a display.
    copy = tmp_path / "another source" / "scripts" / CHECK.name
    copy.parent.mkdir(parents=True)
    copy.write_bytes(CHECK.read_bytes())
    result = subprocess.run(
        [sys.executable, "-B", str(copy)],
        cwd=tmp_path,
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert b"another LapSim installation" in result.stderr
    assert b"TclError" not in result.stderr


@pytest.mark.parametrize("dev", [False, True])
def test_check_setup_marker_does_not_install_or_rewrite(tmp_path, dev):
    spec = importlib.util.spec_from_file_location("desktop_check", CHECK)
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    marker = tmp_path / ".lapsim-ready.json"
    # A markerless editable install is supported by the PowerShell setup.
    checker.check_project(marker)
    assert not marker.exists()
    valid = {
        "schema": 1,
        "dependency_sha256": sha256((ROOT / "pyproject.toml").read_bytes()).hexdigest(),
        "source_root": str(ROOT),
        "python": list(sys.version_info[:3]),
        "dev": dev,
    }
    marker.write_text(json.dumps(valid), encoding="utf-8")
    before = (marker.read_bytes(), marker.stat().st_mtime_ns)
    checker.check_project(marker)
    assert (marker.read_bytes(), marker.stat().st_mtime_ns) == before
    for change in (
        {"dependency_sha256": "0" * 64},
        {"source_root": str(tmp_path)},
        {"dev": 1},
        {"python": [3, 8, 0]},
        {"schema": True},
    ):
        marker.write_text(json.dumps(valid | change), encoding="utf-8")
        before = (marker.read_bytes(), marker.stat().st_mtime_ns)
        with pytest.raises(RuntimeError, match="setup marker"):
            checker.check_project(marker)
        assert (marker.read_bytes(), marker.stat().st_mtime_ns) == before
    marker.write_text("broken", encoding="utf-8")
    with pytest.raises(RuntimeError, match="setup marker"):
        checker.check_project(marker)
