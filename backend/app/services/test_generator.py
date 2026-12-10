def generate_tests(source: str):    raise NotImplementedError('Member 2: deterministic boundary test generator')
import hashlib
import re

from app.schemas.test_cases import GeneratedTestCase
from app.services.scanner import scan_source


_ACCEPT_PATTERN = re.compile(
    r"^ACCEPT\s+([A-Z][A-Z0-9-]*)\s*\.?$",
    re.IGNORECASE,
)


def _get_input_names(scan_report):
    """Return ACCEPT variables in the order they appear in the program."""
    input_names = []

    for finding in scan_report.findings:
        statement = finding.statement.strip()

        if not re.match(r"^ACCEPT\b", statement, re.IGNORECASE):
            continue

        if finding.status != "SUPPORTED":
            raise ValueError(
                f"Unsupported ACCEPT statement at line {finding.line}: "
                f"{statement}"
            )

        match = _ACCEPT_PATTERN.fullmatch(statement)

        if not match:
            raise ValueError(
                f"Cannot safely interpret ACCEPT statement at line "
                f"{finding.line}: {statement}"
            )

        input_names.append(match.group(1).upper())

    if not input_names:
        raise ValueError("No supported ACCEPT input variables found.")

    if len(input_names) != len(set(input_names)):
        raise ValueError(
            "Repeated ACCEPT variables are not supported by this "
            "generator version."
        )

    return input_names


def _get_domain(item):
    """Return valid boundary values for a supported input data item."""
    if item.scale != 0:
        raise ValueError(
            f"{item.name}: scaled numeric inputs are not supported yet."
        )

    if item.integer_digits > 0:
        maximum = (10 ** item.integer_digits) - 1

        if item.signed:
            minimum = -maximum
        else:
            minimum = 0

        return [
            str(minimum),
            str(maximum),
        ]

    if item.pic.upper().startswith("X"):
        if not item.storage_length:
            raise ValueError(
                f"{item.name}: missing or invalid alphanumeric length."
            )

        return [
            "",
            "A",
            "A" * item.storage_length,
        ]

    raise ValueError(
        f"{item.name}: unsupported input definition PIC {item.pic!r}."
    )


def _get_candidates(item, conditions):
    """Generate domain and condition-boundary candidates for one input."""
    candidates = []
    seen = set()

    def add(value, reason, condition_id=None):
        value = str(value)

        if value not in seen:
            seen.add(value)
            candidates.append({
                "value": value,
                "reason": reason,
                "condition_ids": (
                    {condition_id} if condition_id else set()
                ),
            })
        else:
            for candidate in candidates:
                if candidate["value"] == value:
                    candidate["reason"] += f"; {reason}"

                    if condition_id:
                        candidate["condition_ids"].add(condition_id)

                    break

    domain = _get_domain(item)

    add(domain[0], "minimum valid input")
    add(domain[1], "maximum valid input")

    # Alphanumeric inputs have no numeric comparison boundaries here.
    if item.integer_digits == 0:
        for value in domain:
            add(value, "alphanumeric length boundary")
        return candidates

    minimum = int(domain[0])
    maximum = int(domain[1])

    for condition in conditions:
        if item.name.upper() not in {
            name.upper() for name in condition.variables
        }:
            continue

        for literal in condition.literals:
            try:
                threshold = int(literal)
            except (TypeError, ValueError):
                continue

            for value, label in (
                (threshold - 1, "immediately below condition threshold"),
                (threshold, "at condition threshold"),
                (threshold + 1, "immediately above condition threshold"),
            ):
                if minimum <= value <= maximum:
                    add(value, label, condition.condition_id)

    return candidates


def generate_tests(source: str) -> list[GeneratedTestCase]:
    """
    Generate deterministic boundary test cases from supported COBOL source.

    The generator varies one ACCEPT variable at a time while keeping all
    other inputs at their baseline values.
    """
    scan_report = scan_source(source)

    if scan_report.overall_status != "SUPPORTED":
        raise ValueError(
            "Cannot generate tests for a source file that is not fully "
            f"supported by the scanner. Status: {scan_report.overall_status}"
        )

    if scan_report.unsupported_constructs or scan_report.uncertain_constructs:
        raise ValueError(
            "Cannot safely generate tests while unsupported or uncertain "
            "constructs remain."
        )

    input_names = _get_input_names(scan_report)

    data_items = {
        item.name.upper(): item
        for item in scan_report.data_items
    }

    for name in input_names:
        if name not in data_items:
            raise ValueError(
                f"ACCEPT variable {name} has no matching data definition."
            )

    # Determine the baseline value for every accepted variable.
    baseline = {}

    for name in input_names:
        item = data_items[name]
        baseline[name] = _get_domain(item)[0]

        if item.integer_digits == 0:
            baseline[name] = "A"

    generated = {}

    def add_case(values, reason, condition_ids=None):
        formatted_values = {}

        for name in input_names:
            item = data_items[name]
            value = values[name]

            if item.integer_digits > 0:
                value = str(value).zfill(item.integer_digits)
            else:
                value = str(value)

            formatted_values[name] = value

        stdin = "\n".join(
            formatted_values[name] for name in input_names
        ) + "\n"

        stdin_bytes = stdin.encode("ascii")
        digest = hashlib.sha256(stdin_bytes).hexdigest()

        if stdin not in generated:
            generated[stdin] = {
                "reason": reason,
                "condition_ids": set(condition_ids or []),
                "digest": digest,
            }
        else:
            generated[stdin]["reason"] += f"; {reason}"
            generated[stdin]["condition_ids"].update(
                condition_ids or []
            )

    # Include one complete baseline case.
    # Include one complete baseline case.
    add_case(
        baseline,
        "baseline input using valid minimum/default values",
    )

    # Vary each accepted input independently.
    for name in input_names:
        item = data_items[name]
        candidates = _get_candidates(item, scan_report.conditions)

        for candidate in candidates:
            values = baseline.copy()
            values[name] = candidate["value"]

            add_case(
                values,
                f"{name}: {candidate['reason']}",
                candidate["condition_ids"],
            )

    results = []

    for stdin, details in generated.items():
        condition_ids = sorted(details["condition_ids"])

        results.append(
            GeneratedTestCase(
                case_id=f"TC-{details['digest'][:12]}",
                stdin=stdin,
                stdin_encoding="ascii",
                stdin_sha256=details["digest"],
                generation_reason=details["reason"],
                target_condition=(
                    ", ".join(condition_ids) if condition_ids else None
                ),
                seed=None,
            )
        )

    return results
