# Contracts

Pydantic models in `backend/app/schemas/` are authoritative. Keep fixtures here. Update consumers and tests when contracts change.

Member 1 owns the runner and verdict contracts below. A contract change needs a pull request approved by every member who consumes it (architecture v0.1, section 12.1).

## Files

| File | Derived from | Status |
|---|---|---|
| `runner.schema.json` | `RunnerResult` in `backend/app/schemas/runner.py` | Runner contract. Schema `1.0` (original) and `1.1` (adds exact stdout evidence). The runner now writes **1.1**. |
| `verdict.schema.json` | `Comparison` in `backend/app/schemas/verdict.py` | **PROVISIONAL**, schema version `0.1-draft`. Not agreed with M3/M4. |
| `fixtures/runner_*.json` | hand-written, validated by `backend/tests/test_runner_contract.py` | `runner_cobol_ok.json`, `runner_python_ok.json`, `runner_python_timeout.json` are 1.0. `*_v11.json` are 1.1 (including a non-UTF-8 stdout case). |
| `fixtures/verdict_*.json` | produced by the real `compare()` from the runner fixtures | `MATCH`, `MISMATCH_OUTPUT`, `PY_TIMEOUT`. Generated, not hand-edited. |
| `fixtures/runner-result.json`, `fixtures/translation-result.json` | legacy Member 3 / Member 2 examples | Not covered by the Member 1 contracts. `runner-result.json` does **not** validate against `RunnerResult` (it uses `implementation` instead of `impl` and omits required fields). |

The JSON Schema files and `verdict_*.json` fixtures are generated. Regenerate or verify them with:

```
python sandbox/scripts/export_contracts.py          # write
python sandbox/scripts/export_contracts.py --check  # exit 1 if anything is out of date (used by CI)
```

JSON Schema cannot express every rule. The validator rules below are enforced only by the Pydantic model, so consumers outside Python must re-implement them.

## Runner schema 1.1: compatibility requirements

The runner writes `schema_version: "1.1"`. The model default is still `"1.0"` and every 1.0 fixture still validates.

- **Strict old readers reject 1.1 data.** The model uses `extra="forbid"` and `schema_version` is `Literal["1.0", "1.1"]`. A consumer still on the 1.0 model fails on 1.1 output (unknown fields, unknown version). M3 and M4 must update their copy of the model, or read with a lenient model.
- **New fields.** `stdout_sha256` (64 lowercase hex of the exact captured stdout bytes, required in 1.1) and `stdout_raw_b64` (present only when the bytes are not valid UTF-8). Both must be absent in 1.0.
- **Lossy `stdout`.** When `stdout_raw_b64` is present, `stdout` is the `errors="replace"` decoding and may contain U+FFFD. Use `stdout_bytes()` on the model for the true bytes (`None` for 1.0).
- **Size.** `stdout_raw_b64` can be about 1.4x the 1 MiB stdout cap when present.
- **Stricter invariants (all schema versions).** `status == "ok"` requires a non-null `exit_code`; `output_files[].name` must be unique. In 1.1, `stdout_sha256` must match the bytes, and `stdout` must be the lossy decoding of `stdout_raw_b64`.
- **Open decision D7** (below) covers whether 1.1 is adopted. Until it is answered, 1.1 is a proposal that the runner already emits.

## Verdict schema `0.1-draft`: PROVISIONAL

`verdict.schema.json` describes `Comparison`. It is exported unchanged from `verdict.py`. Do not build persistent storage or a UI on top of it as if it were fixed.

The decisions D1 to D9 are **open**. They are team decisions and this documentation does not resolve them. Defaults currently implemented, from `OPEN_DECISIONS` in `verdict.py`:

| Id | Current default | Needs |
|---|---|---|
| D1 | Infrastructure is checked before reference validity (the plan lists reference validity first) | M3 |
| D2 | New verdict `PY_RUNTIME_ERROR` for an uncaught Python exception (not in plan 6.4) | M3, M4 |
| D3 | A file produced only by Python is `MISMATCH_FILE` | M3 |
| D4 | A missing final newline is not normalised away | team |
| D5 | `INFRA_ERROR` stays in the pass-rate denominator | M3 |
| D6 | Unstable reference or candidate runs are reported as determinism failures; the first run's verdict is kept (no new verdict) | M3, M4 |
| D7 | Runner contract 1.1 and its stricter invariants | M3, M4 |
| D8 | Results from different `run_id`s are refused by default | M3 |
| D9 | The comparator raises `ComparatorError` for corrupt or mismatched evidence instead of returning a verdict | M3 |

More detail on each: `docs/comparator-status.md`. Interfaces for consumers: `docs/member1-integration.md`.
