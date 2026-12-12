"""MOCKED tests of RunnerEngine: a scripted fake ContainerRunner stands in for Docker.

They check status mapping, contract validity, hashing and file handling.
They do NOT prove anything about real containers or real GnuCOBOL.
"""
import hashlib
from pathlib import Path

import pytest

import run_case as rc
from app.schemas.runner import RunnerResult


class FakeContainers:
    """Returns scripted outcomes in order; can write files into the out dir to simulate programs.

    For Python runs it also simulates verishift_run.py's readiness marker (meta/ready), as the real launcher writes
    it before the candidate starts. ready=False simulates a launcher whose output or meta folder was not writable."""

    def __init__(self, *outcomes, on_run=None, ready=True):
        self.outcomes = list(outcomes)
        self.on_run = on_run
        self.ready = ready
        self.calls = []

    def run(self, argv, name, timeout_s, cap_bytes, watch=None):
        self.calls.append((list(argv), name, timeout_s, cap_bytes))
        self.watch = watch
        if self.ready and any("target=/work/meta" in a for a in argv):
            (meta_dir_from(argv) / rc.READY_FILE).write_text("ready")
        if self.on_run:
            self.on_run(argv)
        return self.outcomes.pop(0)

    def image_id(self, image):
        return "sha256:fakeimage-" + image

    def remove_labelled(self):
        return []


def out_dir_from(argv):
    for k, v in zip(argv, argv[1:]):
        if k == "--mount" and "target=/work/out" in v:
            return Path(v.split("source=")[1].split(",target=")[0])
    raise AssertionError("no /work/out mount")


@pytest.fixture
def files(tmp_path):
    inp = tmp_path / "in.dat"
    inp.write_bytes(b"000100000\n")
    src = tmp_path / "p.cbl"
    src.write_text("       IDENTIFICATION DIVISION.\n")
    code = tmp_path / "cand.py"
    code.write_text("print('hi')\n")
    return inp, src, code


def engine(tmp_path, fake):
    return rc.RunnerEngine(rc.RunnerConfig(), tmp_path / "work", containers=fake)


def ok(stdout=b"", stderr=b"", code=0, **kw):
    return rc.ContainerOutcome(exit_code=code, stdout=stdout, stderr=stderr, **kw)


# ---- status mapping -------------------------------------------------------

@pytest.mark.parametrize("impl,outcome,expected", [
    ("cobol", ok(), ("ok", 0)),
    ("cobol", ok(code=3), ("ok", 3)),                         # intended RETURN-CODE
    ("python", ok(code=1), ("ok", 1)),                        # exit 1 WITHOUT an uncaught-exception record = intentional
    ("cobol", ok(code=1, stderr=b"libcob: error: file does not exist"), ("runtime_error", 1)),
    ("python", ok(code=1, stderr=b"libcob: error: x"), ("ok", 1)),   # libcob rule is COBOL-only
    ("python", ok(code=137), ("runtime_error", 137)),
    ("cobol", ok(code=139), ("runtime_error", 139)),
    ("python", ok(code=125), ("infra_error", 125)),
    ("python", ok(code=127), ("infra_error", 127)),
    ("python", rc.ContainerOutcome(timed_out=True), ("timeout", None)),
    ("python", rc.ContainerOutcome(output_limit=True), ("output_limit", None)),
    ("python", rc.ContainerOutcome(infra_error="no docker"), ("infra_error", None)),
])
def test_map_status(impl, outcome, expected):
    assert rc.map_status(impl, outcome) == expected


REAL_NO_DAEMON_MSG = (b"failed to connect to the docker API at unix:///var/run/docker.sock; check if the path is "
                      b"correct and if the daemon is running: dial unix /var/run/docker.sock: connect: no such file or directory")


def test_no_daemon_message_observed_for_real_is_infra_error_not_program_failure():
    # exit 1 + this text was captured from a real docker CLI with no daemon (see PR notes)
    o = ok(code=1, stderr=REAL_NO_DAEMON_MSG)
    assert rc.map_status("cobol", o) == ("infra_error", 1)
    assert rc.map_status("python", o) == ("infra_error", 1)


def test_docker_marker_with_exit_zero_is_not_misclassified():
    assert rc.map_status("python", ok(code=0, stderr=b"no such image mentioned in a log")) == ("ok", 0)


def test_compile_with_no_daemon_is_infra_error(tmp_path, files):
    _, src, _ = files
    c = engine(tmp_path, FakeContainers(ok(code=1, stderr=REAL_NO_DAEMON_MSG))).compile_cobol(src)
    assert c.status == "infra_error"


# ---- compile --------------------------------------------------------------

def test_compile_ok_requires_binary_and_writes_log(tmp_path, files):
    _, src, _ = files
    fake = FakeContainers(ok(stdout=b"warn\n"), on_run=lambda argv: (out_dir_from_bin(argv) / "prog").write_bytes(b"\x7fELF"))
    c = engine(tmp_path, fake).compile_cobol(src)
    assert c.status == "ok" and c.flags == ["-x"] and Path(c.log_path).read_text() == "warn\n"
    assert c.image_id == "sha256:fakeimage-verishift-cobol:dev"


def out_dir_from_bin(argv):
    for k, v in zip(argv, argv[1:]):
        if k == "--mount" and "target=/work/bin" in v:
            return Path(v.split("source=")[1].split(",target=")[0])
    raise AssertionError


def test_compile_error_on_nonzero(tmp_path, files):
    _, src, _ = files
    c = engine(tmp_path, FakeContainers(ok(stderr=b"p.cbl:1: error: bad", code=1))).compile_cobol(src)
    assert c.status == "compile_error" and "error: bad" in Path(c.log_path).read_text()


def test_compile_success_without_binary_is_compile_error(tmp_path, files):
    _, src, _ = files
    c = engine(tmp_path, FakeContainers(ok())).compile_cobol(src)
    assert c.status == "compile_error" and "no binary" in c.log_text


def test_compile_timeout_and_infra(tmp_path, files):
    _, src, _ = files
    assert engine(tmp_path, FakeContainers(rc.ContainerOutcome(timed_out=True))).compile_cobol(src).status == "compile_error"
    assert engine(tmp_path, FakeContainers(rc.ContainerOutcome(infra_error="x"))).compile_cobol(src).status == "infra_error"
    assert engine(tmp_path, FakeContainers(ok(code=125))).compile_cobol(src).status == "infra_error"


def test_original_source_is_not_modified(tmp_path, files):
    _, src, _ = files
    before = src.read_bytes()
    engine(tmp_path, FakeContainers(ok(code=1))).compile_cobol(src)
    assert src.read_bytes() == before


# ---- COBOL case -----------------------------------------------------------

def compiled(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "c.log"
    log.write_text("")
    return rc.CompileOutcome("ok", ["-x"], str(log), str(bin_dir), "sha256:abc", "")


def test_cobol_case_result_is_contract_valid_and_hashes_input(tmp_path, files):
    inp, _, _ = files
    fake = FakeContainers(ok(stdout=b"PREMIUM-FLAG=Y\n"))
    r = engine(tmp_path, fake).run_cobol_case(compiled(tmp_path), inp, "r1", "BV-002")
    RunnerResult.model_validate(r.model_dump())  # round-trips through the contract
    assert (r.impl, r.code_version, r.status, r.exit_code) == ("cobol", None, "ok", 0)
    assert r.stdout == "PREMIUM-FLAG=Y\n"
    assert r.input_sha256 == hashlib.sha256(b"000100000\n").hexdigest()
    assert r.compile.flags == ["-x"] and r.image_digest == "sha256:abc"
    assert r.limits.timeout_s == 10.0 and fake.calls[0][2] == 10.0


def test_cobol_case_failed_compile_propagates_status_without_running(tmp_path, files):
    inp, _, _ = files
    log = tmp_path / "c.log"
    log.write_text("syntax error")
    comp = rc.CompileOutcome("compile_error", ["-x"], str(log), str(tmp_path), "id", "syntax error")
    fake = FakeContainers()
    r = engine(tmp_path, fake).run_cobol_case(comp, inp, "r1", "BV-1")
    assert r.status == "compile_error" and r.stderr == "syntax error" and fake.calls == []


def test_output_files_hashed_and_oversize_flagged(tmp_path, files):
    inp, _, _ = files

    def write(argv):
        d = out_dir_from(argv)
        (d / "report.txt").write_bytes(b"A\nB\n")
        (d / "big.bin").write_bytes(b"z" * 50)

    cfg = rc.RunnerConfig(output_file_cap_bytes=10)
    eng = rc.RunnerEngine(cfg, tmp_path / "w", containers=FakeContainers(ok(), on_run=write))
    r = eng.run_cobol_case(compiled(tmp_path), inp, "r1", "c1")
    assert r.status == "output_limit"          # big.bin exceeded the per-file cap
    assert [f.name for f in r.output_files] == ["report.txt"]
    assert r.output_files[0].sha256 == hashlib.sha256(b"A\nB\n").hexdigest() and r.output_files[0].size == 4


def test_output_files_listed_for_ok_run(tmp_path, files):
    inp, _, _ = files
    fake = FakeContainers(ok(), on_run=lambda argv: (out_dir_from(argv) / "o.txt").write_bytes(b"x"))
    r = engine(tmp_path, fake).run_cobol_case(compiled(tmp_path), inp, "r1", "c1")
    assert r.status == "ok" and [f.name for f in r.output_files] == ["o.txt"]


def test_stale_output_from_previous_attempt_is_cleared(tmp_path, files):
    inp, _, _ = files
    eng = engine(tmp_path, FakeContainers(ok(), ok(), on_run=None))
    stale = tmp_path / "work" / "cases" / "c1" / "cobol" / "out"
    stale.mkdir(parents=True)
    (stale / "old.txt").write_text("old")
    r = eng.run_cobol_case(compiled(tmp_path), inp, "r1", "c1")
    assert r.output_files == []


# ---- Python case ----------------------------------------------------------

def test_python_case_valid_and_versioned(tmp_path, files):
    inp, _, code = files
    r = engine(tmp_path, FakeContainers(ok(stdout=b"PREMIUM-FLAG=N\n"))).run_python_case(code, 2, inp, "r1", "BV-002")
    RunnerResult.model_validate(r.model_dump())
    assert (r.impl, r.code_version, r.status, r.compile) == ("python", 2, "ok", None)
    assert r.image_digest == "sha256:fakeimage-verishift-python:dev"


def test_python_timeout_result(tmp_path, files):
    inp, _, code = files
    r = engine(tmp_path, FakeContainers(rc.ContainerOutcome(timed_out=True))).run_python_case(code, 1, inp, "r1", "c")
    assert (r.status, r.exit_code) == ("timeout", None)


def test_python_infra_error_skips_file_collection(tmp_path, files):
    inp, _, code = files
    r = engine(tmp_path, FakeContainers(rc.ContainerOutcome(infra_error="no docker"))).run_python_case(code, 1, inp, "r1", "c")
    assert r.status == "infra_error" and r.output_files == []


def test_same_input_hash_for_both_impls(tmp_path, files):
    inp, _, code = files
    eng = engine(tmp_path, FakeContainers(ok(), ok()))
    a = eng.run_cobol_case(compiled(tmp_path), inp, "r1", "c")
    b = eng.run_python_case(code, 1, inp, "r1", "c")
    assert a.input_sha256 == b.input_sha256


def test_unsafe_ids_blocked_before_any_container_runs(tmp_path, files):
    inp, _, code = files
    fake = FakeContainers()
    eng = engine(tmp_path, fake)
    with pytest.raises(ValueError):
        eng.run_python_case(code, 1, inp, "r1", "../evil")
    with pytest.raises(ValueError):
        eng.run_cobol_case(compiled(tmp_path), inp, "bad id", "c")
    assert fake.calls == []


# ---- Finding 1: uncaught exception vs intentional exit (MOCKED: the launcher record is simulated) ----

def meta_dir_from(argv):
    for k, v in zip(argv, argv[1:]):
        if k == "--mount" and "target=/work/meta" in v:
            return Path(v.split("source=")[1].split(",target=")[0])
    raise AssertionError("no /work/meta mount")


def write_record(rec):
    import json
    return lambda argv: (meta_dir_from(argv) / rc.META_FILE).write_text(json.dumps(rec))


def test_uncaught_exception_is_runtime_error_and_keeps_exit_code(tmp_path, files):
    inp, _, code = files
    fake = FakeContainers(ok(code=1, stderr=b"Traceback ... ValueError"),
                          on_run=write_record({"type": "ValueError", "message": "x"}))
    r = engine(tmp_path, fake).run_python_case(code, 1, inp, "r1", "c")
    assert (r.status, r.exit_code) == ("runtime_error", 1)


@pytest.mark.parametrize("code_", [1, 3, 42])
def test_intentional_nonzero_exit_without_record_stays_ok(tmp_path, files, code_):
    inp, _, code = files
    r = engine(tmp_path, FakeContainers(ok(code=code_))).run_python_case(code, 1, inp, "r1", "c")
    assert (r.status, r.exit_code) == ("ok", code_)


def test_efbig_record_maps_to_output_limit(tmp_path, files):
    inp, _, code = files
    fake = FakeContainers(ok(code=1), on_run=write_record({"type": "OSError", "errno": 27}))
    r = engine(tmp_path, fake).run_python_case(code, 1, inp, "r1", "c")
    assert r.status == "output_limit"


def test_unparsable_record_still_counts_as_uncaught(tmp_path, files):
    inp, _, code = files
    fake = FakeContainers(ok(code=1), on_run=lambda argv: (meta_dir_from(argv) / rc.META_FILE).write_text("{not json"))
    assert engine(tmp_path, fake).run_python_case(code, 1, inp, "r1", "c").status == "runtime_error"


def test_stale_record_from_previous_attempt_is_not_reused(tmp_path, files):
    inp, _, code = files
    eng = engine(tmp_path, FakeContainers(ok(code=1), ok(code=1),
                                          ))
    # attempt 1 leaves a record; attempt 2 (same case/version) must start with a clean meta dir
    stale = tmp_path / "work" / "cases" / "c" / "python" / "v1" / "meta"
    stale.mkdir(parents=True)
    (stale / rc.META_FILE).write_text("{}")
    r = eng.run_python_case(code, 1, inp, "r1", "c")
    assert (r.status, r.exit_code) == ("ok", 1)


# ---- readiness marker: an unwritable output/meta folder must fail closed (MOCKED container; REAL filesystem) ----

@pytest.mark.parametrize("outcome,record", [
    (ok(code=1, stderr=b"Traceback ... OSError: [Errno 5] Input/output error"), None),  # crash whose record was lost
    (ok(code=0, stdout=b"looks fine\n"), None),                                        # even a clean exit
    (ok(code=3, stderr=b"[verishift_run] readiness check failed"), None),              # launcher refused to start
    (ok(code=1), {"type": "ValueError"}),                                               # record present, no marker
    (rc.ContainerOutcome(timed_out=True), None),                                        # never got as far as the marker
])
def test_python_run_without_readiness_marker_is_infra_error(tmp_path, files, outcome, record):
    inp, _, code = files
    on_run = write_record(record) if record else None
    r = engine(tmp_path, FakeContainers(outcome, on_run=on_run, ready=False)).run_python_case(code, 1, inp, "r1", "c")
    assert r.status == "infra_error"
    assert r.stderr.startswith(rc.NOT_READY_NOTE.decode())   # the reason comes first, so truncation keeps it
    assert r.output_files == []                              # nothing from an untrusted run is collected


def test_python_run_with_readiness_marker_keeps_normal_statuses(tmp_path, files):
    inp, _, code = files
    assert engine(tmp_path, FakeContainers(ok(code=0))).run_python_case(code, 1, inp, "r1", "c").status == "ok"
    fake = FakeContainers(ok(code=1), on_run=write_record({"type": "ValueError"}))
    assert engine(tmp_path, fake).run_python_case(code, 1, inp, "r1", "c").status == "runtime_error"


def test_docker_level_infra_error_is_unchanged_by_the_marker_check(tmp_path, files):
    inp, _, code = files
    r = engine(tmp_path, FakeContainers(rc.ContainerOutcome(infra_error="no docker"), ready=False)).run_python_case(
        code, 1, inp, "r1", "c")
    assert r.status == "infra_error" and not r.stderr.startswith(rc.NOT_READY_NOTE.decode())


def test_stale_readiness_marker_from_a_previous_attempt_is_not_reused(tmp_path, files):
    inp, _, code = files
    stale = tmp_path / "work" / "cases" / "c" / "python" / "v1" / "meta"
    stale.mkdir(parents=True)
    (stale / rc.READY_FILE).write_text("ready")
    r = engine(tmp_path, FakeContainers(ok(code=0), ready=False)).run_python_case(code, 1, inp, "r1", "c")
    assert r.status == "infra_error"


def test_symlinked_readiness_marker_is_not_trusted(tmp_path):
    meta = tmp_path / "meta"
    meta.mkdir()
    target = tmp_path / "elsewhere"
    target.write_text("ready")
    try:
        (meta / rc.READY_FILE).symlink_to(target)
    except OSError:
        pytest.skip("this host cannot create symlinks")
    assert rc.launcher_ready(meta) is False


def test_cobol_runs_do_not_require_a_readiness_marker(tmp_path, files):
    inp, src, _ = files
    fake = FakeContainers(ok(), on_run=lambda argv: (out_dir_from_bin(argv) / "prog").write_bytes(b"\x7fELF"))
    comp = engine(tmp_path, fake).compile_cobol(src)
    assert comp.status == "ok"
    r = engine(tmp_path, FakeContainers(ok(stdout=b"X\n"), ready=False)).run_cobol_case(comp, inp, "r1", "c")
    assert (r.status, r.stdout) == ("ok", "X\n")


def test_cobol_exit_153_sigxfsz_is_output_limit():
    assert rc.map_status("cobol", ok(code=153)) == ("output_limit", None)


def test_candidate_cannot_see_or_write_meta_into_output_files(tmp_path, files):
    inp, _, code = files
    fake = FakeContainers(ok(code=1), on_run=write_record({"type": "E"}))
    r = engine(tmp_path, fake).run_python_case(code, 1, inp, "r1", "c")
    assert r.output_files == []   # uncaught.json lives in meta/, not out/


# ---- Finding 2: output-directory limits (MOCKED container; REAL filesystem) ----

def test_watch_callback_is_passed_and_detects_file_count(tmp_path, files):
    inp, _, code = files
    cfg = rc.RunnerConfig(output_max_files=3)
    fake = FakeContainers(ok())
    eng = rc.RunnerEngine(cfg, tmp_path / "w", containers=fake)
    eng.run_python_case(code, 1, inp, "r1", "c")
    out = tmp_path / "w" / "cases" / "c" / "python" / "v1" / "out"
    assert fake.watch() is None
    for i in range(4):
        (out / f"f{i}").write_text("x")
    assert "more than 3" in fake.watch()


def test_too_many_files_after_exit_is_output_limit(tmp_path, files):
    inp, _, code = files
    cfg = rc.RunnerConfig(output_max_files=2)
    fake = FakeContainers(ok(), on_run=lambda argv: [(out_dir_from(argv) / f"f{i}").write_text("x") for i in range(5)])
    r = rc.RunnerEngine(cfg, tmp_path / "w", containers=fake).run_python_case(code, 1, inp, "r1", "c")
    assert r.status == "output_limit"


def test_total_size_after_exit_is_output_limit(tmp_path, files):
    inp, _, code = files
    cfg = rc.RunnerConfig(output_total_cap_bytes=100, output_file_cap_bytes=80)
    def write(argv):
        for i in range(3):
            (out_dir_from(argv) / f"f{i}").write_bytes(b"z" * 60)
    r = rc.RunnerEngine(cfg, tmp_path / "w", containers=FakeContainers(ok(), on_run=write)).run_python_case(code, 1, inp, "r1", "c")
    assert r.status == "output_limit"


def test_output_watch_counts_nested_dirs_and_ignores_symlink_targets(tmp_path):
    out = tmp_path / "o"; out.mkdir()
    (out / "d").mkdir(); (out / "d" / "a").write_text("x")
    big = tmp_path / "outside.bin"; big.write_bytes(b"z" * 1000)
    try:
        (out / "link").symlink_to(big)
    except OSError:
        pytest.skip("symlinks unavailable")
    w = rc.OutputWatch(out, max_total_bytes=8192, max_entries=10, max_file_bytes=100)
    assert w.check() is None                       # symlink target is not followed/counted
    assert rc.OutputWatch(out, 8192, 2, 100).check() is not None   # d, d/a, link = 3 entries > 2


def test_symlink_in_output_dir_is_not_reported_as_file(tmp_path, files):
    inp, _, code = files
    secret = tmp_path / "secret.txt"; secret.write_text("s")
    def write(argv):
        try:
            (out_dir_from(argv) / "l").symlink_to(secret)
        except OSError:
            pytest.skip("symlinks unavailable")
    r = engine(tmp_path, FakeContainers(ok(), on_run=write)).run_python_case(code, 1, inp, "r1", "c")
    assert r.output_files == []


# ---- Finding 3 (engine side): cleanup failures are surfaced ----

def test_cleanup_failure_is_recorded_on_engine(tmp_path, files):
    inp, _, code = files
    eng = engine(tmp_path, FakeContainers(rc.ContainerOutcome(timed_out=True, cleanup_failed=True)))
    r = eng.run_python_case(code, 1, inp, "r1", "c")
    assert r.status == "timeout" and len(eng.cleanup_failures) == 1


def test_cleanup_failure_in_compile_is_recorded(tmp_path, files):
    _, src, _ = files
    eng = engine(tmp_path, FakeContainers(rc.ContainerOutcome(timed_out=True, cleanup_failed=True)))
    eng.compile_cobol(src)
    assert len(eng.cleanup_failures) == 1


# ---- _check_id: "." / ".." must not reach the filesystem -------------------------

@pytest.mark.parametrize("bad", [".", ".."])
@pytest.mark.parametrize("field", ["run_id", "case_id"])
@pytest.mark.parametrize("impl", ["cobol", "python"])
def test_dot_ids_rejected_by_both_run_methods_before_any_container(tmp_path, files, bad, field, impl):
    inp, _, code = files
    fake = FakeContainers()
    eng = engine(tmp_path, fake)
    ids = {"run_id": "r1", "case_id": "c1", field: bad}
    with pytest.raises(ValueError):
        if impl == "python":
            eng.run_python_case(code, 1, inp, ids["run_id"], ids["case_id"])
        else:
            eng.run_cobol_case(compiled(tmp_path), inp, ids["run_id"], ids["case_id"])
    assert fake.calls == []


@pytest.mark.parametrize("bad", [".", ".."])
@pytest.mark.parametrize("impl", ["cobol", "python"])
def test_rejected_case_id_cannot_delete_or_overwrite_other_directories(tmp_path, files, bad, impl):
    """REGRESSION. Before the fix, case_id '..' made _fresh_dir wipe workdir/<impl>/out (outside cases/) and
    '.' wiped workdir/cases/<impl>/... , i.e. another 'case' directory. Sentinels prove nothing is touched."""
    inp, _, code = files
    work = tmp_path / "work"
    sentinels = []
    for rel in (f"{impl}/out", f"{impl}/v1/out", f"{impl}/v1/meta", "cases/real-case/python/v1/out",
                "cases/real-case/cobol/out", f"cases/{impl}/out", f"cases/{impl}/v1/out"):
        d = work / rel
        d.mkdir(parents=True)
        f = d / "keep.txt"
        f.write_text("precious")
        sentinels.append(f)
    snapshot = sorted(str(p.relative_to(work)) for p in work.rglob("*"))
    eng = rc.RunnerEngine(rc.RunnerConfig(), work, containers=FakeContainers())
    with pytest.raises(ValueError):
        if impl == "python":
            eng.run_python_case(code, 1, inp, "r1", bad)
        else:
            eng.run_cobol_case(compiled(tmp_path), inp, "r1", bad)
    assert all(f.read_text() == "precious" for f in sentinels)
    assert sorted(str(p.relative_to(work)) for p in work.rglob("*")) == snapshot   # nothing created or removed


def test_hazard_being_prevented_is_real(tmp_path):
    """Documents WHY (independent of the fix, so the regression test above cannot pass vacuously): the path
    the engine builds from these ids does not stay inside its own case directory."""
    cases = (tmp_path / "work" / "cases").resolve()
    dotdot = (cases / ".." / "python" / "v1" / "out").resolve()
    assert cases not in dotdot.parents                       # escapes workdir/cases entirely
    dot = (cases / "." / "python" / "v1" / "out").resolve()
    assert dot == cases / "python" / "v1" / "out"            # lands in what would be the case dir named "python"
    own = (cases / "c1" / "python" / "v1" / "out").resolve()
    assert cases / "c1" in own.parents                       # a valid id stays inside its own directory


# ---- schema 1.1: exact stdout bytes (MOCKED container output) -----------------------------

def test_engine_emits_schema_1_1_with_hash_for_valid_utf8(tmp_path, files):
    inp, _, code = files
    r = engine(tmp_path, FakeContainers(ok(stdout="café\n".encode()))).run_python_case(code, 1, inp, "r1", "c")
    assert r.schema_version == "1.1" and r.stdout_raw_b64 is None
    assert r.stdout_sha256 == hashlib.sha256("café\n".encode()).hexdigest() and r.stdout_bytes() == "café\n".encode()


@pytest.mark.parametrize("raw", [b"x\xff\n", b"x\xfe\n", b"\xc3\n", b"ok\xe2\x82"])   # incl. a cut multibyte char
def test_engine_preserves_invalid_utf8_exactly(tmp_path, files, raw):
    inp, _, code = files
    r = engine(tmp_path, FakeContainers(ok(stdout=raw))).run_python_case(code, 1, inp, "r1", "c")
    assert r.stdout_bytes() == raw and r.stdout_raw_b64 is not None and "�" in r.stdout
    RunnerResult.model_validate(r.model_dump())


def test_failed_compile_result_is_valid_schema_1_1(tmp_path, files):
    inp, _, _ = files
    log = tmp_path / "c.log"
    log.write_text("syntax error")
    comp = rc.CompileOutcome("compile_error", ["-x"], str(log), str(tmp_path), "id", "syntax error")
    r = engine(tmp_path, FakeContainers()).run_cobol_case(comp, inp, "r1", "c")
    assert r.schema_version == "1.1" and r.stdout_bytes() == b""


# ---- milestone: stdin mode (MOCKED container) --------------------------------------------

class StdinFakeContainers(FakeContainers):
    """Like FakeContainers, but its run() accepts stdin_data and records it."""

    def run(self, argv, name, timeout_s, cap_bytes, watch=None, stdin_data=None):
        self.stdin = getattr(self, "stdin", []) + [stdin_data]
        return super().run(argv, name, timeout_s, cap_bytes, watch=watch)


def test_stdin_mode_sends_the_input_bytes_and_hashes_exactly_them(tmp_path, files):
    inp, _, code = files
    data = b"040.00\r\n025.50\n\xff"            # CR, LF and a non-UTF-8 byte must pass unchanged
    inp.write_bytes(data)
    comp = rc.CompileOutcome("ok", ["-x"], str(tmp_path / "c.log"), str(tmp_path), "id")
    fake = StdinFakeContainers(ok(stdout=b"A\n"), ok(stdout=b"A\n"))
    eng = engine(tmp_path, fake)
    c = eng.run_cobol_case(comp, inp, "r1", "c1", stdin=True)
    p = eng.run_python_case(code, 1, inp, "r1", "c1", stdin=True)
    assert fake.stdin == [data, data]
    assert c.input_sha256 == p.input_sha256 == hashlib.sha256(data).hexdigest()
    for argv, *_ in fake.calls:
        assert "-i" in argv


def test_file_mode_is_unchanged_and_sends_no_stdin(tmp_path, files):
    # The plain FakeContainers.run has NO stdin_data parameter: file mode must not pass one, so container
    # runners written before stdin support keep working.
    inp, _, code = files
    fake = FakeContainers(ok())
    r = engine(tmp_path, fake).run_python_case(code, 1, inp, "r1", "c1")
    assert r.status == "ok" and "-i" not in fake.calls[0][0]
    assert r.input_sha256 == hashlib.sha256(inp.read_bytes()).hexdigest()


def test_stdin_mode_with_failed_compile_starts_no_container(tmp_path, files):
    inp, _, _ = files
    comp = rc.CompileOutcome("infra_error", ["-x"], str(tmp_path / "c.log"), str(tmp_path), "unavailable",
                             "failed to connect to the docker API")
    fake = StdinFakeContainers()
    r = engine(tmp_path, fake).run_cobol_case(comp, inp, "r1", "c1", stdin=True)
    assert r.status == "infra_error" and fake.calls == []


def test_missing_image_in_stdin_mode_is_infra_error(tmp_path, files):
    inp, _, code = files
    fake = StdinFakeContainers(ok(code=125, stderr=b"docker: Error response from daemon: No such image: verishift-python:dev\n"))
    r = engine(tmp_path, fake).run_python_case(code, 1, inp, "r1", "c1", stdin=True)
    assert (r.status, r.exit_code) == ("infra_error", 125)
