from fastapi import APIRouter, UploadFile, File, HTTPException
from app.schemas.common import JobAccepted
router = APIRouter(prefix="/api")
@router.post("/jobs", response_model=JobAccepted)
async def create_job(source: UploadFile = File(...)):
    if not source.filename or not source.filename.lower().endswith((".cob", ".cbl")):
        raise HTTPException(400, "Upload a .cob or .cbl file")
    data = await source.read()
    if not data:
        raise HTTPException(400, "Source file is empty")
    # TODO: enforce configured size limit, persist source, launch orchestration.
    return JobAccepted(job_id="prototype-job", status="accepted",
                       message="Upload accepted; pipeline is not implemented yet.")
