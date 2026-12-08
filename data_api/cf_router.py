"""Read-only API for ULB profiles and CityFinance's standardised financial data.

Covers every year with standardised data (2015-16 onwards) and every ULB on
CityFinance, while ``/mcp-data`` covers only the digitized statements. Same
rules: GET only, no free-form queries, allowlisted fields only.

Amounts are in rupees; each also comes as ``amount_crore``.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from data_api import config
from data_api.cf_service import (
    DERIVED_METRICS,
    HeadResolution,
    head_total,
    name_searches,
    norm,
    pick_ulb,
    resolve_head,
    rupees,
    shape_heads,
    shape_ulb,
    summary_totals,
    valid_year,
)
from data_api.repository import CityFinanceRepository, make_cityfinance_repository
from data_api.router import _data

router = APIRouter(prefix="/cf-data", tags=["ULB profiles and standardised finances (read-only)"])

YEAR_PATTERN = r"^\d{4}-\d{2}$"
DATA_SOURCE = "CityFinance standardised annual accounts"


def _repo() -> CityFinanceRepository:
    return make_cityfinance_repository()


def _page_url(ulb: Dict[str, Any]) -> Optional[str]:
    template = config.CITYFINANCE_ULB_PAGE_URL
    if not template:
        return None
    return template.format(slug=ulb.get("slug") or "", code=ulb.get("code") or "", ulb_id=str(ulb["_id"]))


def _check_years(years: Optional[List[str]]) -> None:
    for y in years or []:
        if not valid_year(y):
            raise HTTPException(status_code=422, detail=f"{y!r} is not a financial year like 2022-23.")


async def _lookups(repo: CityFinanceRepository):
    states = await repo.states()
    types = await repo.ulb_types()
    return states, types


def _match_ids(names: Dict[Any, str], query: Optional[str], what: str) -> Optional[List[Any]]:
    if not query:
        return None
    q = norm(query)
    exact = [k for k, v in names.items() if norm(v) == q]
    ids = exact or [k for k, v in names.items() if q in norm(v)]
    if not ids:
        raise HTTPException(
            status_code=404,
            detail=f"No {what} matching {query!r}. Options: {', '.join(sorted(names.values()))}",
        )
    return ids


async def _resolve_ulb(
    repo: CityFinanceRepository, ulb: str, state: Optional[str], states: Dict[Any, str], types: Dict[Any, str]
) -> Dict[str, Any]:
    """The ULB a name refers to. Adds ``_match_note`` when the pick was not exact."""
    state_ids = _match_ids(states, state, "state") or list(states)
    found: Dict[Any, Dict[str, Any]] = {}
    for field in ("code", "name", "district"):
        for term in ([ulb] if field == "code" else name_searches(ulb)):
            for u in await repo.find_ulbs(search=term, field=field, state_ids=state_ids, limit=50):
                found.setdefault(u["_id"], u)
        if found:
            break
    ulbs = sorted(found.values(), key=lambda u: -(u.get("population") or 0) if isinstance(u.get("population"), (int, float)) else 0)
    chosen, candidates, note = pick_ulb(ulb, ulbs, lambda u: types.get(u.get("ulbType")) or u.get("natureOfUlb") or "")
    if chosen:
        return {**chosen, "_match_note": note} if note else chosen
    if not candidates:
        raise HTTPException(status_code=404, detail=f"No ULB on CityFinance matches {ulb!r}.")
    raise HTTPException(
        status_code=409,
        detail={
            "message": f"{ulb!r} matches more than one ULB. Ask which one (or pass state).",
            "candidates": [
                f"{u['name']} ({states.get(u.get('state'), '?')}, {types.get(u.get('ulbType')) or u.get('natureOfUlb') or 'ULB'}"
                f"{', pop ' + format(u['population'], ',') if isinstance(u.get('population'), int) else ''})"
                for u in candidates
            ],
        },
    )


async def _resolve_head(repo: CityFinanceRepository, head: str):
    items = await repo.line_items()
    resolution, options = resolve_head(head, items)
    if resolution:
        return resolution, items
    if not options:
        raise HTTPException(
            status_code=404,
            detail=f"No standard head matches {head!r}. Call list_finance_heads for the list.",
        )
    raise HTTPException(
        status_code=409,
        detail={"message": f"{head!r} matches more than one head. Pick one by code.", "candidates": options},
    )


def _note(u: Dict[str, Any]) -> Dict[str, Any]:
    return {"ulb_match_note": u["_match_note"]} if u.get("_match_note") else {}


def _ids_for_codes(items: List[Dict[str, Any]], codes) -> List[Any]:
    return [li["_id"] for li in items if str(li["code"]) in codes]


@router.get("/heads", dependencies=_data, summary="Standard heads of account and derived totals")
async def heads(repo: CityFinanceRepository = Depends(_repo)) -> Dict[str, Any]:
    items = await repo.line_items()
    names = {str(li["code"]): li["name"] for li in items}
    return {
        "heads": sorted(
            (
                {"code": str(li["code"]), "name": li["name"], "group": li.get("headOfAccount")}
                for li in items
                if li.get("headOfAccount") != "Other"
            ),
            key=lambda h: (h["code"][:3], len(h["code"]), h["code"]),
        ),
        "derived_metrics": [
            {"metric": k, **HeadResolution(k, m["name"], tuple(m["codes"]), True).describe(names)}
            for k, m in DERIVED_METRICS.items()
        ],
        "note": "5-digit codes are parts of the 3-digit head they start with (11001 Property Tax is part of 110).",
    }


@router.get("/states", dependencies=_data, summary="States and how many ULBs each has")
async def states_list(repo: CityFinanceRepository = Depends(_repo)) -> Dict[str, Any]:
    states, types = await _lookups(repo)
    ulbs = await repo.find_ulbs(state_ids=list(states), limit=10000)
    counts: Dict[Any, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for u in ulbs:
        counts[u.get("state")][types.get(u.get("ulbType")) or "Other"] += 1
    return {
        "total_ulbs": len(ulbs),
        "states": sorted(
            (
                {"state": name, "ulbs": sum(counts[sid].values()), "by_type": dict(counts[sid])}
                for sid, name in states.items()
            ),
            key=lambda s: s["state"],
        ),
    }


@router.get("/ulbs", dependencies=_data, summary="Find ULBs and their profiles")
async def ulbs(
    search: str = Query(default="", max_length=100, description="Part of the ULB name, or its code"),
    state: Optional[str] = Query(default=None, max_length=60),
    ulb_type: Optional[str] = Query(default=None, max_length=60, description="e.g. Municipal Corporation"),
    min_population: Optional[int] = Query(default=None, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
    repo: CityFinanceRepository = Depends(_repo),
) -> Dict[str, Any]:
    states, types = await _lookups(repo)
    state_ids = _match_ids(states, state, "state") or list(states)
    type_ids = _match_ids(types, ulb_type, "ULB type")
    found = await repo.find_ulbs(search=search, state_ids=state_ids, type_ids=type_ids, limit=10000)
    if not found and search:
        found = await repo.find_ulbs(search=search, field="code", state_ids=state_ids, type_ids=type_ids)
    if min_population is not None:
        found = [u for u in found if isinstance(u.get("population"), (int, float)) and u["population"] >= min_population]
        found.sort(key=lambda u: u["population"], reverse=True)
    return {
        "total_matching": len(found),
        "count": min(len(found), limit),
        "ulbs": [shape_ulb(u, states, types, page_url=_page_url(u)) for u in found[:limit]],
    }


@router.get("/ulb-profile", dependencies=_data, summary="One ULB's profile and its years of financial data")
async def ulb_profile(
    ulb: str = Query(..., min_length=2, max_length=100),
    state: Optional[str] = Query(default=None, max_length=60),
    repo: CityFinanceRepository = Depends(_repo),
) -> Dict[str, Any]:
    states, types = await _lookups(repo)
    u = await _resolve_ulb(repo, ulb, state, states, types)
    return {
        **_note(u),
        **shape_ulb(u, states, types, page_url=_page_url(u)),
        "years_with_financial_data": await repo.years_with_data(u["_id"]),
    }


@router.get("/finances", dependencies=_data, summary="All standardised heads of one ULB for one year")
async def finances(
    ulb: str = Query(..., min_length=2, max_length=100),
    financial_year: Optional[str] = Query(default=None, pattern=YEAR_PATTERN, description="Omit for the latest year"),
    state: Optional[str] = Query(default=None, max_length=60),
    repo: CityFinanceRepository = Depends(_repo),
) -> Dict[str, Any]:
    _check_years([financial_year] if financial_year else None)
    states, types = await _lookups(repo)
    u = await _resolve_ulb(repo, ulb, state, states, types)
    available = await repo.years_with_data(u["_id"])
    year = financial_year or (available[-1] if available else None)
    if not year or year not in available:
        raise HTTPException(
            status_code=404,
            detail=f"No standardised financial data for {u['name']} in {year or 'any year'}. "
            f"Years with data: {', '.join(available) or 'none'}.",
        )
    items = await repo.line_items()
    by_id = {li["_id"]: li for li in items}
    names = {str(li["code"]): li["name"] for li in items}
    heads_, amounts, audit = shape_heads(await repo.ledgers(ulb_ids=[u["_id"]], years=[year]), by_id)
    return {
        **_note(u),
        "ulb_name": u["name"],
        "state": states.get(u.get("state")),
        "financial_year": year,
        "audit_status": audit,
        "unit": "Rupees (amount_crore = rupees / 1 crore)",
        "data_source": DATA_SOURCE,
        "cityfinance_url": _page_url(u),
        "years_with_financial_data": available,
        "totals": summary_totals(amounts, names),
        "heads": heads_,
    }


@router.get("/trend", dependencies=_data, summary="One head or total for one ULB across years")
async def trend(
    ulb: str = Query(..., min_length=2, max_length=100),
    head: str = Query(..., min_length=2, max_length=100, description="Head name, code or derived metric"),
    years: Optional[List[str]] = Query(default=None, description="Omit for every year with data"),
    state: Optional[str] = Query(default=None, max_length=60),
    repo: CityFinanceRepository = Depends(_repo),
) -> Dict[str, Any]:
    _check_years(years)
    states, types = await _lookups(repo)
    u = await _resolve_ulb(repo, ulb, state, states, types)
    resolution, items = await _resolve_head(repo, head)
    names = {str(li["code"]): li["name"] for li in items}
    by_id = {li["_id"]: li for li in items}
    available = await repo.years_with_data(u["_id"])
    ledgers = await repo.ledgers(
        ulb_ids=[u["_id"]], years=years, line_item_ids=_ids_for_codes(items, resolution.codes)
    )
    per_year: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"amounts": {}, "audit": None})
    for led in ledgers:
        slot = per_year[led["financialYear"]]
        slot["amounts"][str(by_id[led["lineItem"]]["code"])] = led["amount"]
        slot["audit"] = slot["audit"] or led.get("audit_status")
    rows = []
    for year in sorted(years or available):
        total, missing = head_total(per_year.get(year, {}).get("amounts", {}), resolution)
        if total is None:
            reason = "no standardised data for this year" if year not in available else "head not reported this year"
            rows.append({"financial_year": year, "missing": reason})
            continue
        row = {"financial_year": year, **rupees(total)}
        audit = per_year[year]["audit"]
        row["audit_status"] = "Audited" if norm(audit) == "audited" else ("Unaudited" if audit else None)
        if resolution.derived and missing:
            row["heads_not_reported"] = missing
        rows.append(row)
    return {
        **_note(u),
        "ulb_name": u["name"],
        "state": states.get(u.get("state")),
        **resolution.describe(names),
        "unit": "Rupees",
        "data_source": DATA_SOURCE,
        "cityfinance_url": _page_url(u),
        "trend": rows,
    }


@router.get("/rank", dependencies=_data, summary="Rank or filter ULBs by a head or total in one year")
async def rank(
    financial_year: str = Query(..., pattern=YEAR_PATTERN),
    head: str = Query(..., min_length=2, max_length=100),
    state: Optional[str] = Query(default=None, max_length=60),
    ulb_type: Optional[str] = Query(default=None, max_length=60),
    min_amount_rupees: Optional[float] = Query(default=None),
    max_amount_rupees: Optional[float] = Query(default=None),
    per_capita: bool = Query(default=False, description="Rank by amount per person (needs population)"),
    order: str = Query(default="desc", pattern="^(asc|desc)$"),
    limit: int = Query(default=20, ge=1, le=500),
    repo: CityFinanceRepository = Depends(_repo),
) -> Dict[str, Any]:
    _check_years([financial_year])
    states, types = await _lookups(repo)
    state_ids = _match_ids(states, state, "state")
    type_ids = _match_ids(types, ulb_type, "ULB type")
    resolution, items = await _resolve_head(repo, head)
    names = {str(li["code"]): li["name"] for li in items}
    code_of = {li["_id"]: str(li["code"]) for li in items}

    scope = None
    if state_ids is not None or type_ids is not None:
        scope = [u["_id"] for u in await repo.find_ulbs(state_ids=state_ids or list(states), type_ids=type_ids, limit=10000)]
    ledgers = await repo.ledgers(
        ulb_ids=scope, years=[financial_year], line_item_ids=_ids_for_codes(items, resolution.codes)
    )
    amounts: Dict[Any, Dict[str, float]] = defaultdict(dict)
    for led in ledgers:
        amounts[led["ulb"]][code_of[led["lineItem"]]] = led["amount"]

    profiles = {u["_id"]: u for u in await repo.find_ulbs(ids=list(amounts), state_ids=list(states), limit=len(amounts) + 1)}
    results = []
    for ulb_id, by_code in amounts.items():
        u = profiles.get(ulb_id)
        total, _ = head_total(by_code, resolution)
        if u is None or total is None:
            continue
        if min_amount_rupees is not None and total < min_amount_rupees:
            continue
        if max_amount_rupees is not None and total > max_amount_rupees:
            continue
        row = {
            "ulb_name": u["name"],
            "state": states.get(u.get("state")),
            "ulb_type": types.get(u.get("ulbType")),
            **rupees(total),
            "population": u.get("population") or None,
            "cityfinance_url": _page_url(u),
        }
        if per_capita:
            if not isinstance(u.get("population"), (int, float)) or u["population"] <= 0:
                continue
            row["per_capita_rupees"] = round(total / u["population"], 2)
        results.append(row)
    key = "per_capita_rupees" if per_capita else "amount_rupees"
    results.sort(key=lambda r: r[key], reverse=order == "desc")
    total_sum = sum(r["amount_rupees"] for r in results)
    return {
        "financial_year": financial_year,
        **resolution.describe(names),
        "filters": {"state": state, "ulb_type": ulb_type, "min_amount_rupees": min_amount_rupees,
                    "max_amount_rupees": max_amount_rupees, "per_capita": per_capita},
        "unit": "Rupees",
        "data_source": DATA_SOURCE,
        "ulbs_with_data": len(results),
        "sum_across_these_ulbs": rupees(total_sum),
        "median_rupees": sorted(r["amount_rupees"] for r in results)[len(results) // 2] if results else None,
        "count": min(len(results), limit),
        "results": results[:limit],
    }
