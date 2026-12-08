"""Pure logic for CityFinance's standardised financial data and ULB profiles.

Source: the main CityFinance database. ``ulbs``, ``states`` and ``ulbtypes`` give
the ULB profile. ``lineitems`` lists the standard heads of account, and
``ulbledgers`` holds one amount per (ULB, year, head), in rupees, for every year a
ULB's annual accounts were standardised (2015-16 onwards).

Head codes: 3-digit codes (110 Tax Revenue, 210 Establishment Expenses, ...) are
the main heads. 5-digit codes are parts of a main head (11001 Property Tax is part
of 110; 33001-33004 are parts of 330 Secured Loans). Totals therefore add up the
3-digit heads only.

Only allowlisted fields leave this module: no approval/review status, no
internal user IDs.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

CRORE = 1e7

#: Totals computed from main heads. Working assumptions, shown to the user as
#: ``formula`` so they can see what was added up.
DERIVED_METRICS: Dict[str, Dict[str, Any]] = {
    "total_revenue": {
        "name": "Total Revenue (revenue receipts)",
        "codes": ("100", "110", "120", "130", "140", "150", "160", "170", "171", "180"),
    },
    "own_source_revenue": {
        "name": "Own Source Revenue",
        "codes": ("110", "130", "140", "150"),
    },
    "total_expenditure": {
        "name": "Total Revenue Expenditure",
        "codes": ("200", "210", "220", "230", "240", "250", "260", "270", "271", "272", "280"),
    },
    "total_borrowings": {
        "name": "Total Borrowings (secured + unsecured loans)",
        "codes": ("330", "331"),
    },
}

#: Common words people use, mapped to a head code or derived metric.
HEAD_ALIASES: Dict[str, str] = {
    "property tax": "11001",
    "tax revenue": "110",
    "taxes": "110",
    "grants": "160",
    "grant": "160",
    "revenue grants": "160",
    "user charges": "140",
    "fees": "140",
    "rental income": "130",
    "salaries": "210",
    "salary": "210",
    "establishment": "210",
    "interest": "240",
    "depreciation": "272",
    "cash": "450",
    "cash and bank": "450",
    "receivables": "431",
    "debt": "total_borrowings",
    "loans": "total_borrowings",
    "borrowings": "total_borrowings",
    "total debt": "total_borrowings",
    "revenue": "total_revenue",
    "total revenue": "total_revenue",
    "total income": "total_revenue",
    "income": "total_revenue",
    "own revenue": "own_source_revenue",
    "own source revenue": "own_source_revenue",
    "osr": "own_source_revenue",
    "expenditure": "total_expenditure",
    "total expenditure": "total_expenditure",
    "expenses": "total_expenditure",
}

_SPACES = re.compile(r"\s+")
_YEAR = re.compile(r"^\d{4}-\d{2}$")


def norm(text: Optional[str]) -> str:
    return _SPACES.sub(" ", (text or "").strip()).lower()


def valid_year(year: str) -> bool:
    if not _YEAR.match(year or ""):
        return False
    start = int(year[:4])
    return (start + 1) % 100 == int(year[5:])


def audit_label(value: Optional[str]) -> Optional[str]:
    """'Audited' / 'Unaudited' (the data has a misspelt 'Unuadited')."""
    v = norm(value)
    if not v:
        return None
    return "Audited" if v == "audited" else "Unaudited"


def rupees(amount: Optional[float]) -> Dict[str, Any]:
    if amount is None:
        return {"amount_rupees": None, "amount_crore": None}
    return {"amount_rupees": amount, "amount_crore": round(amount / CRORE, 2)}


class HeadResolution:
    """What a ``head`` argument means: one line item, or a derived metric."""

    def __init__(self, key: str, name: str, codes: Tuple[str, ...], derived: bool) -> None:
        self.key = key
        self.name = name
        self.codes = codes
        self.derived = derived

    def describe(self, names_by_code: Dict[str, str]) -> Dict[str, Any]:
        out: Dict[str, Any] = {"head": self.name, "head_code": None if self.derived else self.key}
        if self.derived:
            out["formula"] = " + ".join(f"{c} {names_by_code.get(c, '')}".strip() for c in self.codes)
        return out


def resolve_head(query: str, line_items: List[Dict[str, Any]]) -> Tuple[Optional[HeadResolution], List[str]]:
    """Map a head name, code, alias or derived-metric key to what to add up.

    Returns (resolution, candidates). Resolution is None when nothing or more
    than one head matches; candidates then lists the options as "code name".
    """
    q = norm(query)
    by_code = {str(li["code"]): li for li in line_items}
    target = HEAD_ALIASES.get(q, q)
    if target in DERIVED_METRICS:
        m = DERIVED_METRICS[target]
        return HeadResolution(target, m["name"], tuple(m["codes"]), True), []
    if target in by_code:
        li = by_code[target]
        return HeadResolution(target, li["name"], (target,), False), []
    exact = [li for li in line_items if norm(li["name"]) == q]
    matches = exact or [li for li in line_items if q and q in norm(li["name"])]
    # "secured" should not also match "Unsecured": prefer matches at a word start.
    at_word = [li for li in matches if re.search(r"\b" + re.escape(q), norm(li["name"]))]
    if at_word:
        matches = at_word
    # A name shared by a main head and its parts ("Loans from State Government")
    # means the main head when there is one.
    main = [li for li in matches if len(str(li["code"])) == 3]
    if len(main) == 1:
        matches = main
    if len(matches) == 1:
        li = matches[0]
        return HeadResolution(str(li["code"]), li["name"], (str(li["code"]),), False), []
    def option(li: Dict[str, Any]) -> str:
        code = str(li["code"])
        parent = by_code.get(code[:3]) if len(code) == 5 else None
        part = f", part of {code[:3]} {parent['name']}" if parent else ""
        return f"{code} {li['name']} ({li.get('headOfAccount', '')}{part})"

    options = [option(li) for li in matches]
    options += [f"{k} ({v['name']})" for k, v in DERIVED_METRICS.items() if q and q in norm(v["name"])]
    return None, options


def head_total(amounts_by_code: Dict[str, Optional[float]], head: HeadResolution) -> Tuple[Optional[float], List[str]]:
    """Sum of the head's codes. Returns (total, codes with no figure).
    The total is None when none of the codes has a figure."""
    present = [amounts_by_code[c] for c in head.codes if amounts_by_code.get(c) is not None]
    missing = [c for c in head.codes if amounts_by_code.get(c) is None]
    return (sum(present) if present else None), missing


#: Renamed cities: the name people use now -> the older spelling CityFinance may
#: still hold, and the reverse. Both are searched.
CITY_ALIASES: Dict[str, Tuple[str, ...]] = {
    "mysuru": ("mysore",),
    "shivamogga": ("shimoga",),
    "kalaburagi": ("gulbarga",),
    "hubballi": ("hubli",),
    "hubballi-dharwad": ("hubli-dharwad", "hubli dharwad"),
    "dharwad": ("hubli-dharwad",),
    "belagavi": ("belgaum",),
    "ballari": ("bellary",),
    "bengaluru": ("bruhat bengaluru", "bangalore"),
    "mangaluru": ("mangalore",),
    "vijayapura": ("bijapur",),
    "tumakuru": ("tumkur",),
    "davanagere": ("davangere",),
    "gurugram": ("gurgaon",),
    "prayagraj": ("allahabad",),
    "mumbai": ("brihanmumbai",),
    "ahmedabad": ("amdavad",),
    "vadodara": ("baroda",),
    "kochi": ("cochin",),
    "thiruvananthapuram": ("trivandrum",),
    "kolkata": ("calcutta",),
    "chennai": ("greater chennai",),
    "hyderabad": ("greater hyderabad",),
    "visakhapatnam": ("greater visakhapatnam", "vizag"),
    "puducherry": ("pondicherry",),
    "odisha": ("orissa",),
}
_CITY_TYPE = "municipal corporation"


def name_searches(query: str) -> List[str]:
    """The query plus any older or newer spelling of the city it names."""
    q = norm(query)
    out = [query.strip()]
    for key, olds in CITY_ALIASES.items():
        if q == key or q.startswith(key + " "):
            out += [o + q[len(key):] for o in olds]
        for old in olds:
            if q == old:
                out.append(key)
    return list(dict.fromkeys(out))


def pick_ulb(
    query: str,
    ulbs: List[Dict[str, Any]],
    ulb_type_of=lambda u: "",
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    """Resolve a ULB search to one ULB.

    Returns (ulb, candidates, note). Picks, in order: an exact name or code match;
    the only match; the only Municipal Corporation among the matches (someone who
    names a city usually means its corporation). ``note`` says when the pick was
    not exact, so the answer can tell the user.
    """
    q = norm(query)
    exact = [u for u in ulbs if norm(u.get("name")) == q or norm(u.get("code")) == q]
    if len(exact) == 1:
        return exact[0], ulbs, None
    if len(ulbs) == 1:
        return ulbs[0], ulbs, None
    corps = [u for u in ulbs if norm(ulb_type_of(u)) == _CITY_TYPE]
    if len(corps) == 1:
        others = [u["name"] for u in ulbs if u is not corps[0]]
        note = (
            f"{query!r} was taken to mean {corps[0]['name']}, the municipal corporation. "
            f"Other ULBs also match: {', '.join(others[:10])}{' ...' if len(others) > 10 else ''}."
        )
        return corps[0], ulbs, note
    return None, ulbs, None


def shape_ulb(
    ulb: Dict[str, Any],
    states: Dict[Any, str],
    ulb_types: Dict[Any, str],
    *,
    page_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Allowlisted ULB profile."""
    def clean(v: Any) -> Any:
        return None if v in ("", None) else v

    return {
        "name": ulb.get("name"),
        "code": clean(ulb.get("code")),
        "state": states.get(ulb.get("state")),
        "district": clean(ulb.get("district")),
        "ulb_type": ulb_types.get(ulb.get("ulbType")) or clean(ulb.get("natureOfUlb")),
        "population": int(ulb["population"]) if isinstance(ulb.get("population"), (int, float)) and ulb["population"] > 0 else None,
        "area_sq_km": clean(ulb.get("area")),
        "wards": clean(ulb.get("wards")),
        "million_plus_city": clean(ulb.get("isMillionPlus")),
        "part_of_urban_agglomeration": clean(ulb.get("isUA")),
        "census_code": clean(ulb.get("censusCode")),
        "cityfinance_url": page_url,
    }


def shape_heads(
    ledgers: Iterable[Dict[str, Any]],
    line_items_by_id: Dict[Any, Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Optional[float]], Optional[str]]:
    """Ledger docs of one ULB-year -> (heads, amounts by code, audit status)."""
    heads = []
    amounts: Dict[str, Optional[float]] = {}
    audit = None
    for led in ledgers:
        li = line_items_by_id.get(led.get("lineItem"))
        if not li or led.get("amount") is None:
            continue
        code = str(li["code"])
        amounts[code] = led["amount"]
        audit = audit or audit_label(led.get("audit_status"))
        heads.append(
            {
                "code": code,
                "name": li["name"],
                "group": li.get("headOfAccount"),
                "is_part_of": code[:3] if len(code) == 5 else None,
                **rupees(led["amount"]),
            }
        )
    heads.sort(key=lambda h: (h["code"][:3], len(h["code"]), h["code"]))
    return heads, amounts, audit


def summary_totals(amounts: Dict[str, Optional[float]], names_by_code: Dict[str, str]) -> List[Dict[str, Any]]:
    out = []
    for key, m in DERIVED_METRICS.items():
        head = HeadResolution(key, m["name"], tuple(m["codes"]), True)
        total, _ = head_total(amounts, head)
        if total is not None:
            out.append({"metric": key, **head.describe(names_by_code), **rupees(total)})
    return out
