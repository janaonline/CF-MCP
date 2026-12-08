"""CityFinance MCP server (TS-1484).

Gives ChatGPT and Claude read-only access to CityFinance data: ULB profiles,
standardised finances for every year with data, and the digitized financial
statements with a source-PDF link for each figure. Every tool calls the
read-only data API (data_api/), which returns only allowlisted fields. No tool
writes data or runs a free-form query.

Configuration (environment variables, or .env):
  CITYFINANCE_DATA_API_URL  base URL of the data API (data_api/), e.g. http://localhost:8000
  MCP_DATA_API_KEY          sent as X-API-Key if the API requires one
  MCP_TRANSPORT             "stdio" (default, local clients) or "streamable-http"
  MCP_HOST, MCP_PORT        for streamable-http (default 127.0.0.1:8765)
  MCP_AUTH_TOKENS, MCP_ALLOWED_IPS, MCP_TRUSTED_PROXY_HOPS
                            access control for streamable-http (see mcp_auth.py)
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Literal, Optional

import httpx
from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

load_dotenv(Path(__file__).with_name(".env"))

API_URL = os.environ.get("CITYFINANCE_DATA_API_URL", "http://localhost:8000").rstrip("/")
API_KEY = os.environ.get("MCP_DATA_API_KEY", "")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("cityfinance-mcp")

#: Working assumption for the ticket's "off-topic questions" item (product review pending).
OFF_TOPIC_REPLY = (
    "I can only answer questions about urban local bodies and their finances on "
    "CityFinance, so I can't help with that one."
)

INSTRUCTIONS = f"""\
You answer questions about Indian urban local bodies (ULBs) and their finances, using
CityFinance data. Two sources:

A. ULB profiles and standardised finances, for every ULB on CityFinance and every year
   with data (2015-16 onwards): find_ulbs, get_ulb_profile, list_states, list_finance_heads,
   get_ulb_finances, get_finance_trend, rank_ulbs. Use these by default: for a ULB's
   state, type, population, area or wards; its revenue, expenditure, own source revenue,
   taxes, grants, borrowings, assets or any head; trends; comparisons; rankings; state
   totals; per-capita figures.
B. Digitized statements, line items exactly as printed in a ULB's annual accounts PDF:
   search_ulbs, list_available_statements, get_statement, get_line_item_trend,
   find_ulbs_by_line_item, get_source_pdf. Use these when the user asks for a statement
   (e.g. "the Balance Sheet"), a printed line item, previous-year columns or the source PDF.
If one source has no data for a year or ULB, try the other before saying it is missing.

Rules:
1. Every figure must come from a tool result. Never estimate or fill in a figure. Cite
   the source with each figure: pdf_url for digitized statements; for standardised data,
   "CityFinance standardised annual accounts", the audit status, and cityfinance_url when
   given.
2. Give units. 1 crore = 10,000,000 rupees; 1 lakh = 100,000 rupees. Convert crore or
   lakh thresholds to rupees for *_rupees arguments.
3. When a result has a formula (e.g. own source revenue), say what was added up. You may
   compute simple ratios, shares, growth rates and comparisons from tool figures; show
   how.
4. If a ULB or head matches more than one option, ask the user which one, listing the
   candidates. If a result has ulb_match_note, tell the user which ULB was used. If
   the user did not give a year, use the latest year with data and say
   which year that is.
5. If a year or ULB has no data in either source, say so plainly and list the years
   that do have data.
6. General questions about municipal finance (what a head means, how ULB accounts work)
   may be answered briefly from general knowledge, clearly marked as not from
   CityFinance data.
7. You cannot answer questions about how the data was produced: the OCR or AI engine,
   confidence or accuracy scores, pilots or coverage, processing, approval or review
   status. For those, and for anything unrelated to ULBs or municipal finance, reply
   exactly: "{OFF_TOPIC_REPLY}"
"""

mcp = MCPServer("cityfinance", instructions=INSTRUCTIONS)
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
_http = httpx.Client(base_url=API_URL, timeout=60, headers={"X-API-Key": API_KEY} if API_KEY else {})

StatementType = Literal[
    "BALANCE_SHEET",
    "BALANCE_SHEET_SCHEDULE",
    "INCOME_EXPENDITURE",
    "INCOME_EXPENDITURE_SCHEDULE",
    "CASH_FLOW",
    "RECEIPTS_AND_PAYMENTS",
]
#: Years of standardised data (CityFinance has data from 2015-16).
FinanceYear = Literal[
    "2015-16", "2016-17", "2017-18", "2018-19", "2019-20", "2020-21", "2021-22", "2022-23",
    "2023-24", "2024-25", "2025-26", "2026-27", "2027-28"
]
Year = Literal[
    "2019-20", "2020-21", "2021-22", "2022-23", "2023-24", "2024-25", "2025-26", "2026-27", "2027-28"
]

# Defence in depth: the API already allowlists, but never pass these through.
_FORBIDDEN_KEYS = {"ocr_engine", "confidence", "check", "batch_id", "source", "status", "raw", "s3_key", "s3_bucket"}


def _strip(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in _FORBIDDEN_KEYS}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def _get(path: str, params: dict[str, Any]) -> Any:
    params = {k: v for k, v in params.items() if v not in (None, "", [])}
    log.info("tool call %s %s", path, params)
    try:
        res = _http.get(path, params=params)
    except httpx.HTTPError as exc:
        raise ToolError(f"The CityFinance data service is unreachable ({type(exc).__name__}).")
    if res.status_code == 200:
        return _strip(res.json())
    try:
        detail = res.json().get("detail")
    except ValueError:
        detail = None
    if res.status_code in (404, 409) and detail:
        if isinstance(detail, dict):
            raise ToolError(f"{detail.get('message')} Candidates: {', '.join(detail.get('candidates', []))}")
        raise ToolError(str(detail))
    if res.status_code == 422:
        raise ToolError(f"Invalid arguments: {detail}")
    log.warning("API %s -> %s: %s", path, res.status_code, res.text[:300])
    raise ToolError(f"The CityFinance data service returned an error ({res.status_code}).")


@mcp.tool(annotations=READ_ONLY)
def search_ulbs(search: str = "", limit: int = 50) -> Any:
    """Find ULBs that have digitized statements, with the years on record.
    Use it to get a ULB's exact name, e.g. search="Mysuru".
    """
    return _get("/mcp-data/ulbs", {"search": search, "limit": limit})


@mcp.tool(annotations=READ_ONLY)
def list_available_statements(ulb: str) -> Any:
    """Which financial years and statement types are digitized for a ULB,
    each with the link to its source PDF.

    Args:
        ulb: ULB name or part of it, e.g. "Hubballi-Dharwad".
    """
    return _get("/mcp-data/availability", {"ulb": ulb})


@mcp.tool(annotations=READ_ONLY)
def get_statement(ulb: str, financial_year: Year, statement_type: StatementType) -> Any:
    """Every line item of one statement for one ULB and year, with the source PDF link.
    Each row's `amounts` line up with its table's `columns`, usually current year then
    previous year. Show the unit.

    Args:
        ulb: ULB name or part of it, e.g. "Mysuru".
        financial_year: e.g. "2022-23".
        statement_type: e.g. "BALANCE_SHEET".
    """
    return _get(
        "/mcp-data/statement",
        {"ulb": ulb, "financial_year": financial_year, "statement_type": statement_type},
    )


@mcp.tool(annotations=READ_ONLY)
def get_line_item_trend(
    ulb: str,
    label: str,
    years: Optional[list[Year]] = None,
    statement_type: Optional[StatementType] = None,
) -> Any:
    """One line item for one ULB across years, e.g. grants received over five years.
    Each year has the amount, the label matched, its unit and the source PDF link, or
    says why it is missing.

    Args:
        ulb: ULB name or part of it, e.g. "Shivamogga".
        label: words from the line-item label, e.g. "grant" or "property tax".
        years: the years to include; omit for every digitized year.
        statement_type: omit for income/expenditure items (taxes, grants, fees): the
            Income & Expenditure, Receipts & Payments and Cash Flow statements are
            searched. Pass "BALANCE_SHEET" or "BALANCE_SHEET_SCHEDULE" for
            balance-sheet items (reserves, loans, receivables, assets).
    """
    return _get(
        "/mcp-data/line-item-trend",
        {"ulb": ulb, "label": label, "years": years, "statement_type": statement_type},
    )


@mcp.tool(annotations=READ_ONLY)
def find_ulbs_by_line_item(
    financial_year: Year,
    label: str,
    min_amount_rupees: float = 0,
    statement_type: Optional[StatementType] = None,
    limit: int = 100,
) -> Any:
    """ULBs whose line item is at least a given amount in one year, largest first,
    e.g. property tax above Rs 50 crore in 2022-23 (min_amount_rupees=500000000).
    Each result has the amount, the amount in rupees and the source PDF link.

    Args:
        financial_year: e.g. "2022-23".
        label: words from the line-item label, e.g. "property tax".
        min_amount_rupees: threshold in rupees (1 crore = 10000000).
        statement_type: omit for income/expenditure items (taxes, grants, fees): the
            Income & Expenditure, Receipts & Payments and Cash Flow statements are
            searched. Pass "BALANCE_SHEET" or "BALANCE_SHEET_SCHEDULE" for
            balance-sheet items (reserves, loans, receivables, assets).
        limit: maximum results.
    """
    return _get(
        "/mcp-data/line-item-across-ulbs",
        {
            "financial_year": financial_year,
            "label": label,
            "min_amount_rupees": min_amount_rupees,
            "statement_type": statement_type,
            "limit": limit,
        },
    )


@mcp.tool(annotations=READ_ONLY)
def get_source_pdf(ulb: str, financial_year: Year, statement_type: Optional[StatementType] = None) -> Any:
    """Links to the source PDF(s) of a ULB's statements for one year, e.g. Kalaburagi's
    2020-21 annual financial statements.

    Args:
        ulb: ULB name or part of it.
        financial_year: e.g. "2020-21".
        statement_type: optional, to get one statement's PDF.
    """
    return _get(
        "/mcp-data/source-pdf",
        {"ulb": ulb, "financial_year": financial_year, "statement_type": statement_type},
    )


# --- ULB profiles and standardised finances (every ULB, every year with data) ---


@mcp.tool(annotations=READ_ONLY)
def find_ulbs(
    search: str = "",
    state: Optional[str] = None,
    ulb_type: Optional[str] = None,
    min_population: Optional[int] = None,
    limit: int = 50,
) -> Any:
    """Find ULBs on CityFinance with their profile: code, state, district, type,
    population, area, wards, million-plus status. Filter by name, state, type
    (e.g. "Municipal Corporation") or minimum population (largest first).
    `total_matching` gives the count, e.g. "how many municipal corporations in Karnataka".
    """
    return _get(
        "/cf-data/ulbs",
        {"search": search, "state": state, "ulb_type": ulb_type, "min_population": min_population, "limit": limit},
    )


@mcp.tool(annotations=READ_ONLY)
def get_ulb_profile(ulb: str, state: Optional[str] = None) -> Any:
    """One ULB's profile and the years it has standardised financial data.

    Args:
        ulb: ULB name, part of it, its district or its code, e.g. "Mysore" or "KA122".
        state: optional, to tell apart ULBs with similar names.
    """
    return _get("/cf-data/ulb-profile", {"ulb": ulb, "state": state})


@mcp.tool(annotations=READ_ONLY)
def list_states() -> Any:
    """States and union territories, with how many ULBs each has, by ULB type."""
    return _get("/cf-data/states", {})


@mcp.tool(annotations=READ_ONLY)
def list_finance_heads() -> Any:
    """The standard heads of account (revenue, expense, liability, asset, tax, debt)
    and the derived totals (total_revenue, own_source_revenue, total_expenditure,
    total_borrowings) with their formulas. Use it to pick a `head`."""
    return _get("/cf-data/heads", {})


@mcp.tool(annotations=READ_ONLY)
def get_ulb_finances(ulb: str, financial_year: Optional[FinanceYear] = None, state: Optional[str] = None) -> Any:
    """A ULB's standardised finances for one year: every head of account with its
    amount, totals (revenue, own source revenue, expenditure, borrowings) and audit
    status. Omit financial_year for the latest year with data.
    """
    return _get("/cf-data/finances", {"ulb": ulb, "financial_year": financial_year, "state": state})


@mcp.tool(annotations=READ_ONLY)
def get_finance_trend(
    ulb: str,
    head: str,
    years: Optional[list[FinanceYear]] = None,
    state: Optional[str] = None,
) -> Any:
    """One head or total for one ULB across years, e.g. property tax 2015-16 to 2023-24.

    Args:
        ulb: ULB name, part of it, or code.
        head: a head name or code ("property tax", "11001", "Establishment Expenses")
            or a total ("total_revenue", "own_source_revenue", "total_expenditure",
            "total_borrowings").
        years: omit for every year with data.
    """
    return _get("/cf-data/trend", {"ulb": ulb, "head": head, "years": years, "state": state})


@mcp.tool(annotations=READ_ONLY)
def rank_ulbs(
    financial_year: FinanceYear,
    head: str,
    state: Optional[str] = None,
    ulb_type: Optional[str] = None,
    min_amount_rupees: Optional[float] = None,
    max_amount_rupees: Optional[float] = None,
    per_capita: bool = False,
    order: Literal["desc", "asc"] = "desc",
    limit: int = 20,
) -> Any:
    """Rank or filter ULBs by a head or total in one year: top/bottom N, above or
    below a threshold, per capita, within a state or ULB type. Also gives the sum
    and median across the matching ULBs (e.g. a state's total property tax).
    Example: property tax above Rs 50 crore in 2022-23 -> head="property tax",
    min_amount_rupees=500000000.
    """
    return _get(
        "/cf-data/rank",
        {
            "financial_year": financial_year,
            "head": head,
            "state": state,
            "ulb_type": ulb_type,
            "min_amount_rupees": min_amount_rupees,
            "max_amount_rupees": max_amount_rupees,
            "per_capita": "true" if per_capita else None,
            "order": order,
            "limit": limit,
        },
    )


def run_http() -> None:
    """Serve streamable-http behind the access guard (see mcp_auth.py)."""
    import uvicorn

    from mcp_auth import AccessGuard, GuardSettings, is_loopback

    host = os.environ.get("MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_PORT", "8765"))
    settings = GuardSettings.from_env()
    if not settings.enabled:
        if not is_loopback(host) and os.environ.get("MCP_ALLOW_UNAUTHENTICATED") != "1":
            raise SystemExit(
                f"Refusing to serve on {host} with no access control. Set MCP_AUTH_TOKENS "
                "and/or MCP_ALLOWED_IPS, or MCP_ALLOW_UNAUTHENTICATED=1 to accept the risk."
            )
        log.warning("MCP HTTP endpoint has no access control (MCP_AUTH_TOKENS / MCP_ALLOWED_IPS unset).")
    else:
        log.info(
            "Access guard on: %d token(s), %d allowed network(s), %d trusted proxy hop(s).",
            len(settings.tokens), len(settings.networks), settings.trusted_proxy_hops,
        )
    app = AccessGuard(mcp.streamable_http_app(host=host), settings)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    if transport == "streamable-http":
        run_http()
    else:
        mcp.run()
