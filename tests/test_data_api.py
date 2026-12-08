"""Read-only data API (TS-1484): allowlisting, job selection, and the five test questions.

Runs against an in-memory repository, so no Mongo or S3 is needed.
"""

import json
import re
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from data_api import router as mcp_data_router
from data_api.service import (
    best_figure,
    primary_column,
    latest_job_per_statement,
    pick_exact_or_only,
    shape_table,
    statement_type_of,
    unit_multiplier,
)

# Fields the ticket forbids in any response, plus internal job fields.
FORBIDDEN = ("ocr_engine", "confidence", "check", "batch_id", "source", "status", "raw", "s3_key")


def _row(label, *amounts, code="", is_total=False):
    return {
        "row": 1,
        "code": code,
        "label": label,
        "schedule": "",
        "bold": False,
        "is_total": is_total,
        "v": list(amounts),
        "raw": [str(a) for a in amounts],
        "check": "fail",
    }


def _table(job_id, ulb, year, doc_type, rows, *, detected=None, unit=None, page=1):
    return {
        "job_id": job_id,
        "batch_id": "pilot-batch-1",
        "source": "15thfc",
        "ocr_engine": "gemini",
        "ulb_name": ulb,
        "financial_year": year,
        "doc_type": doc_type,
        "detected_doc_type": detected,
        "table_index": 0,
        "page_number": page,
        "title": f"{doc_type} {year}",
        "unit": unit,
        "columns": ["Current Year", "Previous Year"],
        "rows": rows,
    }


JOBS = {
    "mys-old": {"job_id": "mys-old", "status": "completed", "created_at": datetime(2026, 1, 1)},
    "mys-new": {"job_id": "mys-new", "status": "completed", "created_at": datetime(2026, 6, 1)},
    "mys-failed": {"job_id": "mys-failed", "status": "failed", "created_at": datetime(2026, 9, 1)},
    "hd-22": {"job_id": "hd-22", "status": "completed", "created_at": datetime(2026, 2, 1)},
    "hd-21": {"job_id": "hd-21", "status": "completed", "created_at": datetime(2026, 2, 1)},
    **{
        f"shv-{y}": {
            "job_id": f"shv-{y}",
            "status": "completed",
            "created_at": datetime(2026, 3, 1),
        }
        for y in range(19, 24)
    },
    "kal-21": {"job_id": "kal-21", "status": "completed", "created_at": datetime(2026, 4, 1)},
    "big-22": {"job_id": "big-22", "status": "completed", "created_at": datetime(2026, 4, 1)},
}

TABLES = [
    # Mysuru: an old run, a newer run (served) and a failed run (ignored).
    _table(
        "mys-old", "Mysuru City Corporation", "2022-23", "BALANCE_SHEET", [_row("Reserves", 1, 1)]
    ),
    _table(
        "mys-new",
        "Mysuru City Corporation",
        "2022-23",
        "BALANCE_SHEET",
        [_row("Reserves", 500.0, 450.0), _row("Total Liabilities", 900.0, 800.0, is_total=True)],
        unit="Rs. in lakhs",
    ),
    _table(
        "mys-failed",
        "Mysuru City Corporation",
        "2022-23",
        "BALANCE_SHEET",
        [_row("Reserves", 9, 9)],
    ),
    _table(
        "mys-new",
        "Mysuru City Corporation",
        "2022-23",
        "BALANCE_SHEET",
        [_row("Property Tax", 6.0e8, 5.5e8)],
        detected="INCOME_EXPENDITURE",
        page=5,
    ),
    # Hubballi-Dharwad: a full AFS in 2022-23 and a balance sheet in 2021-22.
    _table(
        "hd-22",
        "Hubballi-Dharwad Municipal Corporation",
        "2022-23",
        None,
        [],
        detected="BALANCE_SHEET",
    ),
    _table(
        "hd-22",
        "Hubballi-Dharwad Municipal Corporation",
        "2022-23",
        None,
        [],
        detected="INCOME_EXPENDITURE",
    ),
    _table(
        "hd-22",
        "Hubballi-Dharwad Municipal Corporation",
        "2022-23",
        None,
        [],
        detected="AUDITOR_REPORT",
    ),
    _table("hd-21", "Hubballi-Dharwad Municipal Corporation", "2021-22", "BALANCE_SHEET", []),
    # Shivamogga: grants for five years, plus a schedule row that must lose to the statement row.
    *[
        _table(
            f"shv-{y}",
            "Shivamogga City Corporation",
            f"20{y}-{y + 1}",
            "INCOME_EXPENDITURE",
            [
                _row("Assigned Revenues & Compensation", 1.0),
                _row("Revenue Grants, Contributions & Subsidies", 10.0 + y),
            ],
        )
        for y in range(19, 24)
    ],
    _table(
        "shv-22",
        "Shivamogga City Corporation",
        "2022-23",
        "INCOME_EXPENDITURE_SCHEDULE",
        [_row("Grants", 999.0)],
    ),
    # Kalaburagi 2020-21 AFS.
    _table(
        "kal-21",
        "Kalaburagi City Corporation",
        "2020-21",
        "INCOME_EXPENDITURE",
        [_row("Property Tax", 100.0)],
    ),
    # Below and above the Rs 50 crore threshold in 2022-23.
    _table(
        "big-22",
        "Bengaluru Small Town",
        "2022-23",
        "INCOME_EXPENDITURE",
        [_row("Property Tax", 49.0)],
        unit="Rs. in crores",
    ),
]


class FakeRepo:
    """In-memory McpDataRepository with the same query semantics."""

    async def ulb_names(self, search="", limit=200):
        names = {}
        for t in TABLES:
            if search and not re.search(re.escape(search.strip()), t["ulb_name"], re.IGNORECASE):
                continue
            names.setdefault(t["ulb_name"], set()).add(t["financial_year"])
        return [{"ulb_name": n, "years": sorted(y)} for n, y in sorted(names.items())][:limit]

    async def tables(
        self, *, ulb_name=None, financial_years=None, label_contains=None, with_rows=True
    ):
        out = []
        for t in TABLES:
            if ulb_name is not None and t["ulb_name"] != ulb_name:
                continue
            if financial_years and t["financial_year"] not in financial_years:
                continue
            if label_contains and not any(
                re.search(re.escape(label_contains), r["label"], re.IGNORECASE) for r in t["rows"]
            ):
                continue
            out.append(dict(t))  # the real repo projects; the shapers must not rely on that
        return out

    async def completed_jobs(self, job_ids):
        return {j: JOBS[j] for j in set(job_ids) if j in JOBS and JOBS[j]["status"] == "completed"}


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(mcp_data_router.router)
    app.dependency_overrides[mcp_data_router._repo] = FakeRepo
    return TestClient(app)


def _assert_clean(payload):
    text = json.dumps(payload)
    for field in FORBIDDEN:
        assert f'"{field}"' not in text, f"forbidden field {field!r} in response"
    assert "pilot-batch-1" not in text and "gemini" not in text.lower()


# ─── Pure service ────────────────────────────────────────────────────────────


def test_unit_multiplier():
    assert unit_multiplier("Rs. in lakhs") == 1e5
    assert unit_multiplier("(Amount in Crores)") == 1e7
    assert unit_multiplier("Rs in thousands") == 1e3
    assert unit_multiplier(None) == 1.0
    assert unit_multiplier("Amount in Rs.") == 1.0


def test_statement_type_prefers_detected_and_drops_non_statements():
    assert (
        statement_type_of({"doc_type": "BALANCE_SHEET", "detected_doc_type": "CASH_FLOW"})
        == "CASH_FLOW"
    )
    assert (
        statement_type_of({"doc_type": "BALANCE_SHEET", "detected_doc_type": None})
        == "BALANCE_SHEET"
    )
    assert statement_type_of({"detected_doc_type": "AUDITOR_REPORT"}) is None


def test_pick_exact_or_only():
    assert pick_exact_or_only("mysuru", ["Mysuru"]) == ("Mysuru", ["Mysuru"])
    assert pick_exact_or_only("Hubli", ["Hubli A", "Hubli B"])[0] is None
    assert pick_exact_or_only("hubli a", ["Hubli A", "Hubli AB"])[0] == "Hubli A"


def test_latest_job_skips_failed_and_older_runs():
    mys = [t for t in TABLES if t["ulb_name"].startswith("Mysuru")]
    completed = {k: v for k, v in JOBS.items() if v["status"] == "completed"}
    kept = latest_job_per_statement(mys, completed)
    assert {t["job_id"] for t in kept} == {"mys-new"}


def test_shape_table_is_an_allowlist():
    shaped = shape_table(TABLES[1])
    _assert_clean(shaped)
    assert shaped["rows"][0] == {
        "code": "",
        "label": "Reserves",
        "schedule": "",
        "is_total": False,
        "amounts": [500.0, 450.0],
    }


def test_best_figure_prefers_statement_over_schedule():
    tables = latest_job_per_statement([t for t in TABLES if t["job_id"] == "shv-22"], JOBS)
    figure = best_figure(tables, "grant")
    assert figure["statement_type"] == "INCOME_EXPENDITURE"
    assert figure["amount"] == 32.0


# ─── The five test questions ─────────────────────────────────────────────────


def test_q1_balance_sheet_with_current_and_previous_year(client):
    res = client.get(
        "/mcp-data/statement",
        params={"ulb": "Mysuru", "financial_year": "2022-23", "statement_type": "BALANCE_SHEET"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    _assert_clean(body)
    assert body["ulb_name"] == "Mysuru City Corporation"
    assert body["pdf_url"].endswith("/mcp-data/pdf/mys-new")
    rows = body["tables"][0]["rows"]
    assert [r["label"] for r in rows] == ["Reserves", "Total Liabilities"]
    assert rows[0]["amounts"] == [500.0, 450.0]
    assert body["tables"][0]["columns"] == ["Current Year", "Previous Year"]
    # Page 5 of the same PDF was detected as I&E, so it is not part of the balance sheet.
    assert len(body["tables"]) == 1


def test_q2_availability_lists_years_and_statements(client):
    res = client.get("/mcp-data/availability", params={"ulb": "Hubballi"})
    assert res.status_code == 200, res.text
    body = res.json()
    _assert_clean(body)
    years = {
        y["financial_year"]: [s["statement_type"] for s in y["statements"]] for y in body["years"]
    }
    assert years == {
        "2021-22": ["BALANCE_SHEET"],
        "2022-23": ["BALANCE_SHEET", "INCOME_EXPENDITURE"],
    }
    assert all(s["pdf_url"] for y in body["years"] for s in y["statements"])


def test_q3_five_year_grant_trend(client):
    res = client.get("/mcp-data/line-item-trend", params={"ulb": "Shivamogga", "label": "grant"})
    assert res.status_code == 200, res.text
    body = res.json()
    _assert_clean(body)
    trend = body["trend"]
    assert [t["financial_year"] for t in trend] == [
        "2019-20",
        "2020-21",
        "2021-22",
        "2022-23",
        "2023-24",
    ]
    assert [t["amount"] for t in trend] == [29.0, 30.0, 31.0, 32.0, 33.0]
    assert all(t["pdf_url"] for t in trend)


def test_q3_reports_missing_years(client):
    res = client.get(
        "/mcp-data/line-item-trend",
        params={"ulb": "Shivamogga", "label": "grant", "years": ["2018-19", "2019-20"]},
    )
    # 2018-19 is not a valid YearEnum value, so FastAPI rejects it.
    assert res.status_code == 422
    res = client.get(
        "/mcp-data/line-item-trend",
        params={"ulb": "Shivamogga", "label": "grant", "years": ["2019-20", "2024-25"]},
    )
    assert res.json()["trend"][1] == {"financial_year": "2024-25", "missing": "not digitized"}


def test_q4_property_tax_above_50_crore(client):
    res = client.get(
        "/mcp-data/line-item-across-ulbs",
        params={"financial_year": "2022-23", "label": "property tax", "min_amount_rupees": 5e8},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    _assert_clean(body)
    assert [r["ulb_name"] for r in body["results"]] == ["Mysuru City Corporation"]
    assert body["results"][0]["amount_in_rupees"] == 6.0e8
    assert body["results"][0]["pdf_url"]
    # 49 crore (printed in crores) is converted to rupees and falls below the threshold.
    assert body["ulbs_checked"] == 2


def test_q5_source_pdf_link(client):
    res = client.get(
        "/mcp-data/source-pdf", params={"ulb": "Kalaburagi", "financial_year": "2020-21"}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    _assert_clean(body)
    assert body["pdfs"] == [
        {"pdf_url": "http://testserver/mcp-data/pdf/kal-21", "statements": ["INCOME_EXPENDITURE"]}
    ]


# ─── Edges ───────────────────────────────────────────────────────────────────


def test_unknown_ulb_is_404(client):
    res = client.get("/mcp-data/availability", params={"ulb": "Atlantis"})
    assert res.status_code == 404


def test_ambiguous_ulb_is_409_with_candidates(client):
    res = client.get("/mcp-data/availability", params={"ulb": "City Corporation"})
    assert res.status_code == 409
    assert "Mysuru City Corporation" in res.json()["detail"]["candidates"]


def test_only_get_routes():
    methods = {m for r in mcp_data_router.router.routes for m in r.methods}
    assert methods <= {"GET", "HEAD"}


def test_api_key_required_when_configured(client, monkeypatch):
    monkeypatch.setattr(mcp_data_router, "_API_KEY", "s3cret")
    assert client.get("/mcp-data/ulbs").status_code == 401
    assert client.get("/mcp-data/ulbs", headers={"X-API-Key": "s3cret"}).status_code == 200


def test_pdf_streams_from_s3_for_completed_job(client, monkeypatch):
    JOBS["kal-21"]["s3_key"] = "uploads/kal.pdf"
    calls = []

    def fake_open_pdf(key, bucket):
        calls.append((key, bucket))
        return iter([b"%PDF-1.4 ", b"body"])

    monkeypatch.setattr(mcp_data_router.s3, "open_pdf", fake_open_pdf)
    res = client.get("/mcp-data/pdf/kal-21")
    assert res.status_code == 200
    assert res.content == b"%PDF-1.4 body"
    assert res.headers["content-type"] == "application/pdf"
    assert calls == [("uploads/kal.pdf", None)]


def test_pdf_not_served_for_failed_or_unknown_job(client, monkeypatch):
    monkeypatch.setattr(mcp_data_router.s3, "open_pdf", lambda *a: pytest.fail("S3 must not be read"))
    assert client.get("/mcp-data/pdf/mys-failed").status_code == 404
    assert client.get("/mcp-data/pdf/nope").status_code == 404


# ─── Cases seen in the real data ─────────────────────────────────────────────


def test_primary_column_prefers_total_then_current_then_year_end():
    # Fund-wise columns (Adilabad, Adibatla): take the Total.
    assert primary_column(["M.G.F", "C.P.F", "Total"], [5.0, 0.0, 5.0], "2021-22") == 2
    # Year-wise columns (Akola): take the year the statement ends in.
    assert primary_column(["31.03.2021 Amount", "31.03.2022 Amount"], [1.0, 2.0], "2021-22") == 1
    assert primary_column(["Previous Year", "Current Year"], [1.0, 2.0], "2021-22") == 1
    # Nothing to go on: the first column with an amount.
    assert primary_column(["A", "B"], [None, 7.0], "2021-22") == 1
    assert primary_column(["A"], [None], "2021-22") == -1


def test_best_figure_prefers_income_over_balance_sheet_receivable():
    # "Receivables for Property Taxes" (Balance Sheet) must lose to the I&E line.
    tables = [
        {
            "statement_type": "BALANCE_SHEET_SCHEDULE",
            "financial_year": "2021-22",
            "columns": ["Amount"],
            "rows": [{"label": "Receivables for Property Taxes", "v": [74642331.0]}],
        },
        {
            "statement_type": "INCOME_EXPENDITURE_SCHEDULE",
            "financial_year": "2021-22",
            "columns": ["M.G.F", "C.P.F", "Total"],
            "rows": [{"label": "Property Tax", "v": [100.0, 20.0, 120.0]}],
        },
    ]
    figure = best_figure(tables, "property tax")
    assert figure["statement_type"] == "INCOME_EXPENDITURE_SCHEDULE"
    assert figure["column"] == "Total"
    assert figure["amount"] == 120.0


def test_line_items_skip_balance_sheet_unless_asked(client):
    # Mysuru's 2022-23 Balance Sheet has "Reserves"; I&E does not.
    res = client.get(
        "/mcp-data/line-item-trend", params={"ulb": "Mysuru", "label": "reserves"}
    ).json()
    assert res["trend"][0]["missing"].startswith("no matching line item")
    res = client.get(
        "/mcp-data/line-item-trend",
        params={"ulb": "Mysuru", "label": "reserves", "statement_type": "BALANCE_SHEET"},
    ).json()
    assert res["trend"][0]["amount"] == 500.0
