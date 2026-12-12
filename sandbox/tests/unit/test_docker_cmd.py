"""MOCKED/pure tests: the docker argv we build. Nothing is executed."""
from pathlib import Path

import pytest

import run_case as rc

CFG = rc.RunnerConfig()
P = Path("/h")


def pairs(argv):
    return list(zip(argv, argv[1:]))


@pytest.mark.parametrize("argv", [
    rc.build_compile_cmd(CFG, "n", P / "src", "p.cbl", P / "bin"),
    rc.build_cobol_run_cmd(CFG, "n", P / "bin", P / "in.dat", P / "out"),
    rc.build_python_run_cmd(CFG, "n", P / "c.py", P / "harness", P / "in.dat", P / "out", P / "meta"),
], ids=["compile", "cobol_run", "python_run"])
def test_security_flags_present(argv):
    assert argv[:2] == ["docker", "run"]
    assert "--rm" in argv and "--read-only" in argv
    assert ("--network", "none") in pairs(argv)
    assert ("--cap-drop", "ALL") in pairs(argv)
    assert ("--security-opt", "no-new-privileges") in pairs(argv)
    assert ("--user", "10001:10001") in pairs(argv)
    assert ("--memory", "256m") in pairs(argv) and ("--memory-swap", "256m") in pairs(argv)
    assert ("--pids-limit", "64") in pairs(argv) and ("--cpus", "1.0") in pairs(argv)
    assert ("-e", "LANG=C") in pairs(argv) and ("-e", "TZ=UTC") in pairs(argv)
    for forbidden in ("--privileged", "-p", "--publish", "--network=host", "--pid=host"):
        assert forbidden not in argv


def mounts(argv):
    return [v for k, v in pairs(argv) if k == "--mount"]


def test_inputs_and_code_are_readonly_outputs_are_writable():
    argv = rc.build_python_run_cmd(CFG, "n", P / "c.py", P / "harness", P / "in.dat", P / "out", P / "meta")
    by_target = {m.split("target=")[1].split(",")[0]: m for m in mounts(argv)}
    for ro in ("/work/code/candidate.py", "/work/harness", "/work/in/input.dat"):
        assert by_target[ro].endswith(",readonly")
    assert not by_target["/work/out"].endswith(",readonly")


def test_python_tmpfs_is_noexec_cobol_is_not():
    py = rc.build_python_run_cmd(CFG, "n", P / "c.py", P / "harness", P / "in.dat", P / "out", P / "meta")
    co = rc.build_cobol_run_cmd(CFG, "n", P / "bin", P / "in.dat", P / "out")
    assert any(v.startswith("/work/tmp") and "noexec" in v for k, v in pairs(py) if k == "--tmpfs")
    assert not any("noexec" in v for k, v in pairs(co) if k == "--tmpfs")


def test_cobol_run_maps_assign_env_and_binary_is_readonly():
    argv = rc.build_cobol_run_cmd(CFG, "n", P / "bin", P / "in.dat", P / "out")
    assert ("-e", "DD_INFILE=/work/in/input.dat") in pairs(argv)
    assert any(m.endswith("target=/work/bin,readonly") for m in mounts(argv))
    assert argv[-1] == "/work/bin/prog"


def test_compile_uses_configured_flags_and_image():
    cfg = rc.RunnerConfig(cobc_flags=("-x", "-std=ibm"), cobol_image="img:1")
    argv = rc.build_compile_cmd(cfg, "n", P / "src", "p.cbl", P / "bin")
    tail = argv[argv.index("img:1") + 1:]
    assert tail == ["cobc", "-x", "-std=ibm", "-o", "/work/bin/prog", "/work/src/p.cbl"]


def test_windows_style_paths_do_not_break_mount_spec():
    spec = rc._mount(Path("C:/Users/me/runs/r1/in.dat"), "/work/in/input.dat", True)[1]
    assert spec.startswith("type=bind,source=") and spec.endswith("target=/work/in/input.dat,readonly")


@pytest.mark.parametrize("what", ["run_id", "case_id"])
@pytest.mark.parametrize("bad", [".", ".."])
def test_dot_and_dotdot_rejected(bad, what):
    with pytest.raises(ValueError):
        rc._check_id(bad, what)


@pytest.mark.parametrize("ok_id", ["a.b", "a..b", "a..", "a.", "BV-002", "x_1.v2", "A", "0"])
def test_other_ids_with_dots_still_accepted(ok_id):   # guards against over-tightening
    assert rc._check_id(ok_id, "case_id") == ok_id


@pytest.mark.parametrize("bad", [".a", "..a", "...", "-.", "_a"])
def test_leading_dot_ids_were_already_rejected_by_the_regex(bad):   # unchanged behaviour, pinned
    with pytest.raises(ValueError):
        rc._check_id(bad, "case_id")


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "-rf", "a b", "x" * 65, "a;b"])
def test_unsafe_ids_rejected(bad):
    with pytest.raises(ValueError):
        rc._check_id(bad, "case_id")


# ---- review-round additions: fsize ulimit, label, launcher/meta channel -----

@pytest.mark.parametrize("argv,expected", [
    (rc.build_cobol_run_cmd(CFG, "n", P / "bin", P / "in.dat", P / "out"), CFG.output_file_cap_bytes),
    (rc.build_python_run_cmd(CFG, "n", P / "c.py", P / "harness", P / "in.dat", P / "out", P / "meta"), CFG.output_file_cap_bytes),
    (rc.build_compile_cmd(CFG, "n", P / "src", "p.cbl", P / "bin"), CFG.compile_file_cap_bytes),
], ids=["cobol", "python", "compile"])
def test_fsize_ulimit_and_label_present(argv, expected):
    assert ("--ulimit", f"fsize={expected}:{expected}") in pairs(argv)
    assert ("--label", rc.MANAGED_LABEL) in pairs(argv)


def test_python_runs_via_launcher_with_meta_mount_separate_from_out():
    argv = rc.build_python_run_cmd(CFG, "n", P / "c.py", P / "harness", P / "in.dat", P / "out", P / "meta")
    assert argv[-4:] == ["-s", "/work/harness/verishift_run.py", "/work/code/candidate.py"][-3:] or \
        argv[-3:] == ["-s", "/work/harness/verishift_run.py", "/work/code/candidate.py"]
    assert ("-e", "VERISHIFT_META_DIR=/work/meta") in pairs(argv)
    targets = {m.split("target=")[1].split(",")[0]: m for m in mounts(argv)}
    assert "/work/meta" in targets and not targets["/work/meta"].endswith(",readonly")
    assert targets["/work/meta"] != targets["/work/out"]


# ---- milestone: no registry pulls, optional stdin -----------------------------

ALL_THREE = [
    rc.build_compile_cmd(CFG, "n", P / "src", "p.cbl", P / "bin"),
    rc.build_cobol_run_cmd(CFG, "n", P / "bin", P / "in.dat", P / "out"),
    rc.build_python_run_cmd(CFG, "n", P / "c.py", P / "harness", P / "in.dat", P / "out", P / "meta"),
    rc.build_cobol_run_cmd(CFG, "n", P / "bin", P / "in.dat", P / "out", stdin=True),
    rc.build_python_run_cmd(CFG, "n", P / "c.py", P / "harness", P / "in.dat", P / "out", P / "meta", stdin=True),
]


@pytest.mark.parametrize("argv", ALL_THREE, ids=["compile", "cobol", "python", "cobol_stdin", "python_stdin"])
def test_never_pulls_from_a_registry(argv):
    # A missing local image must fail (infra_error), never be fetched under the same name from a registry.
    assert ("--pull", "never") in pairs(argv)
    assert argv.index("--pull") < argv.index(CFG.cobol_image if CFG.cobol_image in argv else CFG.python_image)


def test_stdin_flag_absent_by_default():
    for argv in ALL_THREE[:3]:
        assert "-i" not in argv and "--interactive" not in argv


@pytest.mark.parametrize("argv,image", [
    (ALL_THREE[3], CFG.cobol_image), (ALL_THREE[4], CFG.python_image)], ids=["cobol", "python"])
def test_stdin_mode_adds_interactive_before_the_image_and_keeps_the_file_mount(argv, image):
    assert argv.count("-i") == 1 and argv.index("-i") < argv.index(image)   # after the image it would be a program arg
    assert "-t" not in argv and "--tty" not in argv                           # a TTY would alter the bytes
    assert any("target=/work/in/input.dat,readonly" in m for m in mounts(argv))
