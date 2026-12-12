# VeriShift

**Evidence-based COBOL-to-Python migration.** VeriShift takes a small COBOL batch program, asks Gemini to translate it to
Python, then runs the original COBOL (compiled with GnuCOBOL) and the Python candidate side by side in isolated Docker
containers with identical inputs, and compares what they actually do. A human reviewer sees every difference before
deciding to accept or reject the translation.

> A passing finite test suite is evidence only for the inputs that were tested; it does not prove equivalence.
> GnuCOBOL 3.1.2 is the reference oracle of this prototype, not proof of IBM Enterprise COBOL compatibility.

## The problem

Legacy COBOL still runs critical batch logic, and LLMs can now produce plausible Python translations of it. Plausible is
not the same as correct: numeric truncation, fixed-width fields, padding and boundary conditions are exactly where
translations silently go wrong. VeriShift does not ask anyone to trust the model. Gemini only writes candidate code;
deterministic components decide what is supported, which inputs to test, what the reference output is, and whether the
candidate matched it.

## How it works

1. **Upload** a `.cob` / `.cbl` file (UTF-8/ASCII text; size and fixed-format column limits are checked).
2. **Scan**: a deterministic scanner classifies every statement as `SUPPORTED`, `UNSUPPORTED` or `UNKNOWN`.
3. **Generate test cases**: deterministic boundary inputs are derived from the `PIC` clauses of the `ACCEPT`ed fields and
   the literals in `IF` conditions. A program the scanner does not fully support is stopped here.
4. **Translate**: Gemini returns structured JSON (Python source, business rules, line and variable mappings, assumptions,
   unsupported/uncertain constructs), validated against a Pydantic schema.
5. **Execute**: for every test case the COBOL program is compiled and run in one container and the Python candidate in
   another, with the same stdin bytes; stdout, stderr, exit code and duration are captured.
6. **Compare**: a deterministic comparator assigns a verdict per case (see [Reading the results](#reading-the-results)).
7. **Review**: the reviewer inspects verdicts and differences, can edit the Python and re-verify it against the same
   COBOL reference and inputs, and finally accepts or rejects. A Markdown, HTML or JSON report can be downloaded.

Architecture, data flow and the status of each component: [docs/architecture.md](docs/architecture.md).

## Repository layout

| Path | What |
|---|---|
| `backend/app/` | FastAPI application: API routes, SQLAlchemy models, Pydantic schemas, pipeline services |
| `backend/app/services/` | `scanner`, `test_generator`, `translator` (Gemini), `translation_validator`, `orchestrator`, `runner_adapter`, `comparator`, `verification`, `report` |
| `sandbox/` | Isolated runner: Dockerfiles for the COBOL and Python images, `runner/run_case.py`, harness, image build script |
| `frontend/` | React + TypeScript + Vite review UI |
| `samples/` | Sample COBOL programs ([samples/README.md](samples/README.md)) |
| `docs/` | Architecture, contracts (JSON schemas and fixtures), CI notes, integration notes |
| `deploy/` | Optional single-VM production deployment (systemd, nginx, TLS, backups): [deploy/README.md](deploy/README.md) |
| `evaluation/` | What has and has not been verified so far ([evaluation/README.md](evaluation/README.md)) |

## Supported COBOL subset

The scanner (`backend/app/services/scanner.py`) is deliberately conservative:

- **Supported:** a single program; `WORKING-STORAGE` items declared as `PIC 9(n)` or `PIC X(n)` (optional `VALUE`);
  the verbs `ACCEPT`, `DISPLAY`, `MOVE`, `COMPUTE` (also spread over several lines), `IF` / `ELSE` / `END-IF`,
  `STOP RUN`; batch input on stdin and output on stdout. The samples use fixed-format source.
- **Unsupported (rejected):** `COPY`, `CALL`, `SORT`, `MERGE`.
- **Unknown (also rejected):** every other verb (for example `PERFORM`, `ADD`, file I/O) and every data declaration
  outside the `PIC 9(n)` / `PIC X(n)` subset (signed or scaled fields, `COMP`/`COMP-3`, edited pictures and so on).

Test generation also needs at least one `ACCEPT` into a supported field. Of the bundled samples,
`shipping_calculator.cob` (5 generated cases) and `discount_checker.cob` (9 cases) are inside the subset.
`payroll.cob` is deliberately outside it (implied-decimal `V99` fields, `MULTIPLY`, `SUBTRACT`, `ROUNDED`); a run of it
stops at test generation and nothing is executed. Known scanner gap: because that file has sequence numbers in
columns 1-6, the scanner does not recognise its format, skips every line and reports `SUPPORTED` with no findings; the
test generator's own check is what stops the run (see [samples/README.md](samples/README.md)). Background:
[docs/supported-subset.md](docs/supported-subset.md).

## Prerequisites

| Tool | Version | Used for |
|---|---|---|
| Python | 3.12 (CI); 3.14 also used locally | backend, runner, tests |
| Docker | Docker Engine or Docker Desktop, daemon running | building and running the two runner images |
| Node.js | 24 or newer (`engines` in `frontend/package.json`) | frontend |
| Gemini API key | | translation only (no test needs it) |

GnuCOBOL does **not** need to be installed on the host: it is inside the `verishift-cobol` image. (The optional
`native` tests use a host `cobc` if one is on `PATH` and are skipped otherwise.)

## Installation

Commands are shown for PowerShell on Windows; on Linux or macOS use `source .venv/bin/activate` and `cp`.

```powershell
git clone https://github.com/jayasuryaa791-pixel/VeriShift.git
cd VeriShift
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r backend/requirements.txt
```

## Configuration

Copy the template and edit it. The backend reads `.env` from the repository root (or from `backend/`) for every variable
not already set in the environment. `.env` is git-ignored; never commit it.

```powershell
Copy-Item .env.example .env
```

| Variable | Required | Meaning |
|---|---|---|
| `GEMINI_API_KEY` | for translation | Your Gemini API key. The placeholder `replace_me` is not a key, so translation fails with it. |
| `GEMINI_MODEL` | for translation | Gemini model name. The code has no default and translation fails if it is unset. `.env.example` holds the value the team configured; set it to a model your key can access. |
| `GEMINI_TIMEOUT_SECONDS` | no | Gemini request timeout in seconds (default 60). |
| `DATABASE_URL` | no | SQLite only (default `sqlite:///./verishift.db`, relative to the directory the backend starts in). |
| `ARTIFACTS_DIR` | no | Uploads, test inputs and runner evidence (default `runs`, relative to the start directory). |
| `MAX_UPLOAD_BYTES` | no | Upload size limit (default 1 MiB). |
| `RUN_TIMEOUT_SECONDS` | no | Run timeout setting (default 5). |

## Build the runner images

The backend starts containers with `--pull never`, so the two images must exist locally first:

```powershell
python sandbox/scripts/build_images.py
```

This builds `verishift-cobol:dev` (Ubuntu 24.04 with GnuCOBOL; the build fails unless `cobc` reports 3.1.2) and
`verishift-python:dev` (Python 3.12 slim) from the digest-pinned base images in `sandbox/images.lock.json`.
`python sandbox/scripts/build_images.py --print` shows the docker commands without running them.

Every container runs with no network, a read-only root filesystem, a non-root user, all capabilities dropped,
`no-new-privileges`, and memory, CPU, process-count, timeout and output-size limits (`sandbox/runner/run_case.py`).
Containers are an isolation layer, not a complete security guarantee.

## Run the application

Backend, from `backend/` with the virtual environment active:

```powershell
cd backend
uvicorn app.main:app --reload
```

The API is under `http://127.0.0.1:8000/api`, the health check is `http://127.0.0.1:8000/healthz` and the interactive
API documentation is `http://127.0.0.1:8000/docs`. Only one backend process may use a SQLite database; a second one is
refused at startup.

Frontend, in a second terminal:

```powershell
cd frontend
npm ci
npm run dev
```

Open `http://localhost:5173`. The dev server forwards `/api` to `http://127.0.0.1:8000` (override with the environment
variable `VERISHIFT_API_PROXY`).

## Verify a sample COBOL program

1. With the images built, `.env` configured, and backend and frontend running, open `http://localhost:5173`.
2. Choose `samples/shipping_calculator.cob` and start the run.
3. The status strip follows the stages: ingesting, scanning, generating cases, translating, verifying, comparing.
4. When the run reaches **awaiting review**, inspect the business rules, the translated Python, and the verdict of each
   test case with its stdout and exit-code differences.
5. Optionally edit the Python and re-verify it, then accept or reject (rejecting needs a comment), and download the
   report.

The same flow is available over the API: `POST /api/projects` with `{"name": "..."}`,
`POST /api/projects/{project_id}/files` (multipart form, field `file`), `POST /api/runs` with
`{"project_id": "...", "config": {"mode": "verishift"}}`, then poll `GET /api/runs/{run_id}` and read
`GET /api/runs/{run_id}/results`.

**Without Gemini:** to see the runner and comparator on their own, `python sandbox/runner/verify_sample.py` (or
`make verify-sample`) runs a bundled COBOL program and a hand-written Python candidate through both images, checks that
repeated runs give the same result, and reports which seeded mutants of the candidate are detected. It writes to
`runs/verify-sample` (git-ignored).

## Reading the results

Each test case gets exactly one verdict. Exit code and stdout are compared (and output files, where a program writes
any); stderr is recorded but not compared.

| Verdict | Meaning |
|---|---|
| `MATCH` | Same exit code and byte-identical output. |
| `MATCH_WHITESPACE_ONLY` | Equal only after normalisation (CRLF/CR unified to LF, trailing spaces stripped from each line). Shown as a warning, **not** as a match. A missing final newline is never normalised away. |
| `MISMATCH_EXIT` / `MISMATCH_OUTPUT` / `MISMATCH_FILE` | Exit code, stdout or an output file differs: the translation behaves differently on this input. |
| `PY_RUNTIME_ERROR` / `PY_TIMEOUT` / `PY_OUTPUT_LIMIT` | The Python candidate crashed, ran too long, or produced too much output. |
| `REFERENCE_INVALID` | The COBOL reference itself did not compile or run correctly; the case says nothing about the translation. |
| `INFRA_ERROR` | Docker or the runner failed; the case is not evidence either way. |

A version's outcome is **no differences observed** only when every case is `MATCH`; otherwise it is
**differences found**. A reviewer may still accept a version with differences, but the run is then recorded as
`accepted_with_mismatches`, never as a successful verification.

## Tests

Run from the repository root (`pytest.ini` sets the test paths), in a shell **without** a real `GEMINI_API_KEY`: no test
calls Gemini, and the translator is replaced by fakes.

Unit, contract and backend tests (no Docker needed; `native` tests run only on POSIX with `cobc` on `PATH`):

```powershell
python -m pytest -q -rs -m "not integration"
```

Backend pipeline against real Docker and the two images, with a stand-in translator (fixed Python candidates, no
Gemini). `VERISHIFT_REQUIRE_DOCKER=1` turns "Docker not available" skips into failures, so a skip is never mistaken for
evidence:

```powershell
$env:VERISHIFT_REQUIRE_DOCKER = "1"; python -m pytest -q -rs backend/tests/integration
```

Runner-level Docker tests (their fixture **rebuilds** the two images first):

```powershell
python -m pytest -q -rs sandbox/tests/integration
```

Contracts in `docs/contracts/` match the Pydantic models:

```powershell
python sandbox/scripts/export_contracts.py --check
```

Frontend type check and production build: `npm ci` and then `npm run build` in `frontend/`.

The latest recorded results, and exactly what they do and do not show, are in
[evaluation/README.md](evaluation/README.md). CI (GitHub Actions) and its limits: [docs/ci.md](docs/ci.md).

## Limitations

- Narrow COBOL subset (see above): no file I/O, `PERFORM`, signed or scaled decimals, `COMP-3`, copybooks or subprograms.
- Finite boundary tests: a clean run is evidence for the tested inputs only.
- GnuCOBOL 3.1.2 is the reference; IBM Enterprise COBOL behaviour may differ.
- The deterministic translation validator (`backend/app/services/translation_validator.py`) is implemented and
  unit-tested but **not yet called** by the pipeline; the pipeline relies on schema validation of Gemini's JSON and on
  execution evidence.
- No real-Gemini end-to-end run (Gemini through the application to Docker) is recorded in this repository yet.
- The numeric helper runtime (`sandbox/harness/verishift_num.py`) is a stub, and COBOL numeric semantics have not been
  probed against the pinned compiler ([docs/numeric-probes.md](docs/numeric-probes.md)).
- SQLite and a single backend process. The backend's access to the Docker daemon is root-equivalent on its host.
- CI does not build the frontend and does not run the Docker tests by default ([docs/ci.md](docs/ci.md)).

## Future work

- Call the translation validator in the pipeline, between translation and execution.
- Widen the subset (`PERFORM`, signed and implied-decimal fields) after numeric probes against the pinned compiler.
- Record real-Gemini evaluation runs, including seeded translation defects and which test cases detect them.
- A frontend CI job and a first run of the manual Docker CI job.

## Team notes

Ownership and integration rules: [TEAM-HANDOFF.md](TEAM-HANDOFF.md). Internal planning notes: [docs/team/](docs/team/).
