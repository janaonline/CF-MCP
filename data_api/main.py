"""Read-only data API for the CityFinance MCP server.

Run:  uvicorn data_api.main:app --host 127.0.0.1 --port 8000
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from data_api import repository
from data_api.cf_router import router as cf_router
from data_api.router import router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


@asynccontextmanager
async def lifespan(_: FastAPI):
    repository.connect()
    try:
        yield
    finally:
        repository.disconnect()


# DATA_API_DOCS=0 hides /docs, /redoc and /openapi.json (recommended in production).
_docs = os.getenv("DATA_API_DOCS", "1") != "0"
app = FastAPI(
    title="CityFinance MCP data API (read-only)",
    lifespan=lifespan,
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
)
app.include_router(router)
app.include_router(cf_router)


@app.get("/health", include_in_schema=False)
async def health() -> dict:
    return {"ok": True}
