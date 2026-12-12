# Sample COBOL programs

Small batch programs used to exercise the pipeline (stdin in, stdout out). Results below were produced on 2026-12-13 by calling `scan_source` and `generate_tests` from
`backend/app/services/` directly on each file; no Gemini call and no container run is involved in these numbers.

| File | What it does | Scanner status | Generated test cases |
|---|---|---|---|
| `shipping_calculator.cob` | Reads an order amount (`PIC 9(4)`); free shipping from 1000, otherwise a fee of 50; prints a status and the total | `SUPPORTED` | 5 |
| `discount_checker.cob` | Reads an age (`PIC 9(2)`) and an amount (`PIC 9(5)`); prints ADULT/MINOR and STANDARD/HIGH | `SUPPORTED` | 9 |
| `payroll.cob` | Gross pay, tax and net pay with implied-decimal fields | `SUPPORTED` (incorrect, see below) | none: the generator stops with "No supported ACCEPT input variables found." |

`shipping_calculator.cob` is the sample used in the backend's Docker integration tests
(`backend/tests/integration/test_pipeline_docker.py`), together with hand-written Python candidates in
`backend/tests/data/` (a correct one, one with a boundary bug, one without `PIC X` padding).

## `payroll.cob` is outside the supported subset

It uses `PIC 9(3)V99` and `PIC V999` fields, `MULTIPLY ... GIVING ... ROUNDED`, `SUBTRACT` and a paragraph name, none
of which the scanner supports. It is kept as an example of a program VeriShift must refuse.

**Known scanner gap:** the file has sequence numbers in columns 1-6. The scanner's format detection only recognises
fixed format when columns 1-6 are blank, so it reports the format as unknown, matches none of its rules, and returns
`SUPPORTED` with zero findings and zero data items. A run of it is still stopped before translation and before anything is executed,
because the test generator finds no supported `ACCEPT` field and fails the `generating_cases` stage. Fixing the
scanner (strip or recognise sequence numbers, and never report `SUPPORTED` for a program with no recognised
statements) is open work.

## Other programs used by the tests

- `sandbox/tests/data/premium.cbl` with `premium_candidate.py`, `premium_cases.json` and the seeded mutants in
  `sandbox/tests/data/mutants/`: used by `sandbox/runner/verify_sample.py` (`make verify-sample`) to exercise the
  runner and comparator without Gemini.
- `backend/tests/data/sales_tax.cob` (decimal rounding and truncation), `does_not_compile.cob` (an invalid reference)
  and Python candidates that raise, loop forever or use floats instead of decimals.

## Adding a sample

Keep the source ASCII, one program per file, input on stdin and output on stdout, inside the subset described in the
[README](../README.md#supported-cobol-subset). If a sample comes from elsewhere, keep its original source, licence and
attribution in a named subfolder and keep modifications separate. Do not claim a sample is supported until it has
been scanned, test cases have been generated, and it has compiled in the `verishift-cobol` image.
