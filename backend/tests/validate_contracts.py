import json
from pathlib import Path

from app.schemas.scan import ScanReport
from app.schemas.test_cases import GeneratedTestCase
from app.schemas.translation import TranslationResult

fixtures = [
    ("scan-report.json", ScanReport),
    ("test-cases.json", GeneratedTestCase),
    ("translation-result.json", TranslationResult),
]

base = Path("../docs/contracts/fixtures")

for filename, schema in fixtures:
    try:
        data = json.loads((base / filename).read_text(encoding="utf-8"))

        if isinstance(data, list):
            for item in data:
                schema.model_validate(item)
        else:
            schema.model_validate(data)

        print(f"{filename}: SCHEMA VALID")

    except Exception as error:
        print(f"{filename}: VALIDATION FAILED")
        print(error)