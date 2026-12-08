"""Settings for the read-only data API. Read from the environment or .env."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

# Use a Mongo user that has only the `read` role on MONGO_DB.
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = os.getenv("MONGO_DB", "cf_digitization")
# secondaryPreferred keeps reads off the primary that the digitization pipeline writes to.
MONGO_READ_PREFERENCE = os.getenv("MONGO_READ_PREFERENCE", "secondaryPreferred")

# Same collection names (and env overrides) as cf-fastapi-v3.
TABLES_COLLECTION = os.getenv("AFS_DIGITIZATION_TABLES_COLLECTION_NAME", "afs-digitization-tables")
JOBS_COLLECTION = os.getenv("AFS_DIGITIZATION_JOB_COLLECTION_NAME", "afs-digitization-jobs")

AWS_REGION = os.getenv("AWS_REGION", "ap-south-1")
# Default bucket for a job's PDF when the job records no bucket (as in cf-fastapi-v3).
S3_BUCKET = os.getenv("S3_BUCKET", "")
# CityFinance bucket; PDFs from here can link to CityFinance itself.
S3_BUCKET_CF = os.getenv("S3_BUCKET_CF", "")
CITYFINANCE_PDF_BASE_URL = os.getenv("CITYFINANCE_PDF_BASE_URL", "").rstrip("/")

MCP_DATA_API_KEY = os.getenv("MCP_DATA_API_KEY", "")

# Main CityFinance database: ULB profiles (ulbs, states, ulbtypes) and the
# standardised financial data (lineitems, ulbledgers). Read-only user again.
CF_MONGO_URI = os.getenv("CF_MONGO_URI", "") or MONGO_URI
CF_MONGO_DB = os.getenv("CF_MONGO_DB", "cityfinance")
# Link to a ULB's page on CityFinance, e.g. https://cityfinance.in/<path>/{slug}.
# Placeholders: {slug}, {code}, {ulb_id}. Empty: no link.
CITYFINANCE_ULB_PAGE_URL = os.getenv("CITYFINANCE_ULB_PAGE_URL", "")
