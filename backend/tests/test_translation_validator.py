
import hashlib

import pytest

from app.schemas.scan import (
    CobolDataItem,
    ScanReport,
)
from app.schemas.translation import (
    BusinessRule,
    LineRange,
    SourceMapping,
    TranslationIssue,
    TranslationResult,
    VariableMapping,
)
from app.services.translation_validator import validate_translation


COBOL_SOURCE = """IDENTIFICATION DIVISION.
PROGRAM-ID. SHIPPING.
DATA DIVISION.
WORKING-STORAGE SECTION.
01 WS-WEIGHT PIC 9(4).
PROCEDURE DIVISION.
    ACCEPT WS-WEIGHT.
    DISPLAY WS-WEIGHT.
    STOP RUN.
"""


def make_scan_report(source=COBOL_SOURCE):
    return ScanReport(
        source_sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
        source_format="fixed",
        overall_status="SUPPORTED",
        data_items=[
            CobolDataItem(
                level=1,
                name="WS-WEIGHT",
                pic="9(4)",
                line=5,
                usage="DISPLAY",
                signed=False,
                integer_digits=4,
                scale=0,
            )
        ],
        executable_lines=[7, 8, 9],
    )


def make_translation():
    return TranslationResult(
        python_source=(
            "weight = input()\n"
            "print(weight)\n"
            "#STOP RUN\n"
        ),
        rules=[
            BusinessRule(
                id="RULE-1",
                description="Accept and display the weight.",
                cobol_lines=[LineRange(start=7, end=8)],
            )
        ],
       mappings=[
            SourceMapping(
                python_lines=(1, 1),
                cobol_lines=[LineRange(start=7, end=7)],
                rule_ids=["RULE-1"],
        ),
            SourceMapping(
                python_lines=(2, 2),
                cobol_lines=[LineRange(start=8, end=8)],
                rule_ids=["RULE-1"],
            ),
            SourceMapping(
                python_lines=(3, 3),
                cobol_lines=[LineRange(start=9, end=9)],
                rule_ids=["RULE-1"],
            ),
    ],
        variables=[
            VariableMapping(
                cobol_name="WS-WEIGHT",
                python_name="weight",
                pic="9(4)",
                int_digits=4,
                scale=0,
                signed=False,
            )
        ],
    )


def test_valid_translation_returns_no_errors():
    errors = validate_translation(
        COBOL_SOURCE,
        make_scan_report(),
        make_translation(),
    )

    assert errors == []


def test_invalid_python_syntax_is_rejected():
    result = make_translation()
    result.python_source = "if True print('broken')"

    errors = validate_translation(
        COBOL_SOURCE,
        make_scan_report(),
        result,
    )

    assert any("syntax" in error.lower() for error in errors)


def test_python_mapping_out_of_range_is_rejected():
    result = make_translation()
    result.mappings[0].python_lines = (1, 10)

    errors = validate_translation(
        COBOL_SOURCE,
        make_scan_report(),
        result,
    )

    assert any("python" in error.lower() for error in errors)


def test_cobol_mapping_out_of_range_is_rejected():
    result = make_translation()
    result.mappings[0].cobol_lines = [
        LineRange(start=100, end=100)
    ]

    errors = validate_translation(
        COBOL_SOURCE,
        make_scan_report(),
        result,
    )

    assert any("cobol" in error.lower() for error in errors)


def test_nonexistent_rule_id_is_rejected():
    result = make_translation()
    result.mappings[0].rule_ids = ["RULE-DOES-NOT-EXIST"]

    errors = validate_translation(
        COBOL_SOURCE,
        make_scan_report(),
        result,
    )

    assert any("rule" in error.lower() for error in errors)


def test_incorrect_variable_pic_metadata_is_rejected():
    result = make_translation()
    result.variables[0].pic = "9(5)"

    errors = validate_translation(
        COBOL_SOURCE,
        make_scan_report(),
        result,
    )

    assert any("variable" in error.lower() for error in errors)


def test_uncovered_executable_line_is_rejected():
    result = make_translation()

    result.mappings.pop()

    errors = validate_translation(
        COBOL_SOURCE,
        make_scan_report(),
        result,
    )

    assert any("coverage" in error.lower() for error in errors)


def test_mismatched_source_hash_is_rejected():
    report = make_scan_report()
    report.source_sha256 = "0" * 64

    errors = validate_translation(
        COBOL_SOURCE,
        report,
        make_translation(),
    )

    assert any("hash" in error.lower() or "sha256" in error.lower()
               for error in errors)
