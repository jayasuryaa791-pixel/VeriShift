from __future__ import annotations

import hashlib
import re
from pathlib import Path

from app.config import settings
from app.schemas.api import FileValidationReport

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]")
max_upload_bytes: int = settings.max_upload_bytes

def sanitize_filename(filename: str | None, fallback: str = "upload.dat") -> str:
    if not filename:
        return fallback
    base = Path(filename).name
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._")
    return cleaned or fallback


def compute_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def detect_cobol_format(text: str) -> str:
    lines = text.splitlines()
    for line in lines:
        stripped = line.lstrip()
        if not stripped or stripped.startswith("*>"):
            continue
        if len(line) >= 7 and line[6] in {"*", "/", "-", "D", "d"}:
            return "fixed"
        if len(line) >= 8 and line[:6].strip().isdigit():
            return "fixed"
    return "free"


def validate_upload(
    data: bytes,
    role: str,
    max_bytes: int | None = None,
) -> FileValidationReport:
    limit = max_upload_bytes if max_bytes is None else max_bytes
    errors: list[str] = []
    warnings: list[str] = []

    if not data:
        errors.append("Uploaded file is empty.")
        return FileValidationReport(valid=False, errors=errors, warnings=warnings)

    if len(data) > limit:
        errors.append(f"File size ({len(data)} bytes) exceeds limit ({limit} bytes).")

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        errors.append(f"File must be valid UTF-8/ASCII text (EBCDIC or binary rejected): {exc}")
        return FileValidationReport(valid=len(errors) == 0, errors=errors, warnings=warnings)

    if role == "cobol_source":
        fmt = detect_cobol_format(text)
        if fmt == "fixed":
            for idx, raw_line in enumerate(text.splitlines(), start=1):
                if len(raw_line) > 80:
                    errors.append(f"Line {idx} exceeds column 80 ({len(raw_line)} chars) in fixed format.")
                elif len(raw_line) > 72 and raw_line[72:].strip():
                    warnings.append(f"Line {idx} has content past column 72 ({len(raw_line)} chars).")

    return FileValidationReport(valid=len(errors) == 0, errors=errors, warnings=warnings)


def stored_file_path(project_id: str, file_id: str, filename: str, base_dir: Path | None = None) -> Path:
    """Where persist_upload stores (project_id, file_id, filename). Readers use this to find a stored file."""
    root = settings.artifacts_dir if base_dir is None else base_dir
    return root / "projects" / project_id / "files" / file_id / sanitize_filename(filename)


def persist_upload(
    project_id: str,
    file_id: str,
    filename: str,
    data: bytes,
    base_dir: Path | None = None,
) -> tuple[str, str, int]:
    target_path = stored_file_path(project_id, file_id, filename, base_dir)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_bytes(data)
    return str(target_path), compute_sha256(data), len(data)