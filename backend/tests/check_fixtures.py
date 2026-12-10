import json
from pathlib import Path

files = [
    "../docs/contracts/fixtures/scan-report.json",
    "../docs/contracts/fixtures/test-cases.json",
    "../docs/contracts/fixtures/translation-result.json",
]

for filename in files:
    try:
        with open(filename, "r", encoding="utf-8") as file:
            json.load(file)

        print(f"{filename}: VALID")

    except json.JSONDecodeError as error:
        print(f"{filename}: INVALID")
        print(f"Line: {error.lineno}")
        print(f"Column: {error.colno}")
        print(f"Reason: {error.msg}")