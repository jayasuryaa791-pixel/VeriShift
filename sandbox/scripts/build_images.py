"""Build the two sandbox images from sandbox/images.lock.json.

  python sandbox/scripts/build_images.py --print      # show the docker commands, run nothing
  python sandbox/scripts/build_images.py --resolve    # docker pull each base, record its digest in the lock file
  python sandbox/scripts/build_images.py              # build (uses digest when recorded, else floating tag + warning)

STATUS: Docker image resolution, builds, version checks, and container smoke tests have been run locally with Docker Desktop. See the project test results for integration coverage.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "images.lock.json"
CONTEXTS = {"cobol": ROOT / "cobol", "python": ROOT / "python"}


def base_ref(entry: dict) -> str:
    """'name@sha256:...' when pinned, else the floating tag."""
    name = entry["base"].split("@")[0]
    repo = name.rsplit(":", 1)[0] if ":" in name.split("/")[-1] else name
    return f"{repo}@{entry['digest']}" if entry.get("digest") else entry["base"]


def build_cmd(key: str, entry: dict) -> list[str]:
    cmd = ["docker", "build", "--build-arg", f"BASE={base_ref(entry)}"]
    if key == "cobol":
        cmd += ["--build-arg", f"EXPECT_COBC={entry['expect_cobc']}"]
    else:
        cmd += ["--build-arg", f"EXPECT_PY={entry['expect_py']}"]
    return cmd + ["-t", entry["tag"], str(CONTEXTS[key])]


def build_commands(lock: dict) -> dict[str, list[str]]:
    """{image tag: docker build command} for every image in the lock file, digest-pinned where a digest is recorded.

    The Docker integration tests use this too, so that they exercise the same images this script builds."""
    return {e["tag"]: build_cmd(k, e) for k, e in lock.items() if isinstance(e, dict)}


def unpinned(lock: dict) -> list[str]:
    return [k for k, v in lock.items() if isinstance(v, dict) and not v.get("digest")]


def parse_repo_digest(inspect_output: str, repo: str) -> str | None:
    """From `docker image inspect --format '{{json .RepoDigests}}'` output, the sha256 digest for repo."""
    for ref in json.loads(inspect_output or "[]"):
        r, _, d = ref.partition("@")
        if r.endswith(repo) and d.startswith("sha256:"):
            return d
    return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--print", dest="show", action="store_true")
    ap.add_argument("--resolve", action="store_true")
    a = ap.parse_args(argv)
    lock = json.loads(LOCK.read_text())
    entries = {k: v for k, v in lock.items() if isinstance(v, dict)}
    if a.resolve:
        for k, e in entries.items():
            subprocess.run(["docker", "pull", e["base"]], check=True)
            cp = subprocess.run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", e["base"]],
                                capture_output=True, text=True, check=True)
            repo = e["base"].rsplit(":", 1)[0]
            d = parse_repo_digest(cp.stdout, repo)
            if not d:
                print(f"cannot find a digest for {e['base']}", file=sys.stderr)
                return 1
            e["digest"] = d
        LOCK.write_text(json.dumps(lock, indent=2) + "\n")
        print("lock file updated; commit it")
        return 0
    if unpinned(lock):
        print(f"WARNING: not reproducible, no digest recorded for: {', '.join(unpinned(lock))}", file=sys.stderr)
    for k, e in entries.items():
        cmd = build_cmd(k, e)
        print(" ".join(cmd))
        if not a.show:
            subprocess.run(cmd, check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
