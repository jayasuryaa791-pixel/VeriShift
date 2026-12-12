"""Tests of SubprocessContainerRunner's REAL subprocess / timeout / cap / watchdog / clean-up logic.

The `docker` CLI is replaced by sandbox/tests/fake_docker.py (a stateful fake that can inject kill/rm/ps
failures), so no container is ever started. These prove the host-side process handling only, NOT Docker.
"""
import os
import sys
import threading
import time
from pathlib import Path

import pytest

import run_case as rc

FAKE = str(Path(__file__).resolve().parents[1] / "fake_docker.py")
DOCKER = (sys.executable, FAKE)
NAME = "verishift-test"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "calls.log"))
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(tmp_path / "state"))
    monkeypatch.delenv("FAKE_DOCKER_FAULTS", raising=False)
    (tmp_path / "state").mkdir()
    return tmp_path


def make(env, **kw):
    kw.setdefault("kill_timeout_s", 1.0)
    kw.setdefault("rm_timeout_s", 2.0)
    kw.setdefault("settle_s", 0.3)
    kw.setdefault("backoff_s", 0.01)
    kw.setdefault("cleanup_attempts", 2)
    r = rc.SubprocessContainerRunner(DOCKER, **kw)
    r.calls = lambda: (env / "calls.log").read_text().split("\n")[:-1] if (env / "calls.log").exists() else []
    r.alive = lambda: sorted(p.name for p in (env / "state").iterdir())
    return r


def run(r, mode, timeout=5.0, cap=1000, watch=None, preexisting=True):
    """Run the fake client. By default the "container" already exists when the client starts, as it does once
    the daemon has created it. Without this, a slow-starting fake client (Python start-up can exceed a 0.3 s
    timeout on a loaded or Windows machine) is killed BEFORE it registers anything: nothing is left to
    remove, so cleanup correctly does nothing and the kill/rm assertions become timing-dependent."""
    if preexisting:
        (Path(os.environ["FAKE_DOCKER_STATE"]) / NAME).write_text("running")
    return r.run([*DOCKER, "run", mode, NAME], NAME, timeout, cap, watch=watch)


def faults(monkeypatch, *f):
    monkeypatch.setenv("FAKE_DOCKER_FAULTS", ",".join(f))


# ---- basic behaviour (unchanged semantics) ---------------------------------

def test_normal_exit_captures_streams(env):
    r = make(env)
    o = run(r, "echo:hello")
    assert (o.exit_code, o.stdout, o.timed_out, o.output_limit, o.cleanup_failed) == (0, b"hello", False, False, False)
    assert r.calls() == []          # no kill/rm needed on a normal exit


def test_stderr_captured_separately(env):
    o = run(make(env), "stderr:boom")
    assert o.stderr == b"boom" and o.stdout == b""


def test_nonzero_exit_code_reported(env):
    assert run(make(env), "exit:3").exit_code == 3


def test_missing_docker_binary_is_infra_error():
    r = rc.SubprocessContainerRunner(("definitely-not-a-binary",))
    o = r.run(["definitely-not-a-binary", "run"], "n", 5, 100)
    assert o.infra_error and "cannot start docker" in o.infra_error
    assert rc.map_status("cobol", o) == ("infra_error", None)


def test_image_id_unavailable_when_docker_missing():
    assert rc.SubprocessContainerRunner(("definitely-not-a-binary",)).image_id("x") == rc.IMAGE_ID_UNAVAILABLE


# ---- timeout / flood: container is stopped AND removed, verified -------------

def test_timeout_stops_and_removes_container(env):
    r = make(env)
    t0 = time.monotonic()
    o = run(r, "sleep:30", timeout=0.5)
    assert o.timed_out and o.exit_code is None and not o.cleanup_failed
    assert time.monotonic() - t0 < 10
    assert r.alive() == []                       # REGRESSION: container really gone, not just client killed
    assert "kill " + NAME in r.calls()


def test_output_flood_is_capped_and_container_removed(env):
    r = make(env)
    o = run(r, "flood", timeout=20, cap=1000)
    assert o.output_limit and o.stdout_truncated and len(o.stdout) == 1000 and o.exit_code is None
    assert "stdout/stderr" in o.output_limit_reason
    assert r.alive() == [] and not o.cleanup_failed


# ---- Finding 3 regression tests: kill failing / hanging / no-op -----------------

def test_kill_fails_falls_back_to_rm_f(env, monkeypatch):
    faults(monkeypatch, "kill_fails")
    r = make(env)
    o = run(r, "sleep:30", timeout=0.3)
    assert o.timed_out and not o.cleanup_failed
    assert r.alive() == []
    assert ["kill " + NAME, "rm " + NAME] == [c for c in r.calls()][:2]


def test_kill_hangs_is_bounded_by_timeout_then_rm_f(env, monkeypatch):
    faults(monkeypatch, "kill_hangs")
    r = make(env, kill_timeout_s=0.5)
    t0 = time.monotonic()
    o = run(r, "sleep:30", timeout=0.3)
    assert o.timed_out and not o.cleanup_failed and r.alive() == []
    assert time.monotonic() - t0 < 15            # did not wait the fake's 60 s hang


def test_kill_exits_zero_but_container_remains_is_not_trusted(env, monkeypatch):
    faults(monkeypatch, "kill_noop")             # kill reports success, container stays
    r = make(env)
    o = run(r, "sleep:30", timeout=0.3)
    assert not o.cleanup_failed and r.alive() == []   # the verify step noticed and rm -f removed it


def test_nothing_works_reports_cleanup_failed_and_container_name_stays(env, monkeypatch):
    faults(monkeypatch, "kill_fails", "rm_fails")
    r = make(env)
    o = run(r, "sleep:30", timeout=0.3)
    assert o.timed_out                            # status is still reported honestly
    assert o.cleanup_failed is True               # ...and the leak is surfaced, not hidden
    assert r.alive() == [NAME]
    assert r.calls().count("kill " + NAME) == 2   # retried cleanup_attempts times


def test_docker_unreachable_during_cleanup_is_not_assumed_removed(env, monkeypatch):
    faults(monkeypatch, "ps_fails")
    r = make(env)
    assert r.container_state(NAME) == "unknown"
    o = run(r, "sleep:30", timeout=0.3)
    assert o.cleanup_failed is True               # cannot verify -> reported as unconfirmed


def test_slow_rm_is_waited_for_within_settle(env, monkeypatch):
    faults(monkeypatch, "kill_fails", "rm_late")  # rm succeeds, container disappears only after it returns
    r = make(env, settle_s=2.0)
    o = run(r, "sleep:30", timeout=0.3)
    assert not o.cleanup_failed and r.alive() == []


def test_client_killed_before_container_was_created_needs_no_removal(env, monkeypatch):
    # The other half of the race: the client is killed before the daemon created anything. Nothing exists, so
    # cleanup succeeds without rm. (Real Docker may still create it a moment later: NOT verified.)
    monkeypatch.setenv("FAKE_DOCKER_STARTUP_DELAY", "2")
    r = make(env)
    o = run(r, "sleep:30", timeout=0.3, preexisting=False)
    assert o.timed_out and not o.cleanup_failed and r.alive() == []
    assert r.calls() == ["kill " + NAME]          # kill attempted, verified absent, no rm needed


@pytest.mark.parametrize("delay", ["0", "1.5"])
def test_cleanup_results_do_not_depend_on_client_startup_time(env, monkeypatch, delay):
    monkeypatch.setenv("FAKE_DOCKER_STARTUP_DELAY", delay)
    faults(monkeypatch, "kill_fails", "rm_fails")
    r = make(env)
    o = run(r, "sleep:30", timeout=0.3)
    assert o.cleanup_failed is True and r.alive() == [NAME]


def test_stop_container_on_already_absent_container_is_success(env):
    assert make(env).stop_container("nothing-here") is True


def test_client_is_killed_before_container_cleanup(env, monkeypatch):
    # REGRESSION for the create/start race: the docker client must be dead before kill/rm run.
    r = make(env)
    seen = {}
    orig = r.stop_container

    def spy(name):
        seen["client_dead"] = r._last_proc.poll() is not None
        return orig(name)

    orig_term = r._terminate

    def term(proc, name):
        r._last_proc = proc
        return orig_term(proc, name)

    r._terminate = term
    r.stop_container = spy
    run(r, "sleep:30", timeout=0.3)
    assert seen["client_dead"] is True


def test_exception_in_watch_still_cleans_up_container(env):
    r = make(env)

    def boom():
        raise RuntimeError("watch bug")

    with pytest.raises(RuntimeError):
        run(r, "sleep:30", watch=boom)
    assert r.alive() == []                        # try/finally: no leak even on an unexpected exception


def test_keyboard_interrupt_style_exception_cleans_up(env):
    r = make(env)

    def interrupt():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(r, "sleep:30", watch=interrupt)
    assert r.alive() == []


# ---- Finding 2: watchdog stops the container --------------------------------

def test_watch_reason_triggers_output_limit_and_removal(env):
    r = make(env)
    calls = {"n": 0}

    def watch():
        calls["n"] += 1
        return "too many files" if calls["n"] >= 3 else None

    o = run(r, "sleep:30", timeout=20, watch=watch)
    assert o.output_limit and o.output_limit_reason == "too many files" and o.exit_code is None
    assert r.alive() == [] and not o.timed_out
    assert rc.map_status("python", o) == ("output_limit", None)


def test_watch_on_real_directory_stops_a_writer(env, tmp_path):
    # real filesystem + real watchdog + fake container that "writes" via a helper thread
    out = tmp_path / "out"; out.mkdir()
    w = rc.OutputWatch(out, max_total_bytes=10_000, max_entries=1000, max_file_bytes=1_000_000)

    def writer():
        time.sleep(0.2)
        (out / "big.bin").write_bytes(b"z" * 50_000)

    threading.Thread(target=writer, daemon=True).start()
    r = make(env)
    o = run(r, "sleep:30", timeout=20, watch=w.check)
    assert o.output_limit and "exceeds" in o.output_limit_reason and r.alive() == []


# ---- orphan sweep ------------------------------------------------------------

def test_remove_labelled_reports_leftovers(env, monkeypatch):
    (env / "state" / "a").write_text("x"); (env / "state" / "b").write_text("x")
    r = make(env)
    assert r.remove_labelled() == []              # fake rm works -> nothing left
    (env / "state" / "c").write_text("x")
    faults(monkeypatch, "rm_fails")
    assert r.remove_labelled() == ["id-c"]


def test_remove_labelled_raises_when_docker_unreachable(env, monkeypatch):
    faults(monkeypatch, "ps_fails")
    with pytest.raises(RuntimeError):
        make(env).remove_labelled()


# ---- milestone: stdin pass-through (fake docker client, REAL pipes) -------------------------

def run_stdin(r, mode, data, timeout=10.0, cap=1_000_000):
    (Path(os.environ["FAKE_DOCKER_STATE"]) / NAME).write_text("running")
    return r.run([*DOCKER, "run", mode, NAME], NAME, timeout, cap, stdin_data=data)


@pytest.mark.parametrize("data", [b"040.00\n025.50\n", b"a\r\nb\rc", b"\x00\xff\xfe", b""],
                         ids=["lines", "crlf_cr", "binary", "empty"])
def test_stdin_bytes_reach_the_program_unchanged(env, data):
    o = run_stdin(make(env), "cat", data)
    assert (o.exit_code, o.stdout) == (0, data)


def test_without_stdin_data_the_program_sees_eof(env):
    o = run(make(env), "cat")
    assert (o.exit_code, o.stdout) == (0, b"")


def test_program_that_ignores_large_stdin_does_not_hang_or_fail(env):
    # 8 MiB is far above any pipe buffer; the feeder gets BrokenPipe/EOF and must swallow it.
    o = run_stdin(make(env), "exit:0", b"x" * (8 * 1024 * 1024))
    assert o.exit_code == 0 and not o.timed_out and o.infra_error is None


def test_timeout_still_enforced_with_stdin(env):
    r = make(env)
    o = run_stdin(r, "sleep:30", b"data\n", timeout=0.5)
    assert o.timed_out and o.exit_code is None and r.alive() == []
