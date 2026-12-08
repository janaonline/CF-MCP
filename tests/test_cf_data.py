"""Tests for ULB profiles and standardised finances (/cf-data), on in-memory data."""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from data_api import cf_router
from data_api.cf_service import name_searches, norm, pick_ulb, resolve_head

STATES = {"s-ka": "Karnataka", "s-mh": "Maharashtra"}
TYPES = {"t-mc": "Municipal Corporation", "t-tp": "Town Panchayat"}
LINE_ITEMS = [
    {"_id": "li-110", "code": "110", "name": "Tax Revenue", "headOfAccount": "Revenue"},
    {"_id": "li-11001", "code": "11001", "name": "Property Tax", "headOfAccount": "Tax"},
    {"_id": "li-130", "code": "130", "name": "Rental Income from Municipal Properties", "headOfAccount": "Revenue"},
    {"_id": "li-140", "code": "140", "name": "Fee & User Charges", "headOfAccount": "Revenue"},
    {"_id": "li-160", "code": "160", "name": "Revenue Grants, Contributions & Subsidies", "headOfAccount": "Revenue"},
    {"_id": "li-210", "code": "210", "name": "Establishment Expenses", "headOfAccount": "Expense"},
    {"_id": "li-330", "code": "330", "name": "Secured Loans", "headOfAccount": "Liability"},
    {"_id": "li-33002", "code": "33002", "name": "Loans from State Government", "headOfAccount": "Debt"},
    {"_id": "li-33102", "code": "33102", "name": "Loans from State Government", "headOfAccount": "Debt"},
    {"_id": "li-331", "code": "331", "name": "Unsecured Loans", "headOfAccount": "Liability"},
]
ULBS = [
    {"_id": "u-mys", "name": "Mysore Municipal Corporation", "code": "KA122", "slug": "mysore", "state": "s-ka",
     "ulbType": "t-mc", "district": "Mysuru", "population": 893062, "area": 207.77, "wards": 65,
     "isMillionPlus": "No", "approval": {"status": "APPROVED"}},
    {"_id": "u-bog", "name": "Bogadi Town Panchayat", "code": "KA200", "state": "s-ka", "ulbType": "t-tp",
     "district": "Mysuru", "population": 23447},
    {"_id": "u-hub", "name": "Hubli-dharwad Municipal Corporation", "code": "KA069", "state": "s-ka",
     "ulbType": "t-mc", "district": "Dharwad", "population": 943788},
    {"_id": "u-mkh", "name": "M.k Hubballi Town Panchayat", "code": "KA300", "state": "s-ka", "ulbType": "t-tp",
     "district": "Belagavi", "population": 12000},
    {"_id": "u-pune", "name": "Pune Municipal Corporation", "code": "MH001", "state": "s-mh", "ulbType": "t-mc",
     "district": "Pune", "population": 3124458},
    {"_id": "u-test", "name": "Test ULB", "code": "TS1", "state": "s-test", "ulbType": "t-mc", "population": 1},
]


def L(ulb, year, li, amount, audit="Audited"):
    return {"ulb": ulb, "financialYear": year, "lineItem": li, "amount": amount, "audit_status": audit}


LEDGERS = [
    L("u-mys", "2021-22", "li-110", 1_100_000_000), L("u-mys", "2021-22", "li-11001", 900_000_000),
    L("u-mys", "2021-22", "li-130", 40_000_000), L("u-mys", "2021-22", "li-140", 1_600_000_000),
    L("u-mys", "2021-22", "li-160", 2_650_000_000), L("u-mys", "2021-22", "li-210", 940_000_000),
    L("u-mys", "2021-22", "li-330", 1_190_000_000), L("u-mys", "2021-22", "li-331", 0),
    L("u-mys", "2022-23", "li-11001", 1_000_000_000), L("u-mys", "2022-23", "li-160", 3_100_000_000),
    L("u-mys", "2015-16", "li-11001", 500_000_000, audit=None),
    L("u-hub", "2022-23", "li-11001", 610_000_000), L("u-mkh", "2022-23", "li-11001", 1_900_000),
    L("u-pune", "2022-23", "li-11001", 31_950_000_000), L("u-test", "2022-23", "li-11001", 99_000_000_000),
    L("u-mys", "2023-24", "li-110", None),
]


class FakeCfRepo:
    async def states(self):
        return dict(STATES)

    async def ulb_types(self):
        return dict(TYPES)

    async def line_items(self):
        return list(LINE_ITEMS)

    async def find_ulbs(self, *, search="", field="name", state_ids=None, type_ids=None, ids=None, limit=50):
        out = []
        for u in ULBS:
            if search.strip():
                if field == "code":
                    if (u.get("code") or "") != search.strip().upper():
                        continue
                elif norm(search) not in norm(u.get(field)):
                    continue
            if state_ids is not None and u["state"] not in state_ids:
                continue
            if type_ids is not None and u["ulbType"] not in type_ids:
                continue
            if ids is not None and u["_id"] not in ids:
                continue
            out.append(dict(u))
        return sorted(out, key=lambda u: u["name"])[:limit]

    async def ledgers(self, *, ulb_ids=None, years=None, line_item_ids=None):
        return [
            dict(led) for led in LEDGERS
            if led["amount"] is not None
            and (ulb_ids is None or led["ulb"] in ulb_ids)
            and (not years or led["financialYear"] in years)
            and (line_item_ids is None or led["lineItem"] in line_item_ids)
        ]

    async def years_with_data(self, ulb_id):
        return sorted({led["financialYear"] for led in LEDGERS if led["ulb"] == ulb_id and led["amount"]})


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(cf_router.router)
    app.dependency_overrides[cf_router._repo] = FakeCfRepo
    return TestClient(app)


def _clean(body):
    text = json.dumps(body).lower()
    for word in ("approval", "status\": \"approved", "u-mys", "li-110", "s-ka"):
        assert word not in text, word


def test_profile_by_new_city_name(client):
    body = client.get("/cf-data/ulb-profile", params={"ulb": "Mysuru"}).json()
    assert body["name"] == "Mysore Municipal Corporation"
    assert body["state"] == "Karnataka" and body["population"] == 893062 and body["wards"] == 65
    assert body["years_with_financial_data"] == ["2015-16", "2021-22", "2022-23"]
    _clean(body)


def test_city_name_prefers_the_corporation_and_says_so(client):
    body = client.get("/cf-data/ulb-profile", params={"ulb": "Hubballi"}).json()
    assert body["name"] == "Hubli-dharwad Municipal Corporation"
    assert "M.k Hubballi Town Panchayat" in body["ulb_match_note"]


def test_unknown_ulb_404(client):
    assert client.get("/cf-data/ulb-profile", params={"ulb": "Nowhere"}).status_code == 404


def test_finances_totals_and_formula(client):
    body = client.get("/cf-data/finances", params={"ulb": "KA122", "financial_year": "2021-22"}).json()
    assert body["audit_status"] == "Audited"
    totals = {t["metric"]: t for t in body["totals"]}
    # Property tax (11001) is part of 110, so it is not added again.
    assert totals["total_revenue"]["amount_rupees"] == 1_100_000_000 + 40_000_000 + 1_600_000_000 + 2_650_000_000
    assert totals["own_source_revenue"]["amount_rupees"] == 1_100_000_000 + 40_000_000 + 1_600_000_000
    assert "110 Tax Revenue" in totals["own_source_revenue"]["formula"]
    assert totals["total_borrowings"]["amount_crore"] == 119.0
    assert any(h["code"] == "11001" and h["is_part_of"] == "110" for h in body["heads"])
    _clean(body)


def test_finances_default_to_latest_year_and_404_lists_years(client):
    assert client.get("/cf-data/finances", params={"ulb": "Mysore"}).json()["financial_year"] == "2022-23"
    res = client.get("/cf-data/finances", params={"ulb": "Mysore", "financial_year": "2018-19"})
    assert res.status_code == 404 and "2015-16, 2021-22, 2022-23" in res.json()["detail"]


def test_bad_year_rejected(client):
    assert client.get("/cf-data/finances", params={"ulb": "Mysore", "financial_year": "203-24"}).status_code == 422
    assert client.get("/cf-data/finances", params={"ulb": "Mysore", "financial_year": "2023-25"}).status_code == 422


def test_trend_any_year(client):
    body = client.get("/cf-data/trend", params={"ulb": "Mysuru", "head": "property tax"}).json()
    assert body["head_code"] == "11001"
    assert [(r["financial_year"], r.get("amount_crore"), r.get("missing")) for r in body["trend"]] == [
        ("2015-16", 50.0, None), ("2021-22", 90.0, None), ("2022-23", 100.0, None),
    ]
    asked = client.get(
        "/cf-data/trend", params={"ulb": "Mysuru", "head": "grants", "years": ["2018-19", "2021-22", "2022-23"]}
    ).json()
    assert asked["trend"][0]["missing"] == "no standardised data for this year"


def test_ambiguous_head_lists_options(client):
    res = client.get("/cf-data/trend", params={"ulb": "Mysore", "head": "loans from state government"})
    assert res.status_code == 409
    assert any("part of 330 Secured Loans" in c for c in res.json()["detail"]["candidates"])


def test_rank_threshold_state_and_test_state_excluded(client):
    body = client.get(
        "/cf-data/rank", params={"financial_year": "2022-23", "head": "property tax", "min_amount_rupees": 5e8}
    ).json()
    assert [r["ulb_name"] for r in body["results"]] == [
        "Pune Municipal Corporation", "Mysore Municipal Corporation", "Hubli-dharwad Municipal Corporation",
    ]
    ka = client.get(
        "/cf-data/rank", params={"financial_year": "2022-23", "head": "11001", "state": "karnataka", "order": "asc"}
    ).json()
    assert ka["results"][0]["ulb_name"] == "M.k Hubballi Town Panchayat"
    assert ka["ulbs_with_data"] == 3
    _clean(body)


def test_rank_per_capita(client):
    body = client.get(
        "/cf-data/rank", params={"financial_year": "2022-23", "head": "property tax", "per_capita": "true"}
    ).json()
    assert body["results"][0]["ulb_name"] == "Pune Municipal Corporation"
    assert body["results"][0]["per_capita_rupees"] == round(31_950_000_000 / 3124458, 2)


def test_find_ulbs_filters(client):
    body = client.get("/cf-data/ulbs", params={"state": "Karnataka", "ulb_type": "Municipal Corporation"}).json()
    assert body["total_matching"] == 2
    big = client.get("/cf-data/ulbs", params={"min_population": 900000}).json()
    assert [u["name"] for u in big["ulbs"]] == ["Pune Municipal Corporation", "Hubli-dharwad Municipal Corporation"]
    assert client.get("/cf-data/ulbs", params={"state": "Atlantis"}).status_code == 404


def test_states_counts(client):
    body = client.get("/cf-data/states").json()
    ka = next(s for s in body["states"] if s["state"] == "Karnataka")
    assert ka["ulbs"] == 4 and ka["by_type"] == {"Municipal Corporation": 2, "Town Panchayat": 2}
    assert body["total_ulbs"] == 5  # the test-state ULB is left out


def test_cf_routes_are_get_only(client):
    for route in cf_router.router.routes:
        assert route.methods == {"GET"}, route.path


def test_pure_helpers():
    assert "mysore" in name_searches("Mysuru") and "mysuru" in name_searches("Mysore")
    res, _ = resolve_head("osr", LINE_ITEMS)
    assert res.derived and res.codes == ("110", "130", "140", "150")
    res, _ = resolve_head("Secured", LINE_ITEMS)
    assert res.key == "330"
    chosen, _, note = pick_ulb("x", [{"name": "A"}, {"name": "B"}])
    assert chosen is None and note is None
