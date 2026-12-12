# Member 1 interfaces for integration (for Member 3)

Status: **documentation of what exists on this branch.** The runner and comparator are unit-tested with fakes. Real Docker runs are user-reported by Member 1 and not independently verified here. The verdict schema (`0.1-draft`) and runner schema 1.1 are **provisional** (decisions D1 to D9, see `docs/contracts/README.md`).

## What Member 3 gets, and what Member 3 still has to build

Member 1 delivers: a host-side runner (`RunnerEngine`), the comparator (`compare`, `summarise`), and a reference pipeline (`run_verification`, `make verify-sample`). Member 3 owns orchestration, persistence and the API. **No code in `backend/app/` calls any of these yet**: `services/orchestrator.py` is still a mock that does not import the runner or the comparator.

## Requirements

| Requirement | Detail |
|---|---|
| Host | Docker CLI and a running daemon on the machine that calls `RunnerEngine`. Python 3.12 is used by the candidate image; the backend needs 3.11+ (README). |
| Images | `verishift-cobol:dev` and `verishift-python:dev`, built with `python sandbox/scripts/build_images.py` (`make images`). Digest-pinned base images are in `sandbox/images.lock.json`. |
| Imports | `sandbox/runner/` is not a package. Put `sandbox/runner` on `sys.path` (`import run_case`, `import verify_sample`). Importing `run_case` also puts `backend/` on `sys.path`. |
| Blocking | All calls block until the container finishes (timeouts are enforced). Call them from a worker thread or process, not from an `async` request handler. |
| Concurrency | One `RunnerEngine` per run with its own `workdir`. Case output directories are keyed by `case_id` and are wiped before reuse, so never run the same `case_id` twice in one workdir at the same time. |
| Never on host | Uploaded COBOL and candidate Python run only inside containers. |

## `RunnerEngine` (`sandbox/runner/run_case.py`)

```python
cfg = RunnerConfig()                       # limits and image names; see below
eng = RunnerEngine(cfg, workdir=Path("runs/<run_id>"))
comp = eng.compile_cobol(Path("prog.cbl"))                                   # once per run
cobol = eng.run_cobol_case(comp, Path("input.dat"), run_id, case_id, stdin=True)   # -> RunnerResult
py    = eng.run_python_case(Path("candidate.py"), code_version, Path("input.dat"), run_id, case_id, stdin=True)
```

| Method | Inputs | Output |
|---|---|---|
| `compile_cobol(source)` | path to a `.cbl` file | `CompileOutcome(status, flags, log_path, bin_dir, image_id, log_text)`; `status` is `ok`, `compile_error` or `infra_error` |
| `run_cobol_case(comp, input_file, run_id, case_id, *, stdin=False)` | the `CompileOutcome`, an input file, ids; `stdin=True` also writes the input bytes to standard input | `RunnerResult` (`impl="cobol"`, `code_version=None`) |
| `run_python_case(code_file, code_version, input_file, run_id, case_id, *, stdin=False)` | candidate file, integer version, input file, ids; `stdin=True` as above | `RunnerResult` (`impl="python"`) |
| `sweep_orphans()` | none | list of container ids still present after removal; only call when no run is in progress |
| `cleanup_failures` (attribute) | | names of containers whose removal could not be confirmed; needs `docker rm -f` |

Behaviour to rely on:

- **Failures come back as data, not exceptions.** Compile errors, timeouts, output limits and Docker problems are reported in `RunnerResult.status` (`ok`, `compile_error`, `runtime_error`, `timeout`, `output_limit`, `infra_error`). If the COBOL compile failed, `run_cobol_case` returns a result with that status and does not start a container.
- **Exceptions are only for caller mistakes.** `ValueError` if `run_id` or `case_id` is unsafe (letters, digits, `.`, `_`, `-`, first character alphanumeric, at most 64 characters; `.` and `..` rejected), and the usual `OSError` if a given path does not exist.
- **Identical input bytes** go to both implementations; `input_sha256` is recorded on every result. With `stdin=True` the file is read once and the hash is of exactly the bytes written to stdin.
- **Standard input.** By default a program's stdin is empty. With `stdin=True` (CLI `--stdin`) the input bytes are written to stdin through `docker run -i` (no TTY, so bytes are unchanged) and the file stays mounted at `/work/in/input.dat`. Programs that use `ACCEPT` or `sys.stdin` (the samples, the test generator and the translator prompt) need `stdin=True`. Unit-tested with a fake Docker CLI; the Docker test (`sandbox/tests/integration/test_docker_stdin.py`) is written but not yet run.
- **No registry pulls.** Every `docker run` has `--pull never`. A missing local image fails with `status "infra_error"`; it is never fetched from a registry under the same name. Build the images first (`make images`).
- **Input mapping.** COBOL `ASSIGN TO "INFILE"` is mapped with the env var in `RunnerConfig.assign_env` (default `DD_INFILE`). Verified natively on GnuCOBOL 3.1.2; inside Docker the mapping is experiment A3, not independently verified here. Python reads input through `sandbox/harness/verishift_io.py`.
- **Limits** are placeholders from `RunnerConfig` (timeout 10 s, 256 MB, 1 CPU, 64 pids, 1 MiB captured stdout and stderr). They are an open team decision.
- **`image_digest`** in results is the local image id, or `"unavailable"` if it could not be read.

Command line: `python sandbox/runner/run_case.py compile|cobol|python|cleanup` prints one JSON object (exit 3 if a container could not be removed).

## `compare()` and `summarise()` (`backend/app/services/comparator.py`)

```python
comparison = compare(cobol_result, python_result, layout=None, read_file=default_reader, require_same_run=True)
summary = summarise(list_of_comparisons)
```

- **Inputs:** two `RunnerResult`s, COBOL first (reference), Python second (candidate). Optional `layout` (a list of `FieldSpec(name, start, length)`) gives per-field differences. `read_file` reads output files by `OutputFile.path`; the default reads from disk and checks the recorded sha256.
- **Output:** a `Comparison` (`schema_version "0.1-draft"`) with the verdict, every check that ran (`input_hash`, `infrastructure`, `reference_validity`, `termination`, `return_code`, `stdout`, `files`, `stderr`), the first differing line of stdout or of each file, warnings, and the normalisation rules in force.
- **Verdicts:** `INFRA_ERROR`, `REFERENCE_INVALID`, `PY_TIMEOUT`, `PY_OUTPUT_LIMIT`, `PY_RUNTIME_ERROR`, `MISMATCH_EXIT`, `MISMATCH_OUTPUT`, `MISMATCH_FILE`, `MATCH_WHITESPACE_ONLY`, `MATCH`. `PY_RUNTIME_ERROR` is Member 1's addition (D2).
- **Raises `ComparatorError`** (D9) when the evidence itself is unusable: wrong impl order, `cobol.code_version` not null, different `case_id`, different `run_id` (unless `require_same_run=False`, D8), different `input_sha256`, `status "ok"` without exit code or with truncated output, duplicate output file names, stdout not matching `stdout_sha256`, an output file that is unreadable or changed after the run, or a Python `compile_error`. Treat it as a pipeline fault, not a verdict.
- **`summarise`** returns `verdict_counts`, `total`, `valid_cases`, `match`, `match_whitespace_only`, `pass_rate` (`REFERENCE_INVALID` excluded, `MATCH_WHITESPACE_ONLY` not counted as `MATCH`, `INFRA_ERROR` stays in the denominator per D5), `reference_invalid_cases` and `non_match_cases`.
- A passing comparison is evidence for the tested inputs only. It does not prove equivalence.

## `run_verification()` (`sandbox/runner/verify_sample.py`)

```python
report = run_verification(engine, cobol_src, baseline_py, cases, workdir,
                          mutants=(), repeat=3, run_id="verify-sample", layout=None)
```

- **Inputs:** a `RunnerEngine`, the COBOL file, the baseline candidate (recorded as `code_version` 1), a list of `Case(case_id, data: bytes, reason)`, a work directory, optional `Mutant`s (versions 2, 3, ...), a repeat count (at least 1; 3 gives a determinism check) and a layout. `load_cases` and `load_mutants` read the JSON files under `sandbox/tests/data/`.
- **Output:** a JSON-serialisable `dict` with no timestamps, durations or host paths, so two machines can be diffed. Main keys: `baseline` (per-case verdicts, checks, differences, determinism), `mutation` (`detected`, `undetected_needing_triage`, `unexpected`, per-mutant results), `all_runs_stable`, `byte_level_determinism_verified`, `baseline_all_match`, `verdicts_sha256`, `open_decisions`, `provisional` (always `True` for now) and `ok`.
- **Raises** `verify_sample._Fault` (a private class, no public name yet) for pipeline faults: a COBOL compile hitting an infrastructure error, or the comparator refusing the evidence. Verdict problems are never exceptions; they appear in the report.
- **CLI exit codes:** 0 good, 1 verification failure (baseline not `MATCH` everywhere, unstable run, unexpected mutant outcome), 2 pipeline fault.
- The built-in sample (`sandbox/tests/data/premium.cbl`) is illustrative, not the team's Phase 0 sample, and its cases are hand-written because the boundary-test generator does not exist yet.

## Candidate snapshot integrity (H1 re-verification): threat model and limitation

**Threat model.** H1 detects *accidental* modification of a candidate during a verification attempt (for example an editor or script overwriting a file, or a request touching the wrong version). It does not protect against deliberate tampering by a process on the host. The snapshot is not immutable or tamper-proof.

**What is implemented** (`backend/app/services/orchestrator.py`):

| When | Check | On failure (`failure_kind` / `failed_check`) |
|---|---|---|
| Snapshot, once per attempt | The stored code version's bytes must hash to its recorded SHA-256. | `candidate_integrity` / `source_hash_mismatch` (file missing: `source_missing`) |
| | The bytes are written to a new attempt-scoped snapshot at `verify/<attempt_id>/candidate.py` (exclusive create) and re-hashed; the hash and path are recorded on the attempt (`code_sha256`, `candidate_path`). | `candidate_integrity` / `snapshot_exists` or `snapshot_changed` |
| Before every Python execution | The snapshot is re-hashed against `code_sha256`. Python always runs the snapshot, never the original file. | `candidate_integrity` / `snapshot_changed` |
| Finalization | Snapshot hash = `code_sha256` = the code version's SHA-256, and `candidate_path` is unchanged; checked in the transaction that writes the comparisons. | `evidence_integrity` / `candidate_hash_mismatch` |

A failed check fails the attempt and no comparison is written for it; executions already committed are kept as diagnostics. `source_hash_mismatch` and `source_missing` cannot be retried (`stored_candidate_corrupted`); snapshot failures can.

**Limitation.**
- The snapshot is bind-mounted into the Python container with `readonly`. That prevents the container from writing it; it does not prevent the host from changing the underlying file.
- Hashes are computed on the host at the checkpoints above; Docker and the Python interpreter read the file afterwards. A change inside that check-to-use (TOCTOU) window, or one reverted before the next checkpoint, is not detected.
- H1 therefore shows that the snapshot had the recorded bytes at each checkpoint. It cannot guarantee that every byte Python read matched the recorded hash.
- On POSIX hosts the snapshot is also made read-only (`0444`); on Windows it is not. Neither stops a process that can write to the folder.

**Evidence level.** The successful re-verification path is tested against real Docker (`test_put_code_reverifies_the_edited_candidate_against_the_original_cobol_in_docker`). The mismatch paths (`source_hash_mismatch`, `snapshot_changed`, `candidate_hash_mismatch`) are implemented but not yet covered by automated tests.

**Possible future enhancement (not part of H1).** Executed-bytes hashing: the Python harness would read the candidate once, hash those exact bytes, execute that same in-memory buffer, and report the hash in the runner result for the orchestrator to compare. This would close the check-to-use window for the executed code (changes would still be detected, not prevented). It requires a separately approved harness change and a `RunnerResult` schema change.

## Mismatches Member 3 should know about (not changed by Member 1)

These are in Member 3's area. They are listed so that nobody finds them at integration time.

1. `backend/app/schemas/common.py` defines its own `RunResult` (field `implementation`, no `schema_version`, `stdout_sha256` and other fields) and `ComparisonResult` with `verdict: Literal["MATCH","MISMATCH","INCONCLUSIVE"]`. The runner contract uses `impl` and the comparator has ten verdicts. A mapping is needed (or a decision to adopt the Member 1 models).
2. `docs/contracts/fixtures/runner-result.json` has the older shape and does not validate against `RunnerResult`.
3. `ComparisonRecord.verdict` is `String(64)`, so it can store the comparator's verdict names unchanged.
4. Strict readers of the runner contract must move to 1.1 (see `docs/contracts/README.md`).
5. `RunnerEngine` calls are blocking and need a Docker daemon (see the table above).

## Not done by Member 1 (so not available to integrate)

Scanner, boundary-test generator and encoder (Member 2); Gemini translation; the report builder and persistence of runner results; the Phase 0 real sample (not selected on this branch); numeric runtime and probes are still a stub on this branch (`sandbox/harness/verishift_num.py`, `docs/numeric-probes.md`).
