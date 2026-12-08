"""Reads source PDFs from S3. Needs only s3:GetObject on the digitization and
CityFinance buckets (credentials from the usual AWS environment/profile)."""

from __future__ import annotations

from functools import lru_cache
from typing import Iterator, Optional

import boto3

from data_api import config

_CHUNK = 1024 * 1024


@lru_cache(maxsize=1)
def _client():
    return boto3.client("s3", region_name=config.AWS_REGION)


def open_pdf(key: str, bucket: Optional[str]) -> Iterator[bytes]:
    """Stream an object in chunks. A job with no recorded bucket uses S3_BUCKET,
    as in cf-fastapi-v3. Raises botocore errors if it is missing or forbidden."""
    body = _client().get_object(Bucket=bucket or config.S3_BUCKET, Key=key)["Body"]
    return body.iter_chunks(chunk_size=_CHUNK)
