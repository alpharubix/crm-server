from collections.abc import Generator

from fastapi import HTTPException, Request
from google.cloud import storage
from google.cloud.storage import Bucket, Client


def initialize_gcs_bucket(bucket_name: str) -> tuple[Client, Bucket]:
    client = storage.Client()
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
