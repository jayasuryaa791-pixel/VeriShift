"""Backend test isolation. Pytest imports this file before any backend test module imports the app.

`app.config.settings` and the SQLAlchemy engine in `app.db` are built once, at import time, from environment
variables (and from a `.env` file for any variable that is not already set). So this file sets those variables
here, unconditionally, before the app can be imported:

- DATABASE_URL and ARTIFACTS_DIR always point into a fresh temporary directory for this test session. An
  existing value is deliberately OVERRIDDEN, never reused, so a developer's real database or project directory
  can never receive test data. The directory is created under $RUNNER_TEMP when it is set (GitHub Actions), and
  under the system temp directory otherwise.
- GEMINI_API_KEY is set to an empty string, so a key in `.env` can never reach a test: automated tests use a
  fake translator and must never call Gemini. Tests that need a key set one themselves with monkeypatch.
"""
from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

import pytest

if "app.config" in sys.modules or "app.db" in sys.modules:  # pragma: no cover - guards against import order
    raise RuntimeError(
        "backend/tests/conftest.py ran after app.config/app.db were imported; the test database and artifact "
        "paths could not be isolated. Something imported the app before pytest loaded this conftest."
    )

_BASE = os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
TEST_STATE_DIR = Path(tempfile.mkdtemp(prefix="verishift-tests-", dir=_BASE)).resolve()
TEST_DATABASE_PATH = TEST_STATE_DIR / "test.db"
TEST_ARTIFACTS_DIR = TEST_STATE_DIR / "artifacts"

os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DATABASE_PATH.as_posix()}"
os.environ["ARTIFACTS_DIR"] = str(TEST_ARTIFACTS_DIR)
os.environ["GEMINI_API_KEY"] = ""

from app.config import settings  # noqa: E402  (must come after the environment is set)
from app.db import engine  # noqa: E402

if Path(settings.artifacts_dir).resolve() != TEST_ARTIFACTS_DIR or engine.url.database != TEST_DATABASE_PATH.as_posix():
    raise RuntimeError(  # pragma: no cover
        f"test isolation failed: artifacts_dir={settings.artifacts_dir!r}, database={engine.url.database!r}"
    )


def _remove_test_state() -> None:
    engine.dispose()  # release the SQLite file so Windows can delete it
    shutil.rmtree(TEST_STATE_DIR, ignore_errors=True)


atexit.register(_remove_test_state)


@pytest.fixture
def no_host_processes(monkeypatch):
    """Any attempt to start a host process while the fixture is active fails the test (unit tests must never run
    COBOL, a candidate, Docker or anything else on the host)."""
    def boom(*a, **k):
        raise AssertionError(f"host process started: {a[:1]}")
    for name in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, boom)
    monkeypatch.setattr(os, "system", boom)


@pytest.fixture(autouse=True)
def _forbid_real_runner_engine(request, monkeypatch):
    """Non-integration tests must never build the real RunnerEngine (Docker).

    Every attempt is RECORDED before it raises, and teardown fails the test if anything was recorded. Application
    code may catch the exception (the orchestrator turns stage errors into a failed attempt), but it cannot reach
    the record or the teardown check. Tests that need an engine replace runner_adapter.engine_factory with a
    FakeEngine factory; their monkeypatch runs after this fixture, so it overrides the guard."""
    if request.node.get_closest_marker("integration"):
        yield
        return

    from app.services import runner_adapter

    attempts: list[str] = []

    def _refuse(where: str):
        def refuse(*args, **kwargs):
            stack = "".join(traceback.format_stack(limit=12)[:-1])
            attempts.append(f"{where} called with {args[:1]!r}\n{stack}")
            raise AssertionError(f"real RunnerEngine requested via {where} in a non-integration test")
        return refuse

    # Primary: the hook the orchestrator reads at call time.
    monkeypatch.setattr(runner_adapter, "engine_factory", _refuse("runner_adapter.engine_factory"))
    # Backstop: default_engine_factory loads run_case through this module global, so any path to the real engine
    # (e.g. a test wiring default_engine_factory explicitly) is caught even if engine_factory was overridden.
    monkeypatch.setattr(runner_adapter, "_load_run_case", _refuse("runner_adapter._load_run_case"))

    yield

    if attempts:
        pytest.fail(
            f"{len(attempts)} attempt(s) to use the real RunnerEngine in a non-integration test "
            f"(the exception may have been caught by application code):\n\n" + "\n---\n".join(attempts),
            pytrace=False,
        )
