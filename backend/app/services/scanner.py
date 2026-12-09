
import hashlib
import re

from app.schemas.common import ScanFinding
from app.schemas.scan import (
    CobolCondition,
    CobolDataItem,
    ScanReport,
)


SUPPORTED_VERBS = {
    "ACCEPT",
    "DISPLAY",
    "MOVE",
    "COMPUTE",
    "IF",
    "ELSE",
    "END-IF",
    "STOP",
}

UNSUPPORTED_VERBS = {
    "COPY",
    "CALL",
    "SORT",
    "MERGE",
}

DATA_PATTERN = re.compile(
    r"^\s*(\d{2})\s+"
    r"([A-Z0-9-]+)\s+"
    r"PIC\s+([9X](?:\(\d+\))?)"
    r"(?:\s+VALUE\s+(.+?))?\s*\.?$",
    re.IGNORECASE,
)


def _detect_format(lines: list[str]) -> str:
    """Conservatively identify fixed or free source format."""

    for line in lines:
        if not line.strip():
            continue

        if len(line) >= 7 and line[:6].strip() == "":
            return "fixed"

        return "unknown"

    return "unknown"


def _clean_line(line: str, source_format: str) -> str:
    """Remove fixed-format sequence and indicator columns."""

    if source_format == "fixed" and len(line) >= 7:
        if line[6] in ("*", "/"):
            return ""

        return line[7:72].strip()

    return line.strip()


def _parse_data_item(
    statement: str,
    line_number: int,
) -> CobolDataItem | None:

    match = DATA_PATTERN.match(statement)

    if not match:
        return None

    level = int(match.group(1))
    name = match.group(2).upper()
    pic = match.group(3).upper()

    picture_match = re.fullmatch(
        r"([9X])(?:\((\d+)\))?",
        pic,
    )

    if not picture_match:
        return None

    picture_type = picture_match.group(1)
    length = int(picture_match.group(2) or 1)

    return CobolDataItem(
        level=level,
        name=name,
        pic=pic,
        line=line_number,
        integer_digits=length if picture_type == "9" else 0,
        scale=0,
        storage_length=length,
        signed=False,
        usage="DISPLAY",
    )

def _join_compute_continuations(
    lines: list[str],
) -> list[tuple[int, str]]:
    """Join multiline COMPUTE statements without consuming the next verb."""

    result = []
    index = 0

    statement_verbs = SUPPORTED_VERBS | UNSUPPORTED_VERBS

    while index < len(lines):
        statement = lines[index].strip()
        line_number = index + 1

        if not statement:
            index += 1
            continue

        if statement.upper().startswith("COMPUTE "):
            combined = statement
            index += 1

            while index < len(lines):
                next_line = lines[index].strip()

                if not next_line:
                    index += 1
                    continue

                next_verb = re.match(
                    r"([A-Z-]+)\b",
                    next_line.upper(),
                )

                if next_verb and next_verb.group(1) in statement_verbs:
                    break

                combined += " " + next_line
                index += 1

                if combined.rstrip().endswith("."):
                    break

            result.append((line_number, combined))
            continue

        result.append((line_number, statement))
        index += 1

    return result

def scan_source(source: str) -> ScanReport:
    """Scan a conservative subset of COBOL source."""

    original_lines = source.splitlines()

    source_format = _detect_format(original_lines)

    cleaned_lines = [
        _clean_line(line, source_format)
        for line in original_lines
    ]

    findings = []
    unsupported = []
    uncertain = []
    data_items = []
    conditions = []
    executable_lines = []

    in_procedure = False
    condition_number = 0

    statements = _join_compute_continuations(cleaned_lines)

    for line_number, statement in statements:

        if not statement:
            continue

        upper = statement.upper()

        if upper.startswith("PROCEDURE DIVISION"):
            in_procedure = True
            continue

        if upper.startswith("DATA DIVISION"):
            continue

        if upper.startswith("WORKING-STORAGE SECTION"):
            continue

        if upper.startswith("IDENTIFICATION DIVISION"):
            continue

        if upper.startswith("PROGRAM-ID"):
            continue

        if not in_procedure:

            item = _parse_data_item(statement, line_number)

            if item:
                data_items.append(item)

            elif re.match(r"^\d{2}\s+", statement):
                finding = ScanFinding(
                    line=line_number,
                    statement=statement,
                    status="UNKNOWN",
                    reason="Data declaration is outside the supported PIC subset.",
                )
                findings.append(finding)
                uncertain.append(finding)

            continue

        # Identify executable statement verb.
        verb_match = re.match(r"([A-Z-]+)", upper)

        if not verb_match:
            continue

        verb = verb_match.group(1)

        if verb in UNSUPPORTED_VERBS:
            finding = ScanFinding(
                line=line_number,
                statement=statement,
                status="UNSUPPORTED",
                reason=f"{verb} is outside the initial supported subset.",
            )
            findings.append(finding)
            unsupported.append(finding)
            executable_lines.append(line_number)
            continue

        if verb in SUPPORTED_VERBS:

            finding = ScanFinding(
                line=line_number,
                statement=statement,
                status="SUPPORTED",
                reason=f"{verb} is supported by the initial scanner subset.",
            )

            findings.append(finding)
            executable_lines.append(line_number)

            if verb == "IF":
                condition_number += 1

                expression = statement[2:].strip()

                variables = re.findall(
                    r"\bWS-[A-Z0-9-]+\b",
                    expression.upper(),
                )

                operators = re.findall(
                    r">=|<=|<>|=|>|<",
                    expression,
                )

                literals = re.findall(
                    r"\b\d+\b",
                    expression,
                )

                conditions.append(
                    CobolCondition(
                        condition_id=f"C{condition_number}",
                        line=line_number,
                        expression=expression,
                        variables=variables,
                        operators=operators,
                        literals=literals,
                    )
                )

            continue

        finding = ScanFinding(
            line=line_number,
            statement=statement,
            status="UNKNOWN",
            reason=f"Unrecognized or unsupported statement: {verb}.",
        )

        findings.append(finding)
        uncertain.append(finding)
        executable_lines.append(line_number)

    if unsupported:
        overall_status = "UNSUPPORTED"
    elif uncertain:
        overall_status = "UNKNOWN"
    else:
        overall_status = "SUPPORTED"

    return ScanReport(
        source_sha256=hashlib.sha256(
            source.encode("utf-8")
        ).hexdigest(),
        source_format=source_format,
        overall_status=overall_status,
        data_items=data_items,
        conditions=conditions,
        findings=findings,
        executable_lines=executable_lines,
        unsupported_constructs=unsupported,
        uncertain_constructs=uncertain,
    )
