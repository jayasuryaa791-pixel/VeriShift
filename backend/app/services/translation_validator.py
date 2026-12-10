
import ast
import hashlib

from app.schemas.scan import ScanReport
from app.schemas.translation import TranslationResult


def validate_translation(
    source: str,
    scan_report: ScanReport,
    result: TranslationResult,
) -> list[str]:
    """
    Validate deterministic consistency between COBOL source,
    scanner output, and generated translation.

    This function never executes generated Python code.
    It only parses the Python source for syntax validation.
    """

    errors: list[str] = []

    # 1. Verify that the scanner report belongs to this source.
    source_hash = hashlib.sha256(
        source.encode("utf-8")
    ).hexdigest()

    if source_hash != scan_report.source_sha256:
        errors.append(
            "Source hash (SHA-256) does not match the scanner report."
        )

    # 2. Validate Python syntax without executing the code.
    try:
        ast.parse(result.python_source)
    except SyntaxError as exc:
        errors.append(
            f"Python syntax error at line {exc.lineno}: {exc.msg}"
        )

    python_line_count = len(result.python_source.splitlines())
    cobol_line_count = len(source.splitlines())

    # 3. Validate Python and COBOL source mapping ranges.
    for index, mapping in enumerate(result.mappings):
        start, end = mapping.python_lines

        if start < 1 or end > python_line_count:
            errors.append(
                f"Python mapping {index} references lines "
                f"{start}-{end}, but generated Python has "
                f"{python_line_count} lines."
            )

        for line_range in mapping.cobol_lines:
            if line_range.start < 1 or line_range.end > cobol_line_count:
                errors.append(
                    f"COBOL mapping {index} references lines "
                    f"{line_range.start}-{line_range.end}, but "
                    f"source has {cobol_line_count} lines."
                )

    # 4. Validate rule IDs and duplicate rule definitions.
    rule_ids = [rule.id for rule in result.rules]
    known_rule_ids = set(rule_ids)

    if len(rule_ids) != len(known_rule_ids):
        errors.append("Duplicate business rule IDs found.")

    for index, mapping in enumerate(result.mappings):
        for rule_id in mapping.rule_ids:
            if rule_id not in known_rule_ids:
                errors.append(
                    f"Mapping {index} references unknown rule ID "
                    f"'{rule_id}'."
                )

    # Validate COBOL line ranges inside business rules.
    for rule in result.rules:
        for line_range in rule.cobol_lines:
            if (
                line_range.start < 1
                or line_range.end > cobol_line_count
            ):
                errors.append(
                    f"Rule '{rule.id}' references invalid COBOL "
                    f"lines {line_range.start}-{line_range.end}."
                )

    # 5. Validate COBOL line ranges inside translation issues.
    all_issues = result.unsupported + result.uncertain

    for issue in all_issues:
        for line_range in issue.cobol_lines:
            if (
                line_range.start < 1
                or line_range.end > cobol_line_count
            ):
                errors.append(
                    f"Translation issue '{issue.source_construct}' "
                    f"references invalid COBOL lines "
                    f"{line_range.start}-{line_range.end}."
                )

    # 6. Validate variable mappings against scanner metadata.
    scanned_items = {
        item.name.upper(): item
        for item in scan_report.data_items
    }

    seen_cobol_names: set[str] = set()
    seen_python_names: set[str] = set()

    for variable in result.variables:
        cobol_name = variable.cobol_name.upper()
        python_name = variable.python_name

        if cobol_name in seen_cobol_names:
            errors.append(
                f"Duplicate COBOL variable mapping: '{cobol_name}'."
            )

        if python_name in seen_python_names:
            errors.append(
                f"Duplicate Python variable mapping: '{python_name}'."
            )

        seen_cobol_names.add(cobol_name)
        seen_python_names.add(python_name)

        scanned_item = scanned_items.get(cobol_name)

        if scanned_item is None:
            errors.append(
                f"Variable '{variable.cobol_name}' does not exist "
                "in scanner data items."
            )
            continue

        if variable.pic.upper() != scanned_item.pic.upper():
            errors.append(
                f"Variable '{variable.cobol_name}' has PIC "
                f"'{variable.pic}', expected '{scanned_item.pic}'."
            )

        if variable.int_digits != scanned_item.integer_digits:
            errors.append(
                f"Variable '{variable.cobol_name}' has "
                f"{variable.int_digits} integer digits, expected "
                f"{scanned_item.integer_digits}."
            )

        if variable.scale != scanned_item.scale:
            errors.append(
                f"Variable '{variable.cobol_name}' has scale "
                f"{variable.scale}, expected {scanned_item.scale}."
            )

        if variable.signed != scanned_item.signed:
            errors.append(
                f"Variable '{variable.cobol_name}' signed metadata "
                "does not match scanner output."
            )

    # 7. Require every executable COBOL line to be accounted for
    # by either a source mapping or an unsupported/uncertain issue.
    covered_lines: set[int] = set()

    for mapping in result.mappings:
        for line_range in mapping.cobol_lines:
            covered_lines.update(
                range(line_range.start, line_range.end + 1)
            )

    for issue in all_issues:
        for line_range in issue.cobol_lines:
            covered_lines.update(
                range(line_range.start, line_range.end + 1)
            )

    for line in scan_report.executable_lines:
        if line not in covered_lines:
            errors.append(
                f"Coverage error: executable COBOL line {line} "
                "is not mapped or marked as unsupported/uncertain."
            )

    return errors
