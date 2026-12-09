
import hashlib
from pathlib import Path

from app.services.test_generator import generate_tests


def test_shipping_calculator_generates_boundary_cases():
    sample_path = (
        Path(__file__).resolve().parents[2]
        / "samples"
        / "shipping_calculator.cob"
    )

    source = sample_path.read_text()
    cases = generate_tests(source)

    values = {case.stdin for case in cases}

    assert len(cases) == 5
    assert values == {
        "0000\n",
        "0999\n",
        "1000\n",
        "1001\n",
        "9999\n",
    }


def test_generator_handles_multiple_inputs_and_conditions():
    source = (
        "       IDENTIFICATION DIVISION.\n"
        "       PROGRAM-ID. MULTI-INPUT.\n"
        "       DATA DIVISION.\n"
        "       WORKING-STORAGE SECTION.\n"
        "       01 WS-AGE PIC 9(2).\n"
        "       01 WS-SALARY PIC 9(5).\n"
        "       PROCEDURE DIVISION.\n"
        "           ACCEPT WS-AGE\n"
        "           ACCEPT WS-SALARY\n"
        "           IF WS-AGE >= 18\n"
        "               DISPLAY WS-AGE\n"
        "           END-IF\n"
        "           IF WS-SALARY < 50000\n"
        "               DISPLAY WS-SALARY\n"
        "           END-IF\n"
        "           STOP RUN.\n"
    )

    cases = generate_tests(source)

    inputs = {
        tuple(case.stdin.strip().splitlines())
        for case in cases
    }

    assert len(cases) == 9

    # Age boundaries, with salary held at its baseline.
    assert ("17", "00000") in inputs
    assert ("18", "00000") in inputs
    assert ("19", "00000") in inputs
    assert ("99", "00000") in inputs

    # Salary boundaries, with age held at its baseline.
    assert ("00", "49999") in inputs
    assert ("00", "50000") in inputs
    assert ("00", "50001") in inputs
    assert ("00", "99999") in inputs


def test_generated_cases_have_valid_sha256():
    sample_path = (
        Path(__file__).resolve().parents[2]
        / "samples"
        / "shipping_calculator.cob"
    )

    cases = generate_tests(sample_path.read_text())

    for case in cases:
        expected_hash = hashlib.sha256(
            case.stdin.encode("ascii")
        ).hexdigest()

        assert case.stdin_sha256 == expected_hash


def test_generator_is_deterministic():
    sample_path = (
        Path(__file__).resolve().parents[2]
        / "samples"
        / "shipping_calculator.cob"
    )

    source = sample_path.read_text()

    first_run = generate_tests(source)
    second_run = generate_tests(source)

    assert [case.model_dump() for case in first_run] == [
        case.model_dump() for case in second_run
    ]

def test_discount_checker_generates_boundaries_for_both_inputs():
    from pathlib import Path
    from app.services.test_generator import generate_tests
    import hashlib

    sample_path = (
        Path(__file__).resolve().parents[2]
        / "samples"
        / "discount_checker.cob"
    )

    cases = generate_tests(sample_path.read_text())

    assert len(cases) == 9

    inputs = [case.stdin.strip().splitlines() for case in cases]

    assert all(len(values) == 2 for values in inputs)

    ages = {values[0] for values in inputs}
    amounts = {values[1] for values in inputs}

    assert ages == {"00", "17", "18", "19", "99"}
    assert amounts == {
        "00000", "49999", "50000", "50001", "99999"
    }

    # Each generated case must retain the other input's baseline.
    assert all(
        values[1] == "00000"
        for values in inputs
        if values[0] != "00"
    )
    assert all(
        values[0] == "00"
        for values in inputs
        if values[1] != "00000"
    )

    # Verify every SHA-256 hash against its exact stdin.
    for case in cases:
        expected_hash = hashlib.sha256(case.stdin.encode("ascii")).hexdigest()
        assert case.stdin_sha256 == expected_hash
