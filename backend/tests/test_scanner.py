
from pathlib import Path

from app.services.scanner import scan_source

# Resolved from this file, not the working directory, so the tests pass from the repo root, backend/ or CI.
SAMPLE = Path(__file__).resolve().parents[2] / "samples" / "shipping_calculator.cob"


def test_shipping_calculator_scan():
    source = SAMPLE.read_text(encoding="utf-8")

    result = scan_source(source)

    assert result.source_format == "fixed"
    assert result.overall_status == "SUPPORTED"
    assert len(result.data_items) == 4
    assert len(result.conditions) == 1
    assert result.unsupported_constructs == []
    assert result.uncertain_constructs == []


def test_scanner_extracts_condition():
    source = SAMPLE.read_text(encoding="utf-8")

    result = scan_source(source)

    condition = result.conditions[0]

    assert condition.condition_id == "C1"
    assert "WS-ORDER-AMOUNT" in condition.variables
    assert ">=" in condition.operators
    assert "1000" in condition.literals


def test_scanner_extracts_data_items():
    source = SAMPLE.read_text(encoding="utf-8")

    result = scan_source(source)

    names = [item.name for item in result.data_items]

    assert "WS-ORDER-AMOUNT" in names
    assert "WS-SHIPPING-FEE" in names
    assert "WS-TOTAL" in names
    assert "WS-STATUS" in names
