from __future__ import annotations

import json
import logging
from typing import Any, Optional
from arq.jobs import Job, JobStatus
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.core.arq import JOB_OWNER_PREFIX, get_arq_pool
from app.core.dependencies import CurrentPrincipal

logger = logging.getLogger(__name__)


class JobStateResponse(BaseModel):
    job_id: str
    status: str
    result: Optional[Any] = None
    error: Optional[str] = None


router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get("/{job_id}", response_model=JobStateResponse)
async def get_job_status(
    job_id: str,
    principal: CurrentPrincipal,
) -> JobStateResponse:
    pool = get_arq_pool()
    if not pool:
        raise HTTPException(status_code=503, detail="ARQ Redis pool not initialized")

    try:
        raw_owner = await pool.get(f"{JOB_OWNER_PREFIX}{job_id}")
        if not raw_owner:
            raise HTTPException(status_code=404, detail="Job not found.")
        if isinstance(raw_owner, (bytes, bytearray)):
            raw_owner = raw_owner.decode("utf-8")
        owner = json.loads(raw_owner)
        if not isinstance(owner, dict) or owner.get("organization_id") != principal.organization_id:
            raise HTTPException(status_code=404, detail="Job not found.")
        if principal.role.lower() == "member" and owner.get("user_id") != principal.user_id:
            raise HTTPException(status_code=404, detail="Job not found.")

        job = Job(job_id, pool)
        status = await job.status()

        response = JobStateResponse(
            job_id=job_id,
            status=status.value if isinstance(status, JobStatus) else str(status),
        )

        if status == JobStatus.complete:
            try:
                info = await job.result_info()
                if info:
                    response.result = info.result
                    response.error = info.error
            except Exception:
                pass

        return response
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Failed to retrieve status for job %s: %s", job_id, exc)
        raise HTTPException(status_code=404, detail="Job not found.")
