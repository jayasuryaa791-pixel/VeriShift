"""A STATEFUL stand-in for the `docker` CLI, used ONLY by unit tests of the host-side process handling.

  fake_docker.py run <mode> <name>   registers container <name>, behaves per mode, deregisters on normal exit
                                     (like --rm). If the client is SIGKILLed the registration stays (a
                                     "container" that outlives its client, like the real daemon-side container).
  fake_docker.py kill <name>
  fake_docker.py rm -f <name>...
  fake_docker.py ps -a -q --no-trunc --filter name=^/NAME$ | --filter label=...
  fake_docker.py image inspect ...

modes: echo:TEXT | stderr:TEXT | exit:N | sleep:S | flood | cat (copy stdin to stdout byte for byte)
State dir: $FAKE_DOCKER_STATE (one file per container). Log: $FAKE_DOCKER_LOG (lines "kill N" / "rm N").
Timing: $FAKE_DOCKER_STARTUP_DELAY (seconds) delays `run` before it registers, like a slow client start.
Failure injection, comma separated in $FAKE_DOCKER_FAULTS:
  kill_fails  kill exits 1, container stays      kill_hangs  kill sleeps 60 s, container stays
  kill_noop   kill exits 0 but container stays   rm_fails    rm -f exits 1, container stays
  ps_fails    ps exits 1 (daemon unreachable)    rm_late     rm -f succeeds but the container disappears 1 s later
It does not start any container and proves nothing about real Docker behaviour.
"""
import os
import sys
import time
from pathlib import Path


def faults() -> set:
    return set(filter(None, os.environ.get("FAKE_DOCKER_FAULTS", "").split(",")))


def state() -> Path:
    p = Path(os.environ["FAKE_DOCKER_STATE"])
    p.mkdir(parents=True, exist_ok=True)
    return p


def log(line: str) -> None:
    with open(os.environ["FAKE_DOCKER_LOG"], "a") as fh:
        fh.write(line + "\n")


def rm_state(name: str) -> None:
    try:
        (state() / name).unlink()
    except FileNotFoundError:
        pass


def cmd_run(mode: str, name: str) -> int:
    time.sleep(float(os.environ.get("FAKE_DOCKER_STARTUP_DELAY", "0")))  # simulate a slow client start
    (state() / name).write_text("running")
    kind, _, arg = mode.partition(":")
    rc = 99
    if kind == "echo":
        sys.stdout.write(arg); sys.stdout.flush(); rc = 0
    elif kind == "stderr":
        sys.stderr.write(arg); sys.stderr.flush(); rc = 0
    elif kind == "cat":
        sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stdout.flush(); rc = 0
    elif kind == "exit":
        rc = int(arg)
    elif kind == "sleep":
        time.sleep(float(arg)); rc = 0
    elif kind == "flood":
        chunk = b"x" * 65536
        try:
            for _ in range(2000):
                sys.stdout.buffer.write(chunk); sys.stdout.buffer.flush()
            rc = 0
        except (BrokenPipeError, OSError):
            rc = 1
    rm_state(name)
    return rc


def main() -> int:
    cmd, args = sys.argv[1], sys.argv[2:]
    f = faults()
    if cmd == "run":
        return cmd_run(args[0], args[1])
    if cmd == "kill":
        log(f"kill {args[0]}")
        if "kill_hangs" in f:
            time.sleep(60)
            return 0
        if "kill_fails" in f:
            sys.stderr.write("Error response from daemon: cannot kill container\n")
            return 1
        if "kill_noop" not in f:
            rm_state(args[0])
        return 0
    if cmd == "rm":
        names = [a[3:] if a.startswith("id-") else a for a in args if not a.startswith("-")]
        for n in names:
            log(f"rm {n}")
        if "rm_fails" in f:
            sys.stderr.write("Error response from daemon: removal in progress\n")
            return 1
        if "rm_late" in f:
            time.sleep(1.0)
        for n in names:
            rm_state(n)
        return 0
    if cmd == "ps":
        if "ps_fails" in f:
            sys.stderr.write("failed to connect to the docker API\n")
            return 1
        flt = args[args.index("--filter") + 1]
        names = sorted(p.name for p in state().iterdir())
        if flt.startswith("name=^/"):
            want = flt[len("name=^/"):-1]
            names = [n for n in names if n == want]
        for n in names:
            print("id-" + n)
        return 0
    if cmd == "image":
        print("sha256:" + "ab" * 32)
        return 0
    return 99


if __name__ == "__main__":
    sys.exit(main())
