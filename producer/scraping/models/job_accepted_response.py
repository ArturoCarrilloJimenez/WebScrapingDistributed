from datetime import datetime
from typing import Optional
from pydantic import BaseModel

from shared import ExecutionMode


class JobAcceptedResponse(BaseModel):
    job_id: str
    run_id: Optional[str] = None
    execution_mode: ExecutionMode = ExecutionMode.BATCH
    deadline_at: Optional[datetime] = None
    status: str = "accepted"
    message: str = "El procesamiento ha comenzado en segundo plano."
