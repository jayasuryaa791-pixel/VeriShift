# Evaluation and test evidence

This page records only results that were actually produced, with the command that produced them, and says what each
result does and does not show. Finite tests do not prove equivalence.

## Three levels of evidence (kept separate)

| Level | What it means | Status |
|---|---|---|
| 1. Stand-in translator | The pipeline runs with fixed, hand-written Python candidates (`FakeTranslator`, fake Gemini client) instead of Gemini. Shows that scanning, test generation, execution, comparison, re-verification and review behave correctly. Says nothing about translation quality. | Recorded below |
| 2. Standalone real Gemini | `translate_source` called against the real Gemini API outside the application. | No reproducible record (see [translation example](#translation-example)) |
| 3. Real Gemini through the application to Docker | Upload, real Gemini translation, real COBOL and Python containers, comparator verdicts. | **Not recorded.** No such end-to-end evidence exists in this repository yet. |

No test in this repository calls Gemini. All tests below were run with `GEMINI_API_KEY=replace_me` in the environment.

## Results

Environment: Windows 11, Python 3.14.4 in a fresh virtual environment with `backend/requirements.txt`, Docker Desktop
29.10.1 with the existing `verishift-cobol:dev` and `verishift-python:dev` images, no host `cobc`, Node 24.13.1.
Test state (database and artifacts) was pointed at a temporary directory with `DATABASE_URL` and `ARTIFACTS_DIR`.

### Read-only audit, 2026-12-13, commit `f5a823b`

| Suite | Command | Result |
|---|---|---|
| Unit, contract, backend (no Docker) | `python -m pytest -q -rs -m "not integration"` | 598 passed, **1 failed**, 50 skipped, 42 deselected |
| Backend pipeline on real Docker, stand-in translator (level 1) | `VERISHIFT_REQUIRE_DOCKER=1 python -m pytest -q -rs backend/tests/integration` | 12 passed |
| Frontend type check and build | `npm ci` then `npm run build` in `frontend/` | succeeded (Node 24.13.1) |

The one failure was `sandbox/tests/unit/test_export_contracts.py::test_exported_files_are_in_sync_with_models`. Its
cause was line endings only: with `core.autocrlf=true`, Git checked out the JSON files in `docs/contracts/` with CRLF,
while the export script generates LF; the content was otherwise identical. `.gitattributes` now keeps those files LF.

### After the submission-readiness fixes, 2026-12-13

Same environment, working tree with the `.gitattributes`, `.gitignore` and documentation changes (no application code
changed).

| Suite | Command | Result |
|---|---|---|
| Unit, contract, backend (no Docker) | `python -m pytest -q -rs -m "not integration"` | 599 passed, 0 failed, 50 skipped, 42 deselected |
| Contract sync | `python sandbox/scripts/export_contracts.py --check` | "contracts are in sync with the Pydantic models" |
| Backend pipeline on real Docker, stand-in translator (level 1) | `VERISHIFT_REQUIRE_DOCKER=1 python -m pytest -q -rs backend/tests/integration` | 12 passed |
| Frontend type check and build | `npm ci` then `npm run build` in `frontend/` | succeeded (Node 24.13.1) |
| Backend start-up smoke check | `uvicorn app.main:app` from `backend/`, then `GET /healthz`, `GET /docs`, `POST /api/projects` | `{"status":"ok"}`, 200, 201 |

### What the 50 skips are

All are environment-dependent and are skips, not passes: 12 need `cobc` on `PATH` (`test_native_cobc.py`), 4 need
POSIX resource limits (`test_native_limits.py`), 9 are POSIX-only (`test_native_pipeline.py`), 21 need a POSIX bash
(`test_ci_cobc_check.py`), 3 need symlinks (`test_engine.py`), and 1 needs root on POSIX (`test_backup_tool.py`). Ubuntu CI installs GnuCOBOL 3.1.2 and runs the native tests ([docs/ci.md](../docs/ci.md)).

### Not run

- `sandbox/tests/integration` (runner-level Docker tests): their fixture rebuilds the two images, which was not done.
- Native GnuCOBOL tests on a host compiler: no `cobc` on the machine used.
- The manual Docker job in GitHub Actions has not been run on GitHub.

## What level 1 covers

`backend/tests/integration/test_pipeline_docker.py` runs `samples/shipping_calculator.cob` in the real COBOL image
against hand-written Python candidates in the real Python image:

- a correct candidate: every case `MATCH`, byte for byte, with evidence persisted;
- a threshold bug: `MISMATCH_OUTPUT` exactly on the boundary input `1000` and `MATCH` elsewhere; accepting it records
  `accepted_with_mismatches` and the report says it is not a successful verification;
- a candidate without `PIC X` padding: `MATCH_WHITESPACE_ONLY` (never `MATCH`) on the "FREE SHIPPING" cases (13 characters in a
  `PIC X(16)` field, so COBOL pads with trailing spaces), and the outcome is "differences found";
- multi-line stdin delivered identically to both sides;
- decimal rounding and truncation (`sales_tax.cob`): a `Decimal` candidate matches, a float candidate does not;
- a COBOL compile error: `REFERENCE_INVALID`; a Python crash, an infinite loop: their own verdicts;
- missing image, unreachable Docker daemon, unwritable output folder: the run fails and is never a match;
- editing the code and re-verifying against the same COBOL and inputs, without new tests or Gemini calls.

The seeded defects above are hand-written candidates, not Gemini output. `sandbox/runner/verify_sample.py` adds four
demonstration mutants of a separate toy program (`sandbox/tests/data/mutants/`); they exercise the mutant-detection
machinery and are not mutants of a Gemini translation.

## Translation example

[translation-examples/shipping_calculator.translation.json](translation-examples/shipping_calculator.translation.json)
is a `TranslationResult` for `samples/shipping_calculator.cob`. It was committed as `backend/translation_output.json`
in commit `bf91e2a` ("Implement COBOL scanner, test generator and Gemini translator") and moved here unchanged. Its
model, prompt version, date and the command that produced it were not recorded, so it is **not** level-2 evidence.
It is kept because it shows the structure Gemini is asked to return (rules, mappings, variables, assumptions,
uncertain constructs) and one kind of risk the verification exists to catch: it assumes that `PIC 9(4)` overflow wraps
modulo 10000 (`% 10000`), which the translator's instructions now explicitly forbid assuming. It has not been run
through the verifier.

## Still to do

To claim level 2 and level 3 evidence, record for each run: the sample, the `cobc` version (from the image), the Gemini
model and `prompt_version` (both stored in the `gemini_calls` table), the generated test inputs, the verdict of every
case, and the downloaded report. Seed at least three translation defects into Gemini's output and report which test
cases detect them.
