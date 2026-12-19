from json import JSONDecodeError
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile, HTTPException
from google.cloud.storage import Bucket
from sqlalchemy.orm import Session
from src.controllers.call_recording_sync import fetch_recording_from_bucket,fetch_call_recordings
from src.controllers.call_recording_sync import sync_call_recording_controller
from src.database import get_db
from src.storage import get_call_recordings_bucket

call_recording_router = APIRouter(prefix="/call-recording", tags=["recording"])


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

@call_recording_router.get("/")
async def get_call_recordings(request:Request,page:int=1,limit:int=20,user_id:str="",account_name:str="",call_type:str="",from_period:str="",to_period="",service_provider:str="",account_id:str="",db: Session = Depends(get_db)):
    user_role = request.state.role
    return await fetch_call_recordings(page=page, limit=limit, user_role=user_role,period_from=from_period,period_to=to_period, user_id=user_id, account_name=account_name, call_type=call_type, service_provider=service_provider, account_id=account_id, db=db)


@call_recording_router.post("/file")
async def get_call_recording(request:Request,db_session:Session = Depends(get_db),bucket: Bucket = Depends(get_call_recordings_bucket)):
    user_role = request.state.role

    try:
        request_body = await request.json()
    except JSONDecodeError:
        raise HTTPException(status_code=400, detail="Bad Request")
    try:
        recording_id = request_body.get("recording_id","")
        recording_path = request_body.get("recording_path","")

        if recording_path == "" or recording_id == "":
            raise HTTPException(status_code=400, detail="Both recording_path and recording_id is Required")
    except HTTPException as e:
        raise e

    return await fetch_recording_from_bucket(user_role=user_role,recording_id=recording_id,recording_path=recording_path,bucket=bucket,db=db_session)

