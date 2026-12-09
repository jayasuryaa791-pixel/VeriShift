# Message to send to the team

Team, I inspected the current repository and propose that we use
`samples/shipping_calculator.cob` as the first shared reference program.

It uses the initial MVP subset only: WORKING-STORAGE, PIC 9(n)/PIC X(n),
ACCEPT, DISPLAY, MOVE, COMPUTE, IF/ELSE/END-IF and STOP RUN. The rule is:
order amount >= 1000 means free shipping; otherwise shipping is 50.
The first boundary inputs are 0999, 1000 and 1001, with 0000 and 9999 as
domain-edge cases. Inputs include the newline and are hashed as exact ASCII
bytes.

I am adding the proposed shared contracts:
- `ScanReport` in `backend/app/schemas/scan.py`
- `GeneratedTestCase` in `backend/app/schemas/test_cases.py`
- `TranslationResult` in `backend/app/schemas/translation.py`
- JSON fixtures under `docs/contracts/fixtures/`

Please review these interfaces before depending on them.

**M1:** Please confirm the runner accepts the exact `stdin` string encoded as
ASCII, verifies `stdin_sha256` against the exact bytes, and returns the
existing `RunResult`/`ComparisonResult` shape. Please also share the
GnuCOBOL version and numeric probe results. We are keeping the first sample
integer-only until the probes justify expanding numeric support.

**M3:** Please confirm the orchestration can call these public interfaces:
`scan_source(source)`, `generate_tests(source, scan_report)`, and
`translate_source(source, scan_report)`. Let me know if you need different
signatures before we freeze them.

**M4:** Please build against the JSON fixtures first. The UI should show
SUPPORTED / UNSUPPORTED / UNKNOWN exactly, preserve 1-based source line
references, and display test-generation reasons, assumptions, uncertainty
and mapping ranges. A successful scan or translation must not be presented
as proof of equivalence.

Shared rule: Pydantic schemas are authoritative; fixtures and tests change
with any shared contract change. Please flag incompatibilities before
merging dependent work.
