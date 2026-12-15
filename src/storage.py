import os
from collections.abc import Generator

from fastapi import HTTPException, Request
from google.cloud import storage
from google.cloud.storage import Bucket, Client
from google.oauth2 import service_account


def initialize_gcs_bucket(bucket_name: str) -> tuple[Client, Bucket]:
    credentials_file = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if not credentials_file:
        raise RuntimeError(
            "GOOGLE_APPLICATION_CREDENTIALS must point to the service account JSON file"
        )

    credentials = service_account.Credentials.from_service_account_file(
        credentials_file
    )
    client = storage.Client(
        project=credentials.project_id,
        credentials=credentials,
    )
    try:
        bucket = client.get_bucket(bucket_name)
    except Exception:
        client.close()
        raise
    return client, bucket


def get_call_recordings_bucket(request: Request) -> Generator[Bucket, None, None]:
    bucket = getattr(request.app.state, "call_recordings_bucket", None)
    if bucket is None:
        raise HTTPException(
            status_code=503, detail="Call recording storage is not configured"
        )
    yield bucket
