"""Read-only API behind the CityFinance MCP server (TS-1484).

Serves the digitized financial statements that cf-fastapi-v3 writes to
``afs-digitization-tables`` to the MCP server, which ChatGPT and Claude call.
It runs as its own service, with a read-only Mongo user and S3 read access, so
cf-fastapi-v3 itself is not changed. Rules from the ticket:

* GET only. No endpoint writes, and none takes a free-form query.
* Every response is built from an allowlist (see ``service.py``): the OCR
  engine, OCR confidence, arithmetic-check results, pilot/batch data and job
  status are never returned.
* Every figure carries ``pdf_url``, a link to its source PDF.

If ``MCP_DATA_API_KEY`` is set, data endpoints need it in the ``X-API-Key``
header. The PDF link stays open so a user can click it; it only serves the
source PDF of a completed job, addressed by its unguessable job ID.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import secrets
from collections import defaultdict
from typing import Any, Dict, List, Optional

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from data_api import config, s3
from data_api.repository import McpDataRepository, make_mcp_data_repository
from data_api.service import (
    STATEMENT_TYPES,
    best_figure,
    latest_job_per_statement,
    pick_exact_or_only,
    shape_table,
)

#: Statements searched by default when a figure is asked for by name. Income
#: items (taxes, grants, fees) live here; the Balance Sheet has look-alike labels
#: ("Receivables for Property Taxes") that are not what was collected.
FLOW_STATEMENTS = (
    "INCOME_EXPENDITURE",
    "INCOME_EXPENDITURE_SCHEDULE",
    "RECEIPTS_AND_PAYMENTS",
    "CASH_FLOW",
)

logger = logging.getLogger(__name__)

StatementType = enum.Enum("StatementType", {s: s for s in STATEMENT_TYPES}, type=str)
# Same years cf-fastapi-v3 accepts (app.models.models.YearEnum).
YearEnum = enum.Enum(
    "YearEnum",
    {f"FY_{y}_{(y + 1) % 100:02d}": f"{y}-{(y + 1) % 100:02d}" for y in range(2019, 2028)},
    type=str,
)

_API_KEY = config.MCP_DATA_API_KEY
# When set, PDFs that came from the CityFinance bucket link to CityFinance
# itself (base + S3 key) instead of this API.
_CF_PDF_BASE_URL = config.CITYFINANCE_PDF_BASE_URL
CF_BUCKET = config.S3_BUCKET_CF


async def _require_api_key(x_api_key: Optional[str] = Header(default=None)) -> None:
    if _API_KEY and not secrets.compare_digest(x_api_key or "", _API_KEY):
        raise HTTPException(status_code=401, detail="Missing or wrong X-API-Key.")


async def _log_request(request: Request) -> None:
    logger.info("mcp-data %s %s", request.url.path, dict(request.query_params))


router = APIRouter(prefix="/mcp-data", tags=["MCP data (read-only)"])
_data = [Depends(_require_api_key), Depends(_log_request)]


def _repo() -> McpDataRepository:
    return make_mcp_data_repository()


def _pdf_url(request: Request, job_id: str, job: Dict[str, Any]) -> str:
    if _CF_PDF_BASE_URL and CF_BUCKET and job.get("s3_bucket") == CF_BUCKET and job.get("s3_key"):
        return f"{_CF_PDF_BASE_URL}/{job['s3_key'].lstrip('/')}"
    return str(request.url_for("mcp_data_source_pdf", job_id=job_id))


async def _resolve_ulb(repo: McpDataRepository, ulb: str) -> str:
    names = [d["ulb_name"] for d in await repo.ulb_names(search=ulb, limit=50)]
    name, candidates = pick_exact_or_only(ulb, names)
    if name:
        return name
    if not candidates:
        raise HTTPException(
            status_code=404, detail=f"No digitized statements for a ULB matching {ulb!r}."
        )
    raise HTTPException(
        status_code=409,
        detail={
            "message": f"{ulb!r} matches more than one ULB. Ask which one.",
            "candidates": candidates,
        },
    )


async def _current_tables(repo: McpDataRepository, **query: Any):
    """Tables of the newest completed job per (ULB, year, statement), plus that job map."""
    tables = await repo.tables(**query)
    jobs = await repo.completed_jobs(t.get("job_id") for t in tables)
    return latest_job_per_statement(tables, jobs), jobs


def _filter_for_line_item(tables: List[Dict[str, Any]], statement_type) -> List[Dict[str, Any]]:
    """The given statement type, or by default the income and cash statements."""
    wanted = (statement_type.value,) if statement_type else FLOW_STATEMENTS
    return [t for t in tables if t["statement_type"] in wanted]


def _with_pdf(
    request: Request, figure: Dict[str, Any], jobs: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    job_id = figure.pop("job_id")
    return {**figure, "pdf_url": _pdf_url(request, job_id, jobs[job_id])}


@router.get("/ulbs", dependencies=_data, summary="Digitized ULBs and their years")
async def list_ulbs(
    search: str = Query(default="", max_length=100, description="Part of a ULB name"),
    limit: int = Query(default=50, ge=1, le=200),
    repo: McpDataRepository = Depends(_repo),
) -> Dict[str, Any]:
    ulbs = await repo.ulb_names(search=search, limit=limit)
    return {"count": len(ulbs), "ulbs": ulbs}


@router.get(
    "/availability", dependencies=_data, summary="Years and statements digitized for one ULB"
)
async def availability(
    request: Request,
    ulb: str = Query(..., min_length=2, max_length=100),
    repo: McpDataRepository = Depends(_repo),
) -> Dict[str, Any]:
    name = await _resolve_ulb(repo, ulb)
    tables, jobs = await _current_tables(repo, ulb_name=name, with_rows=False)
    by_year: Dict[str, Dict[str, str]] = defaultdict(dict)
    for t in tables:
        by_year[t["financial_year"]][t["statement_type"]] = _pdf_url(
            request, t["job_id"], jobs[t["job_id"]]
        )
    return {
        "ulb_name": name,
        "years": [
            {
                "financial_year": year,
                "statements": [
                    {"statement_type": s, "pdf_url": url}
                    for s, url in sorted(by_year[year].items())
                ],
            }
            for year in sorted(by_year)
        ],
    }


@router.get("/statement", dependencies=_data, summary="All line items of one statement")
async def statement(
    request: Request,
    ulb: str = Query(..., min_length=2, max_length=100),
    financial_year: YearEnum = Query(...),
    statement_type: StatementType = Query(...),
    repo: McpDataRepository = Depends(_repo),
) -> Dict[str, Any]:
    name = await _resolve_ulb(repo, ulb)
    tables, jobs = await _current_tables(
        repo, ulb_name=name, financial_years=[financial_year.value]
    )
    tables = sorted(
        (t for t in tables if t["statement_type"] == statement_type.value),
        key=lambda t: (t.get("page_number") or 0, t.get("table_index") or 0),
    )
    if not tables:
        raise HTTPException(
            status_code=404,
            detail=f"No digitized {statement_type.value} for {name} in {financial_year.value}.",
        )
    job_id = tables[0]["job_id"]
    return {
        "ulb_name": name,
        "financial_year": financial_year.value,
        "statement_type": statement_type.value,
        "pdf_url": _pdf_url(request, job_id, jobs[job_id]),
        "note": "Each row's amounts line up with its table's columns (usually current year, then previous year).",
        "tables": [shape_table(t) for t in tables],
    }


@router.get(
    "/line-item-trend", dependencies=_data, summary="One line item for one ULB across years"
)
async def line_item_trend(
    request: Request,
    ulb: str = Query(..., min_length=2, max_length=100),
    label: str = Query(
        ..., min_length=2, max_length=100, description="Words in the line-item label, e.g. 'grant'"
    ),
    years: Optional[List[YearEnum]] = Query(
        default=None, description="Omit for every digitized year"
    ),
    statement_type: Optional[StatementType] = Query(default=None),
    repo: McpDataRepository = Depends(_repo),
) -> Dict[str, Any]:
    name = await _resolve_ulb(repo, ulb)
    year_values = [y.value for y in years] if years else None
    tables, jobs = await _current_tables(repo, ulb_name=name, financial_years=year_values)
    digitized_years = {t["financial_year"] for t in tables if t.get("financial_year")}
    by_year: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in _filter_for_line_item(tables, statement_type):
        by_year[t["financial_year"]].append(t)
    searched = (
        statement_type.value if statement_type else "income & expenditure and cash statements"
    )
    trend = []
    for year in sorted(year_values or digitized_years):
        figure = best_figure(by_year.get(year, []), label)
        if figure:
            trend.append({"financial_year": year, **_with_pdf(request, figure, jobs)})
        elif year in digitized_years:
            trend.append({"financial_year": year, "missing": f"no matching line item in {searched}"})
        else:
            trend.append({"financial_year": year, "missing": "not digitized"})
    return {"ulb_name": name, "label_searched": label, "trend": trend}


@router.get(
    "/line-item-across-ulbs", dependencies=_data, summary="ULBs whose line item meets a threshold"
)
async def line_item_across_ulbs(
    request: Request,
    financial_year: YearEnum = Query(...),
    label: str = Query(..., min_length=2, max_length=100, description="e.g. 'property tax'"),
    min_amount_rupees: float = Query(default=0, ge=0, description="e.g. 500000000 for Rs 50 crore"),
    statement_type: Optional[StatementType] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    repo: McpDataRepository = Depends(_repo),
) -> Dict[str, Any]:
    tables, jobs = await _current_tables(
        repo, financial_years=[financial_year.value], label_contains=label
    )
    tables = _filter_for_line_item(tables, statement_type)
    by_ulb: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in tables:
        by_ulb[t["ulb_name"]].append(t)
    results = []
    for ulb_name, ulb_tables in by_ulb.items():
        figure = best_figure(ulb_tables, label)
        if figure and figure["amount_in_rupees"] >= min_amount_rupees:
            results.append({"ulb_name": ulb_name, **_with_pdf(request, figure, jobs)})
    results.sort(key=lambda r: r["amount_in_rupees"], reverse=True)
    return {
        "financial_year": financial_year.value,
        "label_searched": label,
        "min_amount_rupees": min_amount_rupees,
        "ulbs_checked": len(by_ulb),
        "count": len(results[:limit]),
        "results": results[:limit],
    }


@router.get("/source-pdf", dependencies=_data, summary="Links to a ULB's source PDFs")
async def source_pdf(
    request: Request,
    ulb: str = Query(..., min_length=2, max_length=100),
    financial_year: YearEnum = Query(...),
    statement_type: Optional[StatementType] = Query(default=None),
    repo: McpDataRepository = Depends(_repo),
) -> Dict[str, Any]:
    name = await _resolve_ulb(repo, ulb)
    tables, jobs = await _current_tables(
        repo, ulb_name=name, financial_years=[financial_year.value], with_rows=False
    )
    if statement_type:
        tables = [t for t in tables if t["statement_type"] == statement_type.value]
    by_job: Dict[str, set] = defaultdict(set)
    for t in tables:
        by_job[t["job_id"]].add(t["statement_type"])
    if not by_job:
        raise HTTPException(
            status_code=404, detail=f"No digitized statements for {name} in {financial_year.value}."
        )
    return {
        "ulb_name": name,
        "financial_year": financial_year.value,
        "pdfs": [
            {"pdf_url": _pdf_url(request, job_id, jobs[job_id]), "statements": sorted(types)}
            for job_id, types in by_job.items()
        ],
    }


@router.get(
    "/pdf/{job_id}",
    name="mcp_data_source_pdf",
    summary="Open a source PDF (link target for pdf_url)",
    response_class=StreamingResponse,
)
async def open_source_pdf(
    job_id: str, repo: McpDataRepository = Depends(_repo)
) -> StreamingResponse:
    job = (await repo.completed_jobs([job_id])).get(job_id)
    if not job or not job.get("s3_key"):
        raise HTTPException(status_code=404, detail="PDF not found.")
    try:
        chunks = await asyncio.to_thread(s3.open_pdf, job["s3_key"], job.get("s3_bucket"))
    except (BotoCoreError, ClientError) as exc:
        logger.error("S3 read failed for job %s: %s", job_id, exc)
        raise HTTPException(status_code=502, detail="Could not fetch the PDF.")
    return StreamingResponse(
        chunks,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{job_id}.pdf"'},
    )
