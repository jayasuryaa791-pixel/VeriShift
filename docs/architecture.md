# Architecture

Gemini generates candidate code; it does not decide support, test inputs, expected outputs or verdicts. The scanner,
test generator and comparator are deterministic. Uploaded COBOL and generated Python are never executed directly on
the host: they run only inside the runner containers. Containers are an isolation layer, not a complete security
guarantee.

## Pipeline

Solid boxes are implemented and called by the pipeline. The dashed box is implemented and unit-tested but **not yet
called** by the orchestrator (see [Implemented vs planned](#implemented-vs-planned)).

```mermaid
flowchart TD
    UI["React review UI<br/>frontend/src"] -->|"POST /api/projects<br/>POST /api/projects/{id}/files"| ING
    UI -->|"POST /api/runs"| ORCH

    subgraph Backend["FastAPI backend (backend/app)"]
        ING["Upload validation and storage<br/>services/ingest.py"]
        ORCH["Orchestrator<br/>services/orchestrator.py"]
        SCAN["Scanner<br/>services/scanner.py<br/>SUPPORTED / UNSUPPORTED / UNKNOWN"]
        GEN["Test generator<br/>services/test_generator.py<br/>boundary stdin cases"]
        TR["Gemini translator<br/>services/translator.py<br/>schema-validated JSON"]
        VAL["Translation validator<br/>services/translation_validator.py"]
        RA["Runner adapter<br/>services/runner_adapter.py"]
        CMP["Comparator<br/>services/comparator.py<br/>verdict per case"]
        VER["Verification state, review, report<br/>services/verification.py, services/report.py"]
        DB[("SQLite<br/>models/entities.py")]
        ART[("Artifacts directory<br/>inputs, code snapshots, evidence")]
    end

    GEMINI(["Gemini API"])

    subgraph Sandbox["Docker runner (sandbox/)"]
        RC["runner/run_case.py"]
        COB["verishift-cobol:dev<br/>GnuCOBOL 3.1.2: compile and run"]
        PY["verishift-python:dev<br/>Python 3.12: run candidate"]
    end

    ORCH --> SCAN --> GEN --> TR
    TR <-->|"prompt / JSON"| GEMINI
    TR -.->|"planned"| VAL
    TR --> RA
    RA --> RC
    RC -->|"same stdin bytes"| COB
    RC -->|"same stdin bytes"| PY
    COB -->|"stdout, stderr, exit code"| CMP
    PY -->|"stdout, stderr, exit code"| CMP
    CMP --> VER
    VER -->|"GET /api/runs/{id}/results<br/>POST /api/runs/{id}/review<br/>GET /api/runs/{id}/report"| UI
    UI -->|"PUT /api/runs/{id}/code<br/>POST /api/runs/{id}/verify"| ORCH

    ORCH --- DB
    ORCH --- ART
    style VAL stroke-dasharray: 5 5
```

## Stages

The orchestrator (`backend/app/services/orchestrator.py`, `PIPELINE_STAGES`) runs one background job per run. Each
stage is recorded in `stage_attempts`; a failure stops the run with its message stored in `stage_error.json`.

| Stage | Module | What happens |
|---|---|---|
| `ingesting` | `ingest.py` | The uploaded COBOL source is loaded from the artifacts directory. Uploads were already checked on arrival: non-empty, size limit, UTF-8/ASCII text (EBCDIC or binary rejected), fixed-format lines no longer than 80 columns. |
| `scanning` | `scanner.py` | Classifies each statement and data item; writes `scan_report.json`. |
| `generating_cases` | `test_generator.py` | Refuses any program whose scan status is not `SUPPORTED`. Derives boundary values from `PIC 9(n)` / `PIC X(n)` widths and `IF` literals for the `ACCEPT`ed fields; each case is a stdin file with its SHA-256. |
| `translating` | `translator.py` | One Gemini call with structured output (`TranslationResult` schema): Python source, rules, mappings, assumptions, unsupported and uncertain constructs. The call's metadata (model, prompt version, latency, tokens; never the key or the prompt) goes to `gemini_calls`. The candidate becomes code version 1. |
| `verifying` | `runner_adapter.py`, `sandbox/runner/run_case.py` | Compiles the COBOL once, then runs every case in the COBOL image and in the Python image with identical stdin. Input hashes and snapshots of the reference and the candidate are checked so that evidence always belongs to the bytes that were verified. |
| `comparing` | `comparator.py` | Assigns one verdict per case and stores the differences. On success the run moves to `awaiting_review`. |

## Run states and review

```
queued -> running -> awaiting_review | failed
awaiting_review -> queued -> running -> awaiting_review      (edit code with PUT /code, or retry with POST /verify)
awaiting_review -> accepted | accepted_with_mismatches       (accept)
awaiting_review | failed -> rejected                         (reject; a comment is required)
```

A re-verification runs the edited Python against the same COBOL reference and the same inputs; it never generates new
tests or calls Gemini again. Accepting a version whose cases are not all `MATCH` records `accepted_with_mismatches`,
which is never reported as a successful verification. Reports: `GET /api/runs/{id}/report?format=md|html|json`.

## Isolation of the runner

`sandbox/runner/run_case.py` starts each container with `--pull never`, `--network none`, `--read-only`, a non-root
user, `--cap-drop ALL`, `no-new-privileges`, memory, CPU and process-count limits, a tmpfs work area, a timeout and an
output cap. The images are built from digest-pinned bases (`sandbox/images.lock.json`); the COBOL image build fails
unless `cobc` reports 3.1.2. The backend talks to the local Docker daemon, which is root-equivalent on that host.

## Persistence

SQLite through SQLAlchemy (`backend/app/models/entities.py`): `projects`, `files`, `runs`, `stage_attempts`,
`gemini_calls`, `code_versions`, `test_cases`, `verification_attempts`, `executions`, `comparisons`, `reviews`. Large
evidence (inputs, stdout and stderr, code snapshots) lives in `ARTIFACTS_DIR`. Only one backend process may use a
database (`backend/app/services/instance_lock.py`); at startup it marks runs left active by a crash as failed.

## Contracts

The Pydantic models in `backend/app/schemas/` are authoritative. `docs/contracts/` holds the exported JSON schemas and
example fixtures (`python sandbox/scripts/export_contracts.py --check` keeps them in sync). See
[contracts/README.md](contracts/README.md) and, for the runner interface, [member1-integration.md](member1-integration.md).

## Implemented vs planned

| Component | Status |
|---|---|
| Upload validation, scanner, test generator | Implemented, called by the pipeline, unit-tested |
| Gemini translator | Implemented and called by the pipeline; unit-tested with a fake Gemini client only. No real-Gemini end-to-end run is recorded ([evaluation/README.md](../evaluation/README.md)) |
| Translation validator (`translation_validator.py`: source hash matches the scan, Python parses without being executed, mapping and rule line ranges are valid, rule IDs are unique, variable mappings agree with the scanner, every executable COBOL line is accounted for) | Implemented and unit-tested; **not called** by the orchestrator yet. Planned: run it between translation and execution |
| Docker runner, comparator, verification attempts, re-verification, review, reports | Implemented; backend pipeline tested against real Docker with a stand-in translator |
| Numeric runtime for scaled decimals (`sandbox/harness/verishift_num.py`) | Stub; planned after numeric probes ([numeric-probes.md](numeric-probes.md)) |
| Wider COBOL subset (`PERFORM`, signed and implied-decimal fields, file I/O) | Planned |
| `GET /api/runs/{id}/events` (server-sent events) | Sends a single snapshot event; the UI polls `GET /api/runs/{id}` |
| Production deployment (systemd, nginx, TLS, backups) | Documented in [deploy/README.md](../deploy/README.md) |
