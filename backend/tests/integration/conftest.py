"""Docker integration tests for the backend pipeline (INTEGRATION level: real Docker, real images).

Every test here is marked `integration` and needs a running Docker daemon plus the two images built by
`python sandbox/scripts/build_images.py`. The runner uses `docker run --pull never`, so nothing is pulled here.

Without them the tests are SKIPPED, with a reason that says so. A skipped test is NOT integration evidence.
Set VERISHIFT_REQUIRE_DOCKER=1 (CI, or when collecting evidence) to turn every such skip into a FAILURE.
"""
from __future__ import annotations

import os
import shutil
import subprocess

import pytest

IMAGES = ("verishift-cobol:dev", "verishift-python:dev")


def _docker_problem() -> str | None:
    if not shutil.which("docker"):
        return "the docker CLI is not on PATH"
    try:
        if subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode != 0:
            return "no running Docker daemon"
        missing = [img for img in IMAGES
                   if subprocess.run(["docker", "image", "inspect", img], capture_output=True, timeout=20).returncode]
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"docker did not respond ({type(exc).__name__})"
    if missing:
        return f"image(s) not built: {', '.join(missing)} (run python sandbox/scripts/build_images.py)"
    return None


@pytest.fixture(scope="session")
def docker_ready() -> None:
    problem = _docker_problem()
    if problem is None:
        return
    message = f"{problem}; this is NOT integration evidence"
    if os.environ.get("VERISHIFT_REQUIRE_DOCKER") == "1":
        pytest.fail(f"VERISHIFT_REQUIRE_DOCKER=1 but {message}")
    pytest.skip(message)
