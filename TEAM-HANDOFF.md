# Team handoff

## Shared rule
Pydantic schemas in `backend/app/schemas/` are authoritative. Example payloads are in `docs/contracts/fixtures/`. Tell every consumer before changing a shared field.

## Member 1 — runtime and verification
Own `sandbox/` and comparator. Deliver COBOL compile/run, Python run, identical stdin bytes, stdout/stderr/exit code capture, timeout/output caps, comparator verdict, numeric probes and three seeded defects.

## Member 2 — analysis and AI
Own scanner, test generator and Gemini translation. Deliver conservative SUPPORTED/UNSUPPORTED/UNKNOWN findings, structured translation + mappings, deterministic tests. Reject unknown syntax rather than guessing.

## Member 3 — backend
Own API, persistence, orchestration and reports. Use fixture-backed mocks while other modules are incomplete; integrate their real interfaces continuously.

## Member 4 — frontend
Own React UI: upload, source view, scan findings, translation, tests, mismatch details and accept/reject review. Use fixture JSON until API endpoints are ready.

## Integration
Agree contracts first. Push small commits frequently. Do not wait until the final day to integrate.
