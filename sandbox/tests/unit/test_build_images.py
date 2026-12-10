"""Pure-function tests of the image build script (no Docker is run)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import build_images as bi  # noqa: E402

LOCK = json.loads(bi.LOCK.read_text())


def test_unpinned_uses_floating_tag_and_is_reported():
    unpinned_lock = {
        key: dict(entry, digest=None)
        for key, entry in LOCK.items()
        if isinstance(entry, dict)
    }
    assert bi.base_ref(unpinned_lock["cobol"]) == "ubuntu:24.04"
    assert bi.base_ref(unpinned_lock["python"]) == "python:3.12-slim"
    assert set(bi.unpinned(unpinned_lock)) == {"cobol", "python"}


def test_pinned_uses_digest():
    entry = dict(LOCK["python"], digest="sha256:" + "a" * 64)
    assert bi.base_ref(entry) == "python@sha256:" + "a" * 64
    assert bi.unpinned({"python": entry}) == []


def test_current_lock_is_pinned():
    assert bi.unpinned(LOCK) == []
    assert bi.base_ref(LOCK["cobol"]) == (
        "ubuntu@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391"
    )
    assert bi.base_ref(LOCK["python"]) == (
        "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
    )


def test_build_cmd_passes_base_and_version_assertions():
    cobol_cmd = bi.build_cmd("cobol", LOCK["cobol"])
    assert any(arg.startswith("BASE=ubuntu@sha256:") for arg in cobol_cmd)
    assert "EXPECT_COBC=3.1.2" in cobol_cmd
    assert "verishift-cobol:dev" in cobol_cmd

    python_cmd = bi.build_cmd("python", LOCK["python"])
    assert any(arg.startswith("BASE=python@sha256:") for arg in python_cmd)
    assert "EXPECT_PY=3.12" in python_cmd


def test_parse_repo_digest():
    out = json.dumps(["python@sha256:" + "b" * 64])
    assert bi.parse_repo_digest(out, "python") == "sha256:" + "b" * 64
    assert bi.parse_repo_digest("[]", "python") is None


def test_lock_file_matches_dockerfile_defaults():
    assert "ARG BASE=" + LOCK["cobol"]["base"] in (
        bi.ROOT / "cobol/Dockerfile"
    ).read_text()
    assert "ARG BASE=" + LOCK["python"]["base"] in (
        bi.ROOT / "python/Dockerfile"
    ).read_text()
