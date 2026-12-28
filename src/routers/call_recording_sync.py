from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from google.cloud.storage import Bucket
from sqlalchemy.orm import Session

from src.controllers.call_recording_sync import sync_call_recording_controller
from src.database import get_db
from src.storage import get_call_recordings_bucket

call_recording_router = APIRouter(prefix="/call-recording", tags=["recording"])


#BASE URL - GOOGLE.COM - 
# GOOGLE.COM/CONTACT



@call_recording_router.post("/sync")
async def call_recording_sync(
    request: Request,
    recording_file: UploadFile | None = File(None),
    to_phone: str = Form(..., min_length=1),
    from_phone: str = Form(..., min_length=1),
    call_type: str = Form(..., min_length=1),
    created_at: str = Form(..., min_length=1),
    call_duration: str = Form(..., min_length=1),
    service_provider: str = Form(..., min_length=1),
    db: Session = Depends(get_db),
    bucket: Bucket = Depends(get_call_recordings_bucket),
):
    return await sync_call_recording_controller(
        user_id=request.state.user_id,
        recording_file=recording_file,
        to_phone=to_phone,
        from_phone=from_phone,
        call_type=call_type,
        created_at=created_at,
        call_duration=call_duration,
        service_provider=service_provider,
        db=db,
        bucket=bucket,
    )
