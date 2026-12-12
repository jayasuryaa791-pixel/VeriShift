"""Host-side runner: compiles COBOL with GnuCOBOL and runs COBOL / Python test cases
in Docker containers, returning results that validate against the runner JSON contract
(backend/app/schemas/runner.py). The contract itself is NOT changed by this module.

INTERPRETATION (not stated in the plan): the plan lists sandbox/runner/run_case.py under
"everything that runs inside containers" but also says it writes the runner JSON. This module
runs on the HOST and drives `docker run`; only sandbox/harness/* runs in-container.

Every default below marked PLACEHOLDER is an open team decision (plan Appendix B), not a
chosen value. Status-mapping rules marked OPEN need agreement with M3/M4 and the comparator.

CLI (prints one JSON object to stdout; exit 3 if a container could not be removed):
  python sandbox/runner/run_case.py compile --source P.cbl --workdir DIR
  python sandbox/runner/run_case.py cobol   --run-id R --case-id C --input IN --workdir DIR [--stdin]
  python sandbox/runner/run_case.py python  --run-id R --case-id C --input IN --code X.py \
                                            --code-version 1 --workdir DIR [--stdin]
  python sandbox/runner/run_case.py cleanup          # remove ALL containers labelled verishift.managed=true
                                                     # (only when no run is in progress)

INPUT: the input file is always mounted read-only at /work/in/input.dat (COBOL: ASSIGN TO "INFILE" via
DD_INFILE; Python: VERISHIFT_INPUT). With --stdin (stdin=True in the API) the SAME bytes are also written to
the program's standard input (`docker run -i`), for programs that read with ACCEPT / sys.stdin. Without it,
stdin is empty, as before. input_sha256 is the hash of exactly those bytes.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import stat as statmod
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Protocol, Sequence

_BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.schemas.runner import CompileInfo, Limits, OutputFile, RunnerResult  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_HARNESS_DIR = REPO_ROOT / "sandbox" / "harness"

log = logging.getLogger("verishift.runner")

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
IMAGE_ID_UNAVAILABLE = "unavailable"
MANAGED_LABEL = "verishift.managed=true"
EFBIG = 27           # errno 'File too large' (raised when RLIMIT_FSIZE is hit and SIGXFSZ is ignored)
SIGXFSZ_EXIT = 153   # 128 + 25: process killed by SIGXFSZ (RLIMIT_FSIZE exceeded)
META_FILE = "uncaught.json"
READY_FILE = "ready"   # written by verishift_run.py once its output and meta folders proved writable
NOT_READY_NOTE = (b"[verishift-runner] infra_error: the launcher's readiness marker is missing: the output or meta "
                  b"folder was not writable from the container (or the launcher did not start), so the candidate's "
                  b"result cannot be trusted\n")


@dataclass(frozen=True)
class RunnerConfig:
    cobol_image: str = "verishift-cobol:dev"
    python_image: str = "verishift-python:dev"
    # Command prefix for the docker CLI (a tuple so tests can substitute a fake).
    docker_cmd: tuple[str, ...] = ("docker",)
    # PLACEHOLDER limits (plan Appendix B: sandbox limits are an open decision).
    timeout_s: float = 10.0
    compile_timeout_s: float = 120.0
    memory_mb: int = 256
    cpus: float = 1.0
    pids: int = 64
    output_cap_bytes: int = 1_048_576          # captured stdout / stderr, each
    output_file_cap_bytes: int = 10_485_760    # one output file; also passed as --ulimit fsize
    output_total_cap_bytes: int = 52_428_800   # all output files together (watchdog)
    output_max_files: int = 100                # files + directories in the output dir (watchdog)
    compile_file_cap_bytes: int = 67_108_864   # --ulimit fsize for the compile container
    tmpfs_mb: int = 16
    uid_gid: str = "10001:10001"
    # cobc flags/dialect are experiment A1 (open). "-x" = build an executable.
    cobc_flags: tuple[str, ...] = ("-x",)
    # GnuCOBOL file-name mapping env var for ASSIGN TO "INFILE". Verified natively on
    # GnuCOBOL 3.1.2 only (see sandbox/tests/native); inside Docker: NOT yet verified (A3).
    assign_env: str = "DD_INFILE"
    # Container clean-up (see SubprocessContainerRunner.stop_container). PLACEHOLDERS.
    watch_interval_s: float = 0.05
    kill_timeout_s: float = 10.0
    rm_timeout_s: float = 20.0
    settle_s: float = 3.0
    cleanup_attempts: int = 3
    cleanup_backoff_s: float = 0.5

    def limits(self) -> Limits:
        return Limits(timeout_s=self.timeout_s, memory_mb=self.memory_mb, cpus=self.cpus, pids=self.pids)


# ---------------------------------------------------------------- docker command building

def _check_id(value: str, what: str) -> str:
    # "." and ".." match the character class but are path components with special meaning: as a case_id they
    # would make workdir/cases/<id>/... resolve to a shared or parent directory, and _fresh_dir would then
    # delete it.
    if value in (".", "..") or not _SAFE_ID.match(value):
        raise ValueError(f"unsafe {what}: {value!r} (allowed: letters, digits, . _ - ; max 64 chars)")
    return value


def _mount(source: Path, target: str, readonly: bool) -> list[str]:
    # --mount (not -v): avoids ':' parsing problems with Windows drive letters.
    spec = f"type=bind,source={source},target={target}"
    if readonly:
        spec += ",readonly"
    return ["--mount", spec]


def _hardening(cfg: RunnerConfig, name: str, noexec_tmp: bool, fsize_bytes: int) -> list[str]:
    tmpfs = f"/work/tmp:rw,size={cfg.tmpfs_mb}m" + (",noexec" if noexec_tmp else "")
    return [
        *cfg.docker_cmd, "run", "--rm", "--name", name,
        # The images are built locally (sandbox/scripts/build_images.py). Never fetch a same-named image from a
        # registry: a missing image must fail as infra_error ("No such image"), not be pulled.
        "--pull", "never",
        "--label", MANAGED_LABEL,
        "--network", "none",
        "--read-only",
        "--user", cfg.uid_gid,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--memory", f"{cfg.memory_mb}m", "--memory-swap", f"{cfg.memory_mb}m",
        "--cpus", str(cfg.cpus),
        "--pids-limit", str(cfg.pids),
        # Kernel-enforced cap on the size of any single file a process writes (RLIMIT_FSIZE).
        "--ulimit", f"fsize={fsize_bytes}:{fsize_bytes}",
        "--tmpfs", tmpfs,
        "-e", "LANG=C", "-e", "TZ=UTC",
    ]


def build_compile_cmd(cfg: RunnerConfig, name: str, src_dir: Path, src_name: str, bin_dir: Path) -> list[str]:
    return [
        *_hardening(cfg, name, noexec_tmp=False, fsize_bytes=cfg.compile_file_cap_bytes),
        "-e", "TMPDIR=/work/tmp",
        *_mount(src_dir, "/work/src", readonly=True),
        *_mount(bin_dir, "/work/bin", readonly=False),
        "-w", "/work/bin",
        cfg.cobol_image,
        "cobc", *cfg.cobc_flags, "-o", "/work/bin/prog", f"/work/src/{src_name}",
    ]


def build_cobol_run_cmd(cfg: RunnerConfig, name: str, bin_dir: Path, input_file: Path, out_dir: Path,
                        stdin: bool = False) -> list[str]:
    return [
        *_hardening(cfg, name, noexec_tmp=False, fsize_bytes=cfg.output_file_cap_bytes),  # binary is on a ro bind mount
        *(["-i"] if stdin else []),
        "-e", f"{cfg.assign_env}=/work/in/input.dat",
        *_mount(bin_dir, "/work/bin", readonly=True),
        *_mount(input_file, "/work/in/input.dat", readonly=True),
        *_mount(out_dir, "/work/out", readonly=False),
        "-w", "/work/out",
        cfg.cobol_image,
        "/work/bin/prog",
    ]


def build_python_run_cmd(cfg: RunnerConfig, name: str, code_file: Path, harness_dir: Path,
                         input_file: Path, out_dir: Path, meta_dir: Path, stdin: bool = False) -> list[str]:
    return [
        *_hardening(cfg, name, noexec_tmp=True, fsize_bytes=cfg.output_file_cap_bytes),
        *(["-i"] if stdin else []),
        "-e", "PYTHONPATH=/work/harness",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-e", "VERISHIFT_INPUT=/work/in/input.dat",
        "-e", "VERISHIFT_OUTPUT_DIR=/work/out",
        "-e", "VERISHIFT_META_DIR=/work/meta",
        *_mount(code_file, "/work/code/candidate.py", readonly=True),
        *_mount(harness_dir, "/work/harness", readonly=True),
        *_mount(input_file, "/work/in/input.dat", readonly=True),
        *_mount(out_dir, "/work/out", readonly=False),
        *_mount(meta_dir, "/work/meta", readonly=False),
        "-w", "/work/out",
        cfg.python_image,
        "python", "-B", "-s", "/work/harness/verishift_run.py", "/work/code/candidate.py",
    ]


# ---------------------------------------------------------------- output-directory watchdog

class OutputWatch:
    """Best-effort execution-time limit on the host-side output directory.

    check() returns a human-readable reason string if a limit is exceeded, else None.
    It walks the directory with lstat (symlinks are never followed) and counts files AND
    directories. Per-file limit uses the apparent size; the total uses max(apparent, allocated)
    where the platform reports allocation (st_blocks; not available on Windows).

    This is a polling watchdog, NOT a hard quota: data written between two polls is not
    prevented, only bounded (see docs/runner-review-notes.md).
    """

    def __init__(self, root: Path, max_total_bytes: int, max_entries: int, max_file_bytes: int):
        self.root = Path(root)
        self.max_total = max_total_bytes
        self.max_entries = max_entries
        self.max_file = max_file_bytes

    def check(self) -> Optional[str]:
        total = 0
        entries = 0
        stack = [str(self.root)]
        while stack:
            try:
                it = os.scandir(stack.pop())
            except OSError:
                continue
            with it:
                for e in it:
                    entries += 1
                    if entries > self.max_entries:
                        return f"more than {self.max_entries} files/directories in the output directory"
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if statmod.S_ISDIR(st.st_mode):
                        stack.append(e.path)
                    elif statmod.S_ISREG(st.st_mode):
                        if st.st_size > self.max_file:
                            return f"output file {e.name!r} exceeds {self.max_file} bytes"
                        total += max(st.st_size, getattr(st, "st_blocks", 0) * 512)
                        if total > self.max_total:
                            return f"output directory exceeds {self.max_total} bytes in total"
        return None


# ---------------------------------------------------------------- process execution

@dataclass
class ContainerOutcome:
    exit_code: Optional[int] = None
    stdout: bytes = b""
    stderr: bytes = b""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    timed_out: bool = False
    output_limit: bool = False
    output_limit_reason: Optional[str] = None
    infra_error: Optional[str] = None   # set if the docker CLI could not be started at all
    cleanup_failed: bool = False        # container could not be CONFIRMED stopped and removed


class ContainerRunner(Protocol):
    # stdin_data: bytes for the program's standard input. RunnerEngine passes it ONLY in stdin mode, so a runner
    # written before stdin support (signature without stdin_data) still works for file-input runs.
    def run(self, argv: Sequence[str], name: str, timeout_s: float, cap_bytes: int,
            watch: Optional[Callable[[], Optional[str]]] = None,
            stdin_data: Optional[bytes] = None) -> ContainerOutcome: ...
    def image_id(self, image: str) -> str: ...
    def remove_labelled(self) -> list[str]: ...


class SubprocessContainerRunner:
    """Runs `docker run ...` as a subprocess with a wall-clock timeout, capped output, an optional
    watchdog callback and verified container clean-up."""

    def __init__(self, docker_cmd: Sequence[str] = ("docker",), *, watch_interval_s: float = 0.05,
                 kill_timeout_s: float = 10.0, rm_timeout_s: float = 20.0, settle_s: float = 3.0,
                 cleanup_attempts: int = 3, backoff_s: float = 0.5):
        self.docker_cmd = tuple(docker_cmd)
        self.watch_interval_s = watch_interval_s
        self.kill_timeout_s = kill_timeout_s
        self.rm_timeout_s = rm_timeout_s
        self.settle_s = settle_s
        self.cleanup_attempts = cleanup_attempts
        self.backoff_s = backoff_s

    @classmethod
    def from_config(cls, cfg: RunnerConfig) -> "SubprocessContainerRunner":
        return cls(cfg.docker_cmd, watch_interval_s=cfg.watch_interval_s, kill_timeout_s=cfg.kill_timeout_s,
                   rm_timeout_s=cfg.rm_timeout_s, settle_s=cfg.settle_s, cleanup_attempts=cfg.cleanup_attempts,
                   backoff_s=cfg.cleanup_backoff_s)

    # -- docker CLI helpers ---------------------------------------------------
    def _docker(self, *args: str, timeout: float) -> Optional[subprocess.CompletedProcess]:
        """Run a docker CLI command; None if it could not run or timed out (never raises)."""
        try:
            return subprocess.run([*self.docker_cmd, *args], capture_output=True, timeout=timeout, check=False)
        except (OSError, subprocess.SubprocessError):
            return None

    def container_state(self, name: str) -> str:
        """'present' | 'absent' | 'unknown' (docker unreachable). Uses `docker ps -a` so containers in
        any state (created/running/exited) count as present."""
        cp = self._docker("ps", "-a", "-q", "--no-trunc", "--filter", f"name=^/{name}$", timeout=10)
        if cp is None or cp.returncode != 0:
            return "unknown"
        return "present" if cp.stdout.strip() else "absent"

    def _wait_absent(self, name: str) -> bool:
        deadline = time.monotonic() + self.settle_s
        while True:
            if self.container_state(name) == "absent":
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)

    def stop_container(self, name: str) -> bool:
        """Stop AND remove the container, then VERIFY it is gone. True only if confirmed absent.

        Per attempt: `docker kill` -> wait for absence (--rm removes it) -> `docker rm -f` -> wait.
        A hung or failing docker CLI call is bounded by a timeout and does not stop the next step.
        'unknown' (cannot query docker) is treated as NOT confirmed."""
        for attempt in range(1, self.cleanup_attempts + 1):
            self._docker("kill", name, timeout=self.kill_timeout_s)
            if self._wait_absent(name):
                return True
            self._docker("rm", "-f", name, timeout=self.rm_timeout_s)
            if self._wait_absent(name):
                return True
            log.warning("container %s still present after clean-up attempt %d/%d", name, attempt, self.cleanup_attempts)
            time.sleep(self.backoff_s * attempt)
        log.error("could not confirm removal of container %s; remove it manually: docker rm -f %s", name, name)
        return False

    def _terminate(self, proc: subprocess.Popen, name: str) -> bool:
        # Kill the docker CLIENT first so it cannot issue further API calls (for example start a container
        # that was only just created), then stop/remove the container by name.
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pass
        return self.stop_container(name)

    # -- main entry ------------------------------------------------------------
    def run(self, argv: Sequence[str], name: str, timeout_s: float, cap_bytes: int,
            watch: Optional[Callable[[], Optional[str]]] = None,
            stdin_data: Optional[bytes] = None) -> ContainerOutcome:
        """stdin_data None: the program's stdin is empty (DEVNULL). Otherwise exactly these bytes are written to
        it and the pipe is then closed (EOF). The argv must then contain `docker run -i` for the bytes to reach
        the container; build_*_run_cmd(stdin=True) adds it."""
        try:
            proc = subprocess.Popen(list(argv),
                                    stdin=subprocess.DEVNULL if stdin_data is None else subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:
            return ContainerOutcome(infra_error=f"cannot start docker: {exc}")

        feeder: Optional[threading.Thread] = None
        if stdin_data is not None:
            def feed() -> None:
                # A separate thread, so a program that never reads stdin cannot block the timeout loop below.
                try:
                    proc.stdin.write(stdin_data)
                except OSError:  # BrokenPipeError included: the program exited or closed stdin early
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            feeder = threading.Thread(target=feed, daemon=True)
            feeder.start()

        bufs = {"out": bytearray(), "err": bytearray()}
        trunc = {"out": False, "err": False}
        exceeded = threading.Event()

        def pump(stream, key: str) -> None:
            while True:
                chunk = stream.read1(65536)
                if not chunk:
                    return
                room = cap_bytes - len(bufs[key])
                if room > 0:
                    bufs[key] += chunk[:room]
                if len(chunk) > room:  # drop the rest, but keep draining the pipe
                    trunc[key] = True
                    exceeded.set()

        threads = [threading.Thread(target=pump, args=(proc.stdout, "out"), daemon=True),
                   threading.Thread(target=pump, args=(proc.stderr, "err"), daemon=True)]
        for t in threads:
            t.start()

        start = time.monotonic()
        last_watch = 0.0
        timed_out = output_limit = cleanup_failed = False
        reason: Optional[str] = None
        try:
            while proc.poll() is None:
                now = time.monotonic()
                if exceeded.is_set():
                    output_limit, reason = True, "captured stdout/stderr exceeded the cap"
                    break
                if watch is not None and now - last_watch >= self.watch_interval_s:
                    last_watch = now
                    r = watch()
                    if r:
                        output_limit, reason = True, r
                        break
                if now - start > timeout_s:
                    timed_out = True
                    break
                time.sleep(0.01)
        finally:
            # Leaving with the process still running (limit, timeout, OR an exception such as Ctrl-C).
            if proc.poll() is None:
                cleanup_failed = not self._terminate(proc, name)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        for t in threads:
            t.join(timeout=5)
        if feeder is not None:
            feeder.join(timeout=5)
        if exceeded.is_set() and not output_limit:  # cap hit that raced with a normal exit
            output_limit, reason = True, "captured stdout/stderr exceeded the cap"

        return ContainerOutcome(
            exit_code=None if (timed_out or output_limit) else proc.returncode,
            stdout=bytes(bufs["out"]), stderr=bytes(bufs["err"]),
            stdout_truncated=trunc["out"], stderr_truncated=trunc["err"],
            timed_out=timed_out, output_limit=output_limit, output_limit_reason=reason,
            cleanup_failed=cleanup_failed,
        )

    def image_id(self, image: str) -> str:
        cp = self._docker("image", "inspect", "--format", "{{.Id}}", image, timeout=30)
        out = cp.stdout.decode(errors="replace").strip() if cp is not None else ""
        return out if cp is not None and cp.returncode == 0 and out else IMAGE_ID_UNAVAILABLE

    def remove_labelled(self) -> list[str]:
        """Force-remove every container labelled verishift.managed=true. Returns the ids that are STILL
        present afterwards. Only call when no run is in progress (it would kill running cases)."""
        def listing() -> list[str]:
            cp = self._docker("ps", "-a", "-q", "--no-trunc", "--filter", f"label={MANAGED_LABEL}", timeout=30)
            if cp is None or cp.returncode != 0:
                raise RuntimeError("cannot list containers: is the Docker daemon running?")
            return cp.stdout.decode().split()

        ids = listing()
        if ids:
            self._docker("rm", "-f", *ids, timeout=60)
        return listing()


# ---------------------------------------------------------------- status mapping

# Messages printed by the docker CLI itself when it cannot reach / use the daemon or find the image.
# Observed for real: with no daemon the CLI prints 'failed to connect to the docker API ...' and
# exits 1 (NOT 125), which would otherwise be misreported as a program or compile failure.
# Other patterns are from Docker's documented/known messages and are NOT verified here.
_DOCKER_FAILURE_MARKERS = (
    b"failed to connect to the docker api",
    b"cannot connect to the docker daemon",
    b"error during connect",
    b"is the docker daemon running",
    b"unable to find image",
    b"pull access denied",
    b"no such image",
)


def looks_like_docker_failure(stderr: bytes) -> bool:
    """True if the first 4 KB of stderr contains a docker-CLI infrastructure message.
    Limitation: a guest program that prints one of these phrases would be misclassified."""
    head = stderr[:4096].lower()
    return any(m in head for m in _DOCKER_FAILURE_MARKERS)


def map_status(impl: str, o: ContainerOutcome, uncaught: Optional[dict] = None) -> tuple[str, Optional[int]]:
    """Map a container outcome to (contract status, exit_code).

    `uncaught` is the record written by sandbox/harness/verishift_run.py when the candidate raised an
    uncaught exception (None if no record). Rules (OPEN = need agreement with M3/M4 and the comparator):
      * 'ok' means the process terminated by itself with ANY exit code. The comparator compares exit
        codes (MISMATCH_EXIT) and a program may exit nonzero on purpose, so a nonzero code alone is not an error.
      * Python UNCAUGHT EXCEPTION (record present) -> 'runtime_error', exit_code kept (1). Intentional
        sys.exit(n) leaves no record and stays 'ok' with exit_code n. If the exception is EFBIG
        (file too large: RLIMIT_FSIZE hit) -> 'output_limit' with the exit_code kept.
      * exit 125/126/127 or docker-CLI error text -> infra_error. Limitation: a program that deliberately
        returns 125-127 would be misclassified.
      * exit 153 (SIGXFSZ, RLIMIT_FSIZE hit by a COBOL binary) -> output_limit, exit_code None.
      * any other exit > 128 (signal; 137 = SIGKILL, commonly OOM) -> runtime_error.
      * COBOL stderr containing 'libcob: error:' -> runtime_error (a COBOL runtime error exits 1,
        indistinguishable from RETURN-CODE 1 by code alone; observed natively on GnuCOBOL 3.1.2).
    """
    if o.infra_error:
        return "infra_error", None
    if o.timed_out:
        return "timeout", None
    if o.output_limit:
        return "output_limit", None
    code = o.exit_code
    if code in (125, 126, 127):
        return "infra_error", code
    if code not in (None, 0) and looks_like_docker_failure(o.stderr):
        return "infra_error", code
    if code == SIGXFSZ_EXIT:
        return "output_limit", None
    if code is not None and code > 128:
        return "runtime_error", code
    if impl == "cobol" and b"libcob: error:" in o.stderr:
        return "runtime_error", code
    if impl == "python" and uncaught is not None:
        if uncaught.get("errno") == EFBIG:
            return "output_limit", code
        return "runtime_error", code
    return "ok", code


# ---------------------------------------------------------------- helpers

def stdout_fields(raw: bytes) -> dict:
    """Schema 1.1 stdout fields for the exact captured bytes."""
    try:
        text, b64 = raw.decode("utf-8"), None
    except UnicodeDecodeError:
        text, b64 = raw.decode("utf-8", errors="replace"), base64.b64encode(raw).decode("ascii")
    return {"schema_version": "1.1", "stdout": text, "stdout_sha256": hashlib.sha256(raw).hexdigest(),
            "stdout_raw_b64": b64}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _decode(b: bytes) -> str:
    return b.decode("utf-8", errors="replace")


def _fresh_dir(path: Path) -> Path:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    os.chmod(path, 0o777)  # the container user (uid 10001) must be able to write here
    return path


def list_output_files(out_dir: Path, cap_bytes: int) -> list[OutputFile]:
    """Regular, non-symlink files directly inside out_dir that are within the per-file cap.
    (Subdirectories count toward the watchdog limits but are not reported as output files.)"""
    files: list[OutputFile] = []
    for p in sorted(out_dir.iterdir()):
        if p.is_symlink() or not p.is_file():
            continue
        size = p.stat().st_size
        if size > cap_bytes:
            continue
        files.append(OutputFile(name=p.name, sha256=sha256_file(p), size=size, path=str(p)))
    return files


def read_uncaught(meta_dir: Path) -> Optional[dict]:
    """The launcher's uncaught-exception record, or None. A present-but-unparsable file still counts
    as 'an exception happened' (returned as {})."""
    p = Path(meta_dir) / META_FILE
    try:
        if p.is_symlink() or not p.is_file():
            return None
        raw = p.read_bytes()[:65536]
    except OSError:
        return None
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def launcher_ready(meta_dir: Path) -> bool:
    """True if verishift_run.py wrote its readiness marker (a regular file, not a symlink)."""
    p = Path(meta_dir) / READY_FILE
    try:
        return not p.is_symlink() and p.is_file()
    except OSError:
        return False


@dataclass
class CompileOutcome:
    status: str                      # 'ok' | 'compile_error' | 'infra_error'
    flags: list[str]
    log_path: str
    bin_dir: str
    image_id: str = IMAGE_ID_UNAVAILABLE
    log_text: str = ""

    def to_json(self) -> dict:
        return {"status": self.status, "flags": self.flags, "log_path": self.log_path,
                "bin_dir": self.bin_dir, "image_id": self.image_id}

    @classmethod
    def from_json(cls, d: dict) -> "CompileOutcome":
        logp = Path(d["log_path"])
        return cls(d["status"], list(d["flags"]), d["log_path"], d["bin_dir"], d.get("image_id", IMAGE_ID_UNAVAILABLE),
                   logp.read_text(errors="replace") if logp.exists() else "")


# ---------------------------------------------------------------- engine

class RunnerEngine:
    def __init__(self, cfg: RunnerConfig, workdir: Path, containers: Optional[ContainerRunner] = None,
                 harness_dir: Path = DEFAULT_HARNESS_DIR):
        self.cfg = cfg
        self.workdir = Path(workdir).resolve()
        self.containers: ContainerRunner = containers or SubprocessContainerRunner.from_config(cfg)
        self.harness_dir = Path(harness_dir).resolve()
        # Names of containers whose removal could not be confirmed (needs manual `docker rm -f`).
        self.cleanup_failures: list[str] = []

    def sweep_orphans(self) -> list[str]:
        """Remove every labelled container (only when no run is in progress). Returns ids still present."""
        return self.containers.remove_labelled()

    # -- compile (once per run) ------------------------------------------------
    def compile_cobol(self, source: Path) -> CompileOutcome:
        source = Path(source).resolve()
        src_dir = _fresh_dir(self.workdir / "compile" / "src")
        shutil.copy2(source, src_dir / source.name)
        bin_dir = _fresh_dir(self.workdir / "compile" / "bin")
        log_path = self.workdir / "compile" / "compile.log"
        name = f"verishift-cc-{uuid.uuid4().hex[:8]}"
        argv = build_compile_cmd(self.cfg, name, src_dir, source.name, bin_dir)
        o = self.containers.run(argv, name, self.cfg.compile_timeout_s, self.cfg.output_cap_bytes)
        self._note_cleanup(name, o)
        text = _decode(o.stdout) + _decode(o.stderr)
        image_id = self.containers.image_id(self.cfg.cobol_image)
        flags = list(self.cfg.cobc_flags)
        if o.infra_error or o.exit_code in (125, 126, 127) or (
                o.exit_code not in (None, 0) and looks_like_docker_failure(o.stderr)):
            status = "infra_error"
            text = (o.infra_error or "") + text
        elif o.timed_out:
            status, text = "compile_error", text + "\n[verishift] compile timed out"
        elif o.output_limit:
            status, text = "compile_error", text + "\n[verishift] compile output exceeded cap"
        elif o.exit_code != 0:
            status = "compile_error"
        elif not (bin_dir / "prog").exists():
            status, text = "compile_error", text + "\n[verishift] cobc reported success but produced no binary"
        else:
            status = "ok"
        log_path.write_text(text, encoding="utf-8")
        return CompileOutcome(status, flags, str(log_path), str(bin_dir), image_id, text)

    # -- common result building --------------------------------------------------
    def _note_cleanup(self, name: str, o: ContainerOutcome) -> None:
        if o.cleanup_failed:
            self.cleanup_failures.append(name)
            log.error("container %s may still exist: run `docker rm -f %s`", name, name)

    def _result(self, *, run_id, case_id, impl, code_version, status, exit_code, stdout_raw: bytes, stderr,
                stdout_trunc, stderr_trunc, files, input_sha, duration_ms, image_id, compile_info) -> RunnerResult:
        # Schema 1.1: record the exact stdout bytes (hash always; raw base64 only when not valid UTF-8).
        out = stdout_fields(stdout_raw)
        stdout_text = out.pop("stdout")
        return RunnerResult(
            **out,
            run_id=run_id, case_id=case_id, impl=impl, code_version=code_version, status=status,
            exit_code=exit_code, stdout=stdout_text, stderr=stderr,
            stdout_truncated=stdout_trunc, stderr_truncated=stderr_trunc,
            output_files=files, input_sha256=input_sha, duration_ms=duration_ms,
            image_digest=image_id, limits=self.cfg.limits(), compile=compile_info,
        )

    def _execute(self, impl: str, argv, name, out_dir: Path, meta_dir: Optional[Path] = None,
                 stdin_data: Optional[bytes] = None):
        cfg = self.cfg
        watch = OutputWatch(out_dir, cfg.output_total_cap_bytes, cfg.output_max_files, cfg.output_file_cap_bytes)
        extra = {} if stdin_data is None else {"stdin_data": stdin_data}  # see ContainerRunner.run
        t0 = time.monotonic()
        o = self.containers.run(argv, name, cfg.timeout_s, cfg.output_cap_bytes, watch=watch.check, **extra)
        duration_ms = int((time.monotonic() - t0) * 1000)
        self._note_cleanup(name, o)
        uncaught = read_uncaught(meta_dir) if meta_dir is not None else None
        status, code = map_status(impl, o, uncaught)
        if impl == "python" and meta_dir is not None and status != "infra_error" and not launcher_ready(meta_dir):
            # Fail closed: without the marker the launcher could not write its folders (or never started), so an
            # exit code, a missing uncaught record or missing output files would be misread as program behaviour.
            # The note goes FIRST so it survives truncation of stderr by consumers.
            status = "infra_error"
            o = ContainerOutcome(**{**o.__dict__, "stderr": NOT_READY_NOTE + o.stderr})
        files: list[OutputFile] = []
        if status != "infra_error":
            if status == "ok" and watch.check():  # final check: limits crossed between polls / at exit
                status = "output_limit"
            files = list_output_files(out_dir, cfg.output_file_cap_bytes)
        return o, status, code, files, duration_ms

    # -- COBOL case ----------------------------------------------------------------
    @staticmethod
    def _input(input_file: Path, stdin: bool) -> tuple[Path, str, Optional[bytes]]:
        """(resolved path, input_sha256, stdin bytes or None). In stdin mode the file is read ONCE and the hash is
        taken from the very bytes that will be written to stdin, so the recorded hash is of what was sent."""
        input_file = Path(input_file).resolve()
        if not stdin:
            return input_file, sha256_file(input_file), None
        data = input_file.read_bytes()
        return input_file, hashlib.sha256(data).hexdigest(), data

    def run_cobol_case(self, comp: CompileOutcome, input_file: Path, run_id: str, case_id: str, *,
                       stdin: bool = False) -> RunnerResult:
        _check_id(run_id, "run_id"); _check_id(case_id, "case_id")
        input_file, input_sha, stdin_data = self._input(input_file, stdin)
        info = CompileInfo(flags=comp.flags, log_path=comp.log_path)
        if comp.status != "ok":
            return self._result(run_id=run_id, case_id=case_id, impl="cobol", code_version=None,
                                status=comp.status, exit_code=None, stdout_raw=b"", stderr=comp.log_text[: self.cfg.output_cap_bytes],
                                stdout_trunc=False, stderr_trunc=len(comp.log_text) > self.cfg.output_cap_bytes,
                                files=[], input_sha=input_sha, duration_ms=0, image_id=comp.image_id, compile_info=info)
        out_dir = _fresh_dir(self.workdir / "cases" / case_id / "cobol" / "out")
        name = f"verishift-co-{uuid.uuid4().hex[:8]}"
        argv = build_cobol_run_cmd(self.cfg, name, Path(comp.bin_dir), input_file, out_dir, stdin=stdin)
        o, status, code, files, ms = self._execute("cobol", argv, name, out_dir, stdin_data=stdin_data)
        return self._result(run_id=run_id, case_id=case_id, impl="cobol", code_version=None, status=status,
                            exit_code=code, stdout_raw=o.stdout, stderr=_decode(o.stderr),
                            stdout_trunc=o.stdout_truncated, stderr_trunc=o.stderr_truncated, files=files,
                            input_sha=input_sha, duration_ms=ms, image_id=comp.image_id, compile_info=info)

    # -- Python case ---------------------------------------------------------------
    def run_python_case(self, code_file: Path, code_version: int, input_file: Path, run_id: str, case_id: str, *,
                        stdin: bool = False) -> RunnerResult:
        _check_id(run_id, "run_id"); _check_id(case_id, "case_id")
        code_file = Path(code_file).resolve()
        input_file, input_sha, stdin_data = self._input(input_file, stdin)
        base = self.workdir / "cases" / case_id / "python" / f"v{int(code_version)}"
        out_dir = _fresh_dir(base / "out")
        meta_dir = _fresh_dir(base / "meta")  # separate from out/: never counted as program output
        name = f"verishift-py-{uuid.uuid4().hex[:8]}"
        argv = build_python_run_cmd(self.cfg, name, code_file, self.harness_dir, input_file, out_dir, meta_dir,
                                    stdin=stdin)
        o, status, code, files, ms = self._execute("python", argv, name, out_dir, meta_dir, stdin_data=stdin_data)
        return self._result(run_id=run_id, case_id=case_id, impl="python", code_version=int(code_version), status=status,
                            exit_code=code, stdout_raw=o.stdout, stderr=_decode(o.stderr),
                            stdout_trunc=o.stdout_truncated, stderr_trunc=o.stderr_truncated, files=files,
                            input_sha=input_sha, duration_ms=ms,
                            image_id=self.containers.image_id(self.cfg.python_image), compile_info=None)


# ---------------------------------------------------------------- CLI

def _cli(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("cleanup")
    for cmd in ("compile", "cobol", "python"):
        p = sub.add_parser(cmd)
        p.add_argument("--workdir", required=True)
        p.add_argument("--timeout-s", type=float)
        if cmd == "compile":
            p.add_argument("--source", required=True)
        else:
            p.add_argument("--run-id", required=True)
            p.add_argument("--case-id", required=True)
            p.add_argument("--input", required=True)
            p.add_argument("--stdin", action="store_true",
                           help="also write the input bytes to the program's standard input")
        if cmd == "python":
            p.add_argument("--code", required=True)
            p.add_argument("--code-version", type=int, required=True)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="[verishift] %(levelname)s %(message)s", stream=sys.stderr)
    if a.cmd == "cleanup":
        try:
            left = RunnerEngine(RunnerConfig(), Path(".")).sweep_orphans()
        except RuntimeError as exc:
            print(f"[verishift] {exc}", file=sys.stderr)
            return 4
        print(json.dumps({"still_present": left}))
        return 3 if left else 0
    cfg = RunnerConfig(**({"timeout_s": a.timeout_s} if a.timeout_s else {}))
    eng = RunnerEngine(cfg, Path(a.workdir))
    if a.cmd == "compile":
        comp = eng.compile_cobol(Path(a.source))
        (eng.workdir / "compile.json").write_text(json.dumps(comp.to_json()), encoding="utf-8")
        print(json.dumps(comp.to_json()))
        rc = 0 if comp.status == "ok" else 2
    else:
        if a.cmd == "cobol":
            comp = CompileOutcome.from_json(json.loads((eng.workdir / "compile.json").read_text(encoding="utf-8")))
            res = eng.run_cobol_case(comp, Path(a.input), a.run_id, a.case_id, stdin=a.stdin)
        else:
            res = eng.run_python_case(Path(a.code), a.code_version, Path(a.input), a.run_id, a.case_id,
                                      stdin=a.stdin)
        print(res.model_dump_json())
        rc = 0
    if eng.cleanup_failures:
        print("[verishift] WARNING: could not confirm removal of: " + ", ".join(eng.cleanup_failures)
              + " (run: python sandbox/runner/run_case.py cleanup)", file=sys.stderr)
        return 3
    return rc


if __name__ == "__main__":
    sys.exit(_cli())
