import logging
import mimetypes
import re
from datetime import UTC, datetime, timezone
from math import ceil
from zoneinfo import ZoneInfo
from uuid import uuid4
from fastapi import HTTPException, UploadFile
from google.cloud.storage import Bucket,exceptions
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response
from starlette import status
from src.models.call_recording import CallRecording
from src.models.account import Account
from src.models.user import User
logger = logging.getLogger(__name__)

AUDIO_EXTENSIONS = {
    ".3g2",
    ".3gp",
    ".3gpp",
    ".aac",
    ".ac3",
    ".aif",
    ".aiff",
    ".aifc",
    ".alac",
    ".amr",
    ".ape",
    ".au",
    ".caf",
    ".dss",
    ".dvf",
    ".eac3",
    ".flac",
    ".m4a",
    ".m4b",
    ".m4p",
    ".midi",
    ".mka",
    ".mp3",
    ".mpga",
    ".oga",
    ".ogg",
    ".opus",
    ".ra",
    ".rm",
    ".snd",
    ".tta",
    ".vox",
    ".wav",
    ".wave",
    ".webm",
    ".wma",
    ".wv",
}


def _last_10_digits(phone_number: str) -> str | None:
    digits = re.sub(r"\D", "", phone_number)
    return digits[-10:] if len(digits) >= 10 else None


def _parse_call_created_time(value: str) -> datetime:
    try:
        call_created_time = datetime.fromisoformat(value.strip())
    except ValueError as error:
        raise HTTPException(
            status_code=422,
            detail="created_at must be a valid ISO 8601 datetime",
        ) from error

    if call_created_time.tzinfo is None:
        call_created_time = call_created_time.replace(
            tzinfo=ZoneInfo("Asia/Kolkata")
        )
    return call_created_time.astimezone(UTC)


def _resolve_account_id(db: Session, phone_number: str) -> int | None:

    normalized_account_phone = func.right(
        func.regexp_replace(Account.phone, "[^0-9]", "", "g"), 10
    )
    match = (
        db.query(Account.id)
        .filter(normalized_account_phone == phone_number)
        .order_by(Account.id.asc())
        .first()
    )
    return match[0] if match else None


async def sync_call_recording_controller(*,user_id: int, recording_file: UploadFile | None,to_phone: str,from_phone: str,call_type: str, created_at: str,call_duration: str,service_provider: str,db: Session,bucket: Bucket,
):
    if recording_file is None or not recording_file.filename:
        raise HTTPException(status_code=400, detail="File not provided")

    filename = recording_file.filename
    extension = user_id
    content_type = (recording_file.content_type or "").lower()
    if extension not in AUDIO_EXTENSIONS and not content_type.startswith("audio/"):
        raise HTTPException(status_code=415, detail="Unsupported audio file type")
    if content_type and not (content_type.startswith("audio/")or content_type == "application/octet-stream"):
        raise HTTPException(status_code=415, detail="Unsupported audio file type")

    required_values = {
        "to_phone": to_phone,
        "from_phone": from_phone,
        "call_type": call_type,
        "created_at": created_at,
        "call_duration": call_duration,
        "service_provider": service_provider,
    }
    if any(not value or not value.strip() for value in required_values.values()):
        raise HTTPException(status_code=422, detail="Call details must not be empty")


    call_created_time = _parse_call_created_time(created_at)

    existing_recording = (db.query(CallRecording.id).filter(CallRecording.user_id == user_id).filter(CallRecording.call_created_time == call_created_time).first())

    if existing_recording:
        return JSONResponse(status_code=400,content={"message": "Call already synced"})

    if _last_10_digits(to_phone) is None or _last_10_digits(from_phone) is None:
        raise HTTPException(status_code=422, detail="Invalid call phone number")

    account_id = _resolve_account_id(db, to_phone)

    recording_file.file.seek(0, 2)
    file_size = recording_file.file.tell()
    recording_file.file.seek(0)

    if file_size == 0:
        raise HTTPException(status_code=400, detail="Recording file is empty")

    blob_name = f"{extension}/{uuid4().hex}"
    blob = bucket.blob(blob_name)
    upload_content_type = (
        content_type
        if content_type.startswith("audio/")
        else mimetypes.guess_type(filename)[0] or "application/octet-stream"
    )
    try:
        await run_in_threadpool(
            blob.upload_from_file,
            recording_file.file,
            rewind=True,
            content_type=upload_content_type,
        )
    except Exception as error:
        logger.exception("Failed to upload call recording to GCS")
        raise HTTPException(
            status_code=502, detail="Failed to upload call recording"
        ) from error

    recording_path = f"gs://{bucket.name}/{blob_name}"
    recording = CallRecording(
        user_id=user_id,
        account_id=account_id,
        recording_path=recording_path,
        from_phone=from_phone.strip(),
        to_phone=to_phone.strip(),
        call_type=call_type.strip(),
        call_created_time=call_created_time,
        call_duration=call_duration.strip(),
        service_provider=service_provider.strip(),
    )

    try:
        db.add(recording)
        db.commit()
        db.refresh(recording)
    except SQLAlchemyError:
        db.rollback()
        try:
            await run_in_threadpool(blob.delete)
        except Exception:
            logger.exception("Failed to clean up uploaded recording after database error")
        logger.exception("Failed to save call recording metadata")
        raise HTTPException(
            status_code=500, detail="Failed to save call recording"
        )

    return JSONResponse(
        status_code=200,
        content={
            "message": "Call recording sync successful"
        },
    )


async def fetch_call_recordings(*,page:int,limit,user_role:str,user_id:str="",account_name:str="",call_type:str="",period_from:str="",period_to="",service_provider:str="",account_id:str="",db:Session):
    try:
        # check for thr user role allow only if the user has permission to access this end point
        if user_role not in ("super_admin", "admin"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden Access")

        filters = []
        controller_response = []

        if account_name:
            #get the account_names
            account_id_list = db.query(Account.id).filter(Account.account_name.ilike(f"%{account_name}%")).limit(10).all()
            parsed_account_id = []
            for matched_row in account_id_list:
                parsed_account_id.append(matched_row[0])
            filters.append(Account.id.in_(list(parsed_account_id)))
        if account_id:
            filters.append(CallRecording.account_id == int(account_id))
        if user_id:
            filters.append(CallRecording.user_id == int(user_id))
        if call_type:
            filters.append(CallRecording.call_type.ilike(f"%{call_type}%"))
        if period_from:
            period_from = datetime.strptime(period_from,"%d-%m-%Y").astimezone(timezone.utc)
            filters.append(CallRecording.call_created_time >= period_from)
        if period_to:
            period_to = datetime.strptime(period_to,"%d-%m-%Y").astimezone(timezone.utc)
            filters.append(CallRecording.call_created_time <= period_to)
        if service_provider:
            filters.append(CallRecording.service_provider.ilike(f"%{service_provider}%"))

        offset = (page - 1) * limit  #setting the offset and the limit
        page_limit = page*limit
        response = (
            db.query(CallRecording, Account.account_name)
            .outerjoin(Account, CallRecording.account_id == Account.id)
            .filter(*filters)
            .order_by(CallRecording.call_created_time.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        for recording, account_name in response:
            recordings_dict = {}
            for key, value in vars(recording).items():
                if key.startswith("_sa_instance_state"):
                    continue
                if isinstance(value,datetime):
                    value = value.isoformat()
                if isinstance(value,int):
                    value = str(value)
                recordings_dict[key] = value

            recordings_dict["account_name"] = account_name
            controller_response.append(recordings_dict)


        #setting pagination information for the search query
        print(filters)
        total_recordings = db.query(CallRecording).filter(*filters).outerjoin(Account,CallRecording.account_id==Account.id).count()
        total_pages = ceil(total_recordings / limit) if limit else 0
        return JSONResponse(status_code=status.HTTP_200_OK, content={"data":controller_response,"page_info":{"total_call_recordings":total_recordings,"total_pages":total_pages,"current_page":page}})
    except SQLAlchemyError:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to fetch call recordings")
    except Exception as error:
        print("This is the exception",error)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to fetch call recordings")



async def fetch_recording_from_bucket(user_role,bucket:Bucket,db:Session,recording_id:str,recording_path:str):
    try:
        if user_role not in ("super_admin", "admin"):
            raise HTTPException(status_code=403, detail="Forbidden Access")

        #check if the recording_path belong to the recording_id to mitigate the id tampering

        recording = db.query(CallRecording.id,CallRecording.recording_path).filter(CallRecording.id==int(recording_id)).first()

        db_recording_id = recording[0]
        db_recording_path = recording[1]



        if db_recording_id is None:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Request Cannot be processed")

        if  db_recording_path != recording_path:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Request Cannot pe processed")


        formated_recording_path = recording_path.removeprefix("gs://sail-call-recordings/")

        blob = bucket.blob(formated_recording_path)

        is_blob_exist = await run_in_threadpool(blob.exists)

        if is_blob_exist:

            content = await run_in_threadpool(blob.download_as_bytes)

            return Response(content=content, status_code=status.HTTP_200_OK,media_type=blob.content_type)

        return Response(content=None,status_code=status.HTTP_204_NO_CONTENT,media_type=blob.content_type)
    except HTTPException as error:
        raise error

    except SQLAlchemyError:
        logger.error("database error",exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to fetch call recordings")

    except Exception as error:
        logger.error("Gcp bucket error",exc_info = error)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to fetch call recordings")

















