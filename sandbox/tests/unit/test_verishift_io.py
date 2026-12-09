"""Unit tests for the verishift_io adapter (no Docker, no COBOL)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "harness"))
import verishift_io as vio  # noqa: E402


def test_open_input_reads_exact_text(tmp_path, monkeypatch):
    f = tmp_path / "in.dat"
    f.write_bytes(b"000100000\n")
    monkeypatch.setenv(vio.ENV_INPUT, str(f))
    with vio.open_input() as fh:
        assert fh.read() == "000100000\n"


def test_open_input_requires_env(monkeypatch):
    monkeypatch.delenv(vio.ENV_INPUT, raising=False)
    with pytest.raises(vio.AdapterError):
        vio.open_input()


def test_open_output_writes_lf_only(tmp_path, monkeypatch):
    monkeypatch.setenv(vio.ENV_OUTPUT_DIR, str(tmp_path))
    with vio.open_output("report.txt") as fh:
        fh.write("A\nB\n")
    assert (tmp_path / "report.txt").read_bytes() == b"A\nB\n"


@pytest.mark.parametrize("bad", ["../x", "a/b", "", ".hidden", "a\\b", "x..y/z", "/etc/passwd"])
def test_open_output_rejects_unsafe_names(tmp_path, monkeypatch, bad):
    monkeypatch.setenv(vio.ENV_OUTPUT_DIR, str(tmp_path))
    with pytest.raises(vio.AdapterError):
        vio.open_output(bad)
