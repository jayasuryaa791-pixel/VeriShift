from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    app_name: str = "VeriShift API"
    app_version: str = "0.1.0"
    database_url: str = "sqlite:///./verishift.db"
    artifacts_dir: Path = Path("runs")
    max_upload_bytes: int = 1_048_576
    run_timeout_seconds: int = 5
    gemini_api_key: str | None = None
    use_fixture_mocks: bool = True

def _load_env_file() -> None:
    candidates = [
        Path(__file__).resolve().parents[2] / ".env",
        Path(__file__).resolve().parents[1] / ".env",
    ]
    for env_path in candidates:
        if not env_path.is_file():
            continue
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
        break


def get_settings() -> Settings:
    _load_env_file()
    raw_gemini_key = os.getenv("GEMINI_API_KEY")
    gemini_key = (
        raw_gemini_key.strip()
        if raw_gemini_key and raw_gemini_key.strip() not in {"", "replace_me"}
        else None
    )
    return Settings(
        database_url=os.getenv("DATABASE_URL", "sqlite:///./verishift.db"),
        artifacts_dir=Path(os.getenv("ARTIFACTS_DIR", "runs")),
        max_upload_bytes=int(os.getenv("MAX_UPLOAD_BYTES", "1048576")),
        run_timeout_seconds=int(os.getenv("RUN_TIMEOUT_SECONDS", "5")),
        gemini_api_key=gemini_key,
        use_fixture_mocks=os.getenv("USE_FIXTURE_MOCKS", "true").lower()
        in {"1", "true", "yes"},
    )



settings = get_settings()