from __future__ import annotations

import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.db import init_db  # noqa: E402
from app.main import app  # noqa: E402


def run_smoke() -> None:
    init_db()
    client = TestClient(app)

    proj = client.post("/api/projects", json={"name": "Smoke Payroll", "description": "CLI smoke check"})
    proj.raise_for_status()
    project_id = proj.json()["id"]

    cobol_sample = b"000100 IDENTIFICATION DIVISION.\n000200 PROGRAM-ID. PAYROLL.\n"
    upload = client.post(
        f"/api/projects/{project_id}/files",
        files={"file": ("payroll.cbl", cobol_sample, "text/plain")},
        data={"role": "cobol_source"},
    )
    upload.raise_for_status()

    run = client.post("/api/runs", json={"project_id": project_id, "config": {"mode": "verishift"}})
    run.raise_for_status()
    run_id = run.json()["run_id"]

    status = client.get(f"/api/runs/{run_id}")
    status.raise_for_status()

    code_put = client.put(
        f"/api/runs/{run_id}/code",
        json={"base_version": 1, "source": "def run_batch(inp, out):\n    return {'ok': True}\n"},
    )
    code_put.raise_for_status()

    review = client.post(
        f"/api/runs/{run_id}/review",
        json={"decision": "accept", "code_version": 2, "comment": "Smoke verified"},
    )
    review.raise_for_status()

    report = client.get(f"/api/runs/{run_id}/report?format=json")
    report.raise_for_status()

    print(
        f"SMOKE OK | project={project_id} run={run_id} "
        f"code_v={code_put.json()['version']} review={review.json()['status']}"
    )


if __name__ == "__main__":
    run_smoke()