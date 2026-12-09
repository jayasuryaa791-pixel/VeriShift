import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "runner"))
sys.path.insert(0, str(TESTS.parent / "harness"))


def docker_daemon_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def pytest_collection_modifyitems(config, items):
    have_docker = None
    for item in items:
        if "native" in item.keywords and not shutil.which("cobc"):
            item.add_marker(pytest.mark.skip(reason="cobc (GnuCOBOL) not on PATH"))
        if "integration" in item.keywords:
            if have_docker is None:
                have_docker = docker_daemon_available()
            if not have_docker:
                item.add_marker(pytest.mark.skip(reason="no running Docker daemon"))
