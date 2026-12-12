# Member 2 implementation rules and shared contracts

## 1. Reference program and scope

The first reference program is `samples/shipping_calculator.cob`.
It is fixed-format, ASCII, batch stdin/stdout, integer-only, and uses:
WORKING-STORAGE, PIC 9(n), PIC X(n), ACCEPT, DISPLAY, MOVE, COMPUTE,
IF/ELSE/END-IF, and STOP RUN.

Business rule: input is a four-digit order amount. At 1000 or above,
shipping is 0; below 1000, shipping is 50. Display the status and total.

Expected boundary inputs are `0999`, `1000`, and `1001`. Additional domain
checks should include `0000` and `9999`. Input is the exact ASCII byte string
including the trailing newline (for example `b"0999\\n"`).

## 2. Source of truth

- Pydantic models in `backend/app/schemas/` are authoritative.
- JSON examples in `docs/contracts/fixtures/` are contract fixtures.
- Do not change a shared field without notifying its consumers first.
- A shared contract change must include its fixture and tests in the same PR.
- All source line numbers are 1-based. All line ranges are inclusive.
- JSON is the interchange format. Do not pass Python-only objects across
  member boundaries.

## 3. Scanner rules (Member 2)

The scanner is deterministic and must not call Gemini.

Every construct it encounters must be classified as:
- `SUPPORTED`: recognized and within the agreed subset.
- `UNSUPPORTED`: recognized but deliberately outside the subset.
- `UNKNOWN`: not confidently understood.

Never silently skip an executable statement. Unknown syntax must not be
treated as supported. Preserve source line numbers and original statement
text in findings. The scan report must include the source SHA-256, source
format, data items, conditions, executable lines, unsupported findings and
uncertain findings.

The first sample is fixed-format. Handle columns conservatively; do not
claim general continuation-line support until implemented and tested.

## 4. Test generator rules (Member 2)

- Generate tests deterministically from scanner output.
- For each simple comparison to a literal, generate below / at / above
  values when representable in the field's domain.
- Include domain minimum and maximum for numeric fields.
- Every test has a stable case ID, exact stdin string, encoding, SHA-256
  of the exact encoded stdin bytes, generation reason and optional target
  condition ID.
- Do not invent expected output. Member 1's COBOL runtime is the reference
  execution oracle.
- Do not claim decimal, signed, packed-decimal or overflow semantics until
  Member 1 records the corresponding GnuCOBOL probes.
- If a condition depends on a computed expression or cannot be interpreted
  safely, mark boundary generation as unavailable/uncertain rather than
  guessing.

## 5. Gemini translation rules (Member 2)

- Gemini produces candidate Python and explanatory metadata only.
- Gemini does not decide whether syntax is supported, test expected output,
  or declare equivalence.
- Validate every response against `TranslationResult`.
- Reject missing or malformed mappings, invalid line ranges, and malformed
  structured output.
- Record model ID, prompt version, attempts, latency and token usage when
  available. Keep API keys server-side in environment configuration.
- Retry transient rate-limit/server failures with bounded backoff. Do not
  retry authentication or malformed-request errors indefinitely.
- Translation must preserve COBOL line references and explicitly report
  assumptions, unsupported constructs and uncertain constructs.

## 6. Member handoff contracts

### Member 1 — runtime and verification
Consumes `GeneratedTestCase.stdin` encoded using `stdin_encoding`.
Must verify `stdin_sha256` against the exact bytes passed to both runtimes.
Returns per-implementation status, exit code, stdout/stderr, input hash and
duration, then a MATCH / MISMATCH / INCONCLUSIVE comparison. Supplies numeric
probe evidence before decimal support is enabled.

### Member 3 — backend and orchestration
Calls the public service entry points:
- `scan_source(source: str) -> ScanReport`
- `generate_tests(source: str, scan_report: ScanReport) -> list[GeneratedTestCase]`
- `translate_source(source: str, scan_report: ScanReport) -> TranslationResult`

The exact signatures can be adjusted in a short contract review, but must
then be frozen and documented. Member 3 should use fixture-backed mocks
until each real service is ready. Do not import private helper modules.

### Member 4 — frontend
Consumes JSON matching `ScanReport`, `TranslationResult`, generated test
cases and comparison results. Display status labels verbatim. Show source
line references, reasons, assumptions, unsupported/uncertain findings and
test-generation reasons. Do not infer that a green scan or valid translation
means behavioural equivalence.

## 7. Ownership and integration rules

- Member 2 owns scanner, test generation, Gemini translation and their
  schemas/fixtures.
- Member 1 owns runtime execution, sandboxing and comparator.
- Member 3 owns API, persistence and orchestration.
- Member 4 owns frontend and review workflow.
- Keep pull requests small and focused; integrate continuously.
- No member should edit another member's owned module without agreement.
- Agree public function signatures and schema changes in the team channel
  before implementation depends on them.
- Never execute uploaded COBOL or generated Python directly on the host.
  Container isolation is required, though it is not a complete security
  guarantee.

## 8. Definition of done for the first vertical slice

- Scanner emits a valid `ScanReport` for the reference program.
- It recognizes every construct in the reference program or explicitly
  marks it unsupported/unknown.
- Generator emits deterministic cases for 0999, 1000, 1001, 0000 and 9999.
- Every case hash matches the exact ASCII stdin bytes.
- Translation validates against the shared schema and includes line mappings.
- Member 1 runs identical bytes against COBOL and Python and returns a
  comparison result.
- Member 3 can orchestrate using public service entry points.
- Member 4 can render scan findings, generated cases, mappings and results.
