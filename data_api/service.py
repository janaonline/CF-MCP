"""Pure logic for the MCP data API (TS-1484): no Mongo, no HTTP.

The MCP server gives ChatGPT and Claude read-only access to the digitized
financial statements. Everything it returns passes through the shapers here,
which copy only an allowlist of fields. Internal fields (OCR engine, OCR
confidence, arithmetic-check results, batch/source, job status) never leave
this module because nothing copies them.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

#: Statement types the MCP exposes. AUDITOR_REPORT, UNKNOWN and
#: MULTIPLE_DOCUMENTS carry no line items, so they are not exposed.
STATEMENT_TYPES: Tuple[str, ...] = (
    "BALANCE_SHEET",
    "BALANCE_SHEET_SCHEDULE",
    "INCOME_EXPENDITURE",
    "INCOME_EXPENDITURE_SCHEDULE",
    "CASH_FLOW",
    "RECEIPTS_AND_PAYMENTS",
)

#: Mongo projection for table docs: only what the shapers read.
TABLE_PROJECTION: Dict[str, int] = {
    "_id": 0,
    "job_id": 1,
    "ulb_name": 1,
    "financial_year": 1,
    "doc_type": 1,
    "detected_doc_type": 1,
    "table_index": 1,
    "page_number": 1,
    "title": 1,
    "unit": 1,
    "columns": 1,
    "rows.code": 1,
    "rows.label": 1,
    "rows.schedule": 1,
    "rows.is_total": 1,
    "rows.v": 1,
}

#: Same, without the rows (for availability listings).
TABLE_SUMMARY_PROJECTION: Dict[str, int] = {
    k: v for k, v in TABLE_PROJECTION.items() if not k.startswith("rows.")
}

# Order matters: "lakh" must not be read as plain rupees, etc.
_UNIT_MULTIPLIERS: Tuple[Tuple[re.Pattern, float], ...] = (
    (re.compile(r"crore", re.IGNORECASE), 1e7),
    (re.compile(r"million", re.IGNORECASE), 1e6),
    (re.compile(r"lakh|lac\b", re.IGNORECASE), 1e5),
    (re.compile(r"thousand|'000|\b000s?\b", re.IGNORECASE), 1e3),
)
_SPACES = re.compile(r"\s+")


def statement_type_of(table: Dict[str, Any]) -> Optional[str]:
    """The statement type of a table: the type detected for its page, else
    the type the job was submitted with. None if it is not an exposed type."""
    for value in (table.get("detected_doc_type"), table.get("doc_type")):
        if value and str(value).upper() in STATEMENT_TYPES:
            return str(value).upper()
    return None


def is_schedule(statement_type: Optional[str]) -> bool:
    return bool(statement_type and statement_type.endswith("_SCHEDULE"))


def unit_multiplier(unit: Optional[str]) -> float:
    """Rupees per printed unit, read from the caption above the table
    ("Rs. in lakhs" -> 100000). No caption means rupees."""
    for pattern, factor in _UNIT_MULTIPLIERS:
        if unit and pattern.search(unit):
            return factor
    return 1.0


def contains_pattern(text: str) -> str:
    """A Mongo/regex pattern matching ``text`` literally anywhere."""
    return re.escape(_SPACES.sub(" ", text.strip()))


def _norm(text: Optional[str]) -> str:
    return _SPACES.sub(" ", (text or "").strip()).lower()


def pick_exact_or_only(query: str, names: Iterable[str]) -> Tuple[Optional[str], List[str]]:
    """Resolve a ULB search to one name.

    Returns (name, candidates): name is set when exactly one candidate matches
    or one matches the query exactly (ignoring case and spacing).
    """
    candidates = sorted({n for n in names if n})
    exact = [n for n in candidates if _norm(n) == _norm(query)]
    if len(exact) == 1:
        return exact[0], candidates
    if len(candidates) == 1:
        return candidates[0], candidates
    return None, candidates


def latest_job_per_statement(
    tables: Iterable[Dict[str, Any]],
    completed_jobs: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Keep, for each (ULB, year, statement type), only the tables of the
    newest completed job. A ULB may have been digitized more than once; the
    newest completed run is the one we serve.

    Each returned table gets a ``statement_type`` key.
    """
    newest: Dict[Tuple[str, str, str], Tuple[datetime, str]] = {}
    typed: List[Tuple[Tuple[str, str, str], Dict[str, Any]]] = []
    for table in tables:
        job = completed_jobs.get(table.get("job_id"))
        stype = statement_type_of(table)
        if job is None or stype is None:
            continue
        key = (table.get("ulb_name") or "", table.get("financial_year") or "", stype)
        created = job.get("created_at") or datetime.min
        if key not in newest or (created, table["job_id"]) > newest[key]:
            newest[key] = (created, table["job_id"])
        typed.append((key, {**table, "statement_type": stype}))
    return [t for key, t in typed if t["job_id"] == newest[key][1]]


def shape_rows(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "code": r.get("code") or "",
            "label": r.get("label") or "",
            "schedule": r.get("schedule") or "",
            "is_total": bool(r.get("is_total")),
            "amounts": list(r.get("v") or []),
        }
        for r in rows
    ]


def shape_table(table: Dict[str, Any], *, with_rows: bool = True) -> Dict[str, Any]:
    """Allowlisted view of one table. ``amounts`` in each row line up with
    ``columns`` (usually current year, then previous year)."""
    shaped = {
        "title": table.get("title"),
        "page_number": table.get("page_number"),
        "unit": table.get("unit") or "Rupees (no unit caption found)",
        "columns": list(table.get("columns") or []),
    }
    if with_rows:
        shaped["rows"] = shape_rows(table.get("rows") or [])
    return shaped


#: Where to look first for a line item asked about by name. Income items (taxes,
#: grants, fees) are flows, so Income & Expenditure comes before the Balance
#: Sheet, whose similar labels are receivables or liabilities.
_STATEMENT_PREFERENCE: Dict[str, int] = {
    "INCOME_EXPENDITURE": 0,
    "INCOME_EXPENDITURE_SCHEDULE": 1,
    "RECEIPTS_AND_PAYMENTS": 2,
    "CASH_FLOW": 3,
    "BALANCE_SHEET": 4,
    "BALANCE_SHEET_SCHEDULE": 5,
}


def primary_column(columns: List[str], amounts: List[Any], financial_year: Optional[str]) -> int:
    """Index of the amount to report for a row.

    Statements may split amounts by fund ("General Fund | Capital Fund | Total")
    or by year ("31.03.2022 | 31.03.2021"). Prefer a Total column, then a
    "current" column, then the column naming the statement's year-end, then
    the first column. Columns with no amount are skipped.
    """
    usable = [i for i, a in enumerate(amounts) if a is not None]
    if not usable:
        return -1
    heads = {i: _norm(columns[i]) if i < len(columns) else "" for i in usable}
    year_end = ""
    if financial_year and re.fullmatch(r"\d{4}-\d{2}", financial_year):
        year_end = str(int(financial_year[:4]) + 1)
    totals = [i for i in usable if "total" in heads[i]]
    if totals:
        return totals[-1]  # the grand total is the last Total column
    for i in usable:
        if "current" in heads[i]:
            return i
    if year_end:
        for i in usable:
            if year_end in heads[i] or financial_year in heads[i]:
                return i
    return usable[0]


def best_figure(tables: Iterable[Dict[str, Any]], label_query: str) -> Optional[Dict[str, Any]]:
    """Find the line item whose label contains ``label_query``.

    Prefers Income & Expenditure over the Balance Sheet (see
    ``_STATEMENT_PREFERENCE``), then the shortest matching label (closest to
    what was asked), then rows that are totals. The amount comes from
    ``primary_column``.
    """
    query = _norm(label_query)
    if not query:
        return None
    candidates = []
    for table in tables:
        stype = table.get("statement_type") or statement_type_of(table)
        columns = list(table.get("columns") or [])
        for row in table.get("rows") or []:
            label = row.get("label") or ""
            amounts = list(row.get("v") or [])
            if query not in _norm(label):
                continue
            col = primary_column(columns, amounts, table.get("financial_year"))
            if col < 0:
                continue
            rank = (
                _STATEMENT_PREFERENCE.get(stype, 9),
                len(_norm(label)),
                not row.get("is_total"),
            )
            candidates.append((rank, table, stype, row, columns, amounts, col))
    if not candidates:
        return None
    _, table, stype, row, columns, amounts, col = min(candidates, key=lambda c: c[0])
    factor = unit_multiplier(table.get("unit"))
    return {
        "statement_type": stype,
        "label": row.get("label") or "",
        "code": row.get("code") or "",
        "unit": table.get("unit") or "Rupees (no unit caption found)",
        "column": columns[col] if col < len(columns) else f"column {col + 1}",
        "amount": amounts[col],
        "amount_in_rupees": amounts[col] * factor,
        "amounts_by_column": [
            {"column": columns[i] if i < len(columns) else f"column {i + 1}", "amount": a}
            for i, a in enumerate(amounts)
        ],
        "page_number": table.get("page_number"),
        "job_id": table.get("job_id"),
    }
