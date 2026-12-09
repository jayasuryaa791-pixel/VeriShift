# Comparator, verify-sample and determinism: what exists (revised patch 0009)

Based on the architecture plan Draft v0.1, sections 6.3-6.7 and 15.

> **PROVISIONAL.** The verdict schema (`0.1-draft`), the report format and runner schema **1.1** have NOT been agreed with M3/M4.
> Nothing here is a settled contract. The decisions that must be taken are listed in "Decisions required" below and are
> also declared in code (`OPEN_DECISIONS` in `backend/app/schemas/verdict.py`) and printed in every report.

## Built
| Item | Path | Evidence |
|---|---|---|
| Runner contract **1.1** (adds `stdout_sha256`, `stdout_raw_b64`) + invariants | `backend/app/schemas/runner.py` | 30 contract tests |
| Runner emits 1.1 | `sandbox/runner/run_case.py` | 3 new mocked engine tests (6 cases) |
| Verdict schema (DRAFT) | `backend/app/schemas/verdict.py` | round-trip tests |
| Comparator (plan 6.4) + summary | `backend/app/services/comparator.py` | 71 unit tests |
| Pipeline: compile once, run both, preserve artifacts, compare, repeat for determinism, mutants, report | `sandbox/runner/verify_sample.py` | 36 mocked tests |
| Same pipeline on REAL `cobc` + real Python, no container | `sandbox/tests/native/test_native_pipeline.py` | 7 native tests, Linux |
| Same pipeline in Docker | `sandbox/tests/integration/test_docker_e2e.py` (6 new tests) | **written, NEVER RUN** |

Run (PowerShell, images built): `python sandbox/runner/verify_sample.py --workdir runs\verify-sample --repeat 3`
Exit codes: 0 ok | 1 verification failure | 2 pipeline fault (also: containers not confirmed removed).

## Review fixes in this revision
1. **Byte-exact stdout.** Schema 1.1 adds `stdout_sha256` (always) and `stdout_raw_b64` (only when stdout is not valid UTF-8).
   The comparator compares/normalises the true bytes. Two different invalid sequences (`\xff` vs `\xfe`), which both decode to U+FFFD, are now `MISMATCH_OUTPUT`;
   tested with real COBOL output natively. Legacy 1.0 results still validate; the comparator falls back to lossy text and adds a warning.
2. **Repeat-run collisions.** The first run's output files are copied to `artifacts/` before any repeat; comparison uses the copies. Unstable runs are
   reported per side, case and field (`unstable_runs`, `determinism.*_unstable_fields`, e.g. `output_files:o.txt`) and fail the run; they are no longer a `ComparatorError`.
3. **Invariants.** `RunnerResult` rejects `status=ok` with null `exit_code` and duplicate output-file names; the comparator re-checks both (pydantic does not
   re-validate attribute assignment), also `code_version` of the COBOL result, truncated `ok` results, and tampered stdout. `run_id` must match unless `require_same_run=False`.
3b. **Determinism uses exact bytes.** `fingerprint()` identifies stdout by `stdout_sha256` (schema 1.1), not decoded text, so repeats that emit different
   invalid sequences with the same replacement text (`\xff` vs `\xfe`) are reported unstable (field `stdout`). The per-case summary reports the real `stdout_sha256`.
   For legacy schema 1.0 results byte-level determinism is **unverifiable**: the summary has `stdout_byte_exact: false`, `stdout_sha256: null` and a separately
   named `legacy_lossy_text_sha256`; the report sets `byte_level_determinism_verified: false` and prints a warning. (Not covered in Docker: a container
   cannot keep state between runs, so an alternating-bytes candidate is tested with the fake engine and natively only.)
4. Plan 6.4 rules kept: `MATCH_WHITESPACE_ONLY` stays distinct from `MATCH` (also in the summary), `REFERENCE_INVALID` is excluded from the pass rate and listed, the normalisation rules are in every result.
5. Scope: nothing outside Member 1 was added (no scanner, generator, Gemini, orchestration or UI).

## Decisions required from M3 / M4 (until answered, treat all as provisional)
| Id | Decision (my default) | Who | If the answer is "no" |
|---|---|---|---|
| D1 | Infrastructure checked before reference validity (plan lists reference first) | M3 | swap two checks in `compare()`; a COBOL infra error would become `REFERENCE_INVALID` and leave the pass rate |
| D2 | New verdict `PY_RUNTIME_ERROR` for an uncaught Python exception | M3, M4 | map to `MISMATCH_EXIT`; then an intended COBOL exit 1 and a Python crash with exit 1 can MATCH |
| D3 | File produced only by Python = `MISMATCH_FILE` | M3 | ignore extra files |
| D4 | Missing final newline is a difference (not normalised) | team | one-line change in `normalise()` |
| D5 | `INFRA_ERROR` stays in the pass-rate denominator | M3 | exclude it in `summarise()` |
| D6 | Unstable reference/candidate runs are flagged and fail the run, but keep the first run's verdict; no new verdict class | M3, M4 | add e.g. `NONDETERMINISTIC` / treat unstable reference as `REFERENCE_INVALID` |
| D7 | Runner schema 1.1 (below) and the stricter invariants | M3, M4 | stay on 1.0 and accept that stdout byte-exactness cannot be verified |
| D8 | Results from different `run_id`s are refused | M3 | pass `require_same_run=False` where a reference is reused |
| D9 | The comparator raises `ComparatorError` for corrupt or mismatched evidence instead of returning a verdict | M3 | would need a verdict class for "evidence invalid" |

## Impact of runner schema 1.1 on M3 / M4
- **Backward compatible for readers of 1.0 data:** the model still validates every 1.0 fixture; the model default is still `"1.0"`.
- **Not backward compatible for strict old readers of new data:** the contract uses `extra="forbid"`, so a consumer still on the 1.0 model REJECTS a 1.1 result (unknown fields, `schema_version` not 1.0). The runner now writes 1.1, so **M3 and M4 must update their copy of the model** (or load with a lenient model) before consuming runner output.
- New fields are `Optional` in the model; they are required (hash) / consistency-checked by a validator when `schema_version == "1.1"`. The JSON Schema file (`docs/contracts/runner.schema.json`) lists the new fields but cannot express the validator rules (hash must match bytes; ok => exit_code; unique file names); those are enforced only by the Pydantic model.
- M4 (display): `stdout` may contain U+FFFD where the program wrote invalid bytes; `stdout_raw_b64` (present only then) has the true bytes. The comparator's `Difference` text shows invalid bytes as `\xff`.
- `stdout_raw_b64` can be ~1.4x the capped stdout size (cap 1 MiB) when present.
- The stricter invariants (ok => exit_code; unique file names) would reject a producer that violated them; the runner never does.

## Still NOT done / unverified (Member 1's work is NOT complete)
- **Not started:** `verishift_num.py` (store/ROUNDED/SIZE ERROR helpers), numeric probes and `docs/numeric-probes.md`, the manual translation of the real sample using them, the real sample itself (Phase 0: selection, licence, ADR), experiments A1 (dialect/version) and A5 (sign encoding), the plan's >=3 mutants of the real sample (the three here are demonstrations on a toy), `INFRA_ERROR` retry, and the second-machine reproducibility check.
- **Never run:** every Docker test (including the 6 new pipeline tests); `verify_sample.py` on Windows; the native pipeline test is POSIX-only.
- **Not tested natively:** an unstable COBOL output file with a real COBOL program (no reliable way to make `cobc` output nondeterministic here); that case is covered only with the fake engine.
- Boundary-test generator and scanner (Member 2) do not exist; cases are hand-written; field layouts come from `--layout-json`.
- A claim of determinism for real containers is unproven until the integration tests pass; `--repeat 1` cannot detect instability.
- Mutation checks of the comparator/pipeline were done by hand for this revision (listed in the patch notes), not automated.

## Demo mutants of the toy sample (3 defects + 1 equivalent)
| Mutant | Behaviour it changes | Detected by | Counted as a detection |
|---|---|---|---|
| `premium_gt.py` | `>=` becomes `>`: a balance of exactly 1000.00 is no longer premium | BV-002 | yes |
| `premium_scale.py` | one implied decimal instead of two: every balance is read 10x too large | BV-001 | yes |
| `premium_highdigit.py` | the record's leading digit is dropped (read as PIC 9(6)V99): balances >= 1,000,000.00 lose their millions digit, e.g. 1,000,000.00 reads as 0.00 -> `N` instead of `Y` | ED-HIGH (added) | yes |
| `premium_equiv.py` | `>= 1000.00` becomes `>= 999.995`: no two-decimal input lies between, so behaviour cannot differ | none (correct) | **no** (`expected_equivalent=true`) |

`ED-HIGH` (`100000000`, 1,000,000.00) was added because none of the original five cases can see `premium_highdigit.py`: every one stays on the same side of
the 1000.00 threshold with or without its first digit (e.g. 999999999 -> 99999999 is still >= 1000.00). The plan's domain-edge rules (zero, min, max, max-u)
would not produce it either; a generator would need per-digit-position cases. Without ED-HIGH the mutant survives and the run fails as "unexpected".
