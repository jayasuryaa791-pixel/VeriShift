"""Guards the Docker integration fixture against building floating-tag images over the digest-pinned ones.

No Docker is run. The integration tests use the tags in RunnerConfig; sandbox/scripts/build_images.py builds the same
tags from the digest-pinned bases in sandbox/images.lock.json. A plain `docker build <context>` would use the
Dockerfiles' floating-tag defaults and silently replace the pinned images, so the fixture must use build_commands().
"""
import json
import re
import sys
from pathlib import Path

import run_case as rc

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "sandbox" / "scripts"))
import build_images as bi  # noqa: E402

LOCK = json.loads(bi.LOCK.read_text())
E2E = (ROOT / "sandbox" / "tests" / "integration" / "test_docker_e2e.py").read_text(encoding="utf-8")


def test_lock_file_builds_exactly_the_tags_the_runner_uses():
    cfg = rc.RunnerConfig()
    assert set(bi.build_commands(LOCK)) == {cfg.cobol_image, cfg.python_image}


def test_every_build_command_uses_a_digest_pinned_base():
    for tag, cmd in bi.build_commands(LOCK).items():
        base = next(a for a in cmd if a.startswith("BASE="))
        assert re.fullmatch(r"BASE=[^@\s]+@sha256:[0-9a-f]{64}", base), (tag, base)
        assert cmd[:2] == ["docker", "build"] and cmd[cmd.index("-t") + 1] == tag


def test_commands_match_what_build_images_main_runs(capsys):
    assert bi.main(["--print"]) == 0
    printed = capsys.readouterr().out.strip().splitlines()
    assert printed == [" ".join(c) for c in bi.build_commands(LOCK).values()]


def test_integration_fixture_builds_with_build_images_not_a_plain_docker_build():
    assert "bi.build_commands(" in E2E
    assert 'docker("build"' not in E2E and "docker('build'" not in E2E
