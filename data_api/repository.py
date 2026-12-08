"""Read-only Mongo access. No writes, no free-form queries: every query is
built here from validated parameters."""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorCollection
from pymongo.read_preferences import read_pref_mode_from_name, make_read_preference

from data_api import config
from data_api.service import TABLE_PROJECTION, TABLE_SUMMARY_PROJECTION, contains_pattern

#: Upper bound on table docs read for one request.
MAX_TABLES = 5000
#: Upper bound on one query's run time on the server, so a slow query cannot pile up.
MAX_TIME_MS = 15000

_client: Optional[AsyncIOMotorClient] = None
_cf_client: Optional[AsyncIOMotorClient] = None


def _make_client(uri: str) -> AsyncIOMotorClient:
    mode = read_pref_mode_from_name(config.MONGO_READ_PREFERENCE)
    return AsyncIOMotorClient(
        uri,
        read_preference=make_read_preference(mode, None),
        maxPoolSize=5,
        serverSelectionTimeoutMS=5000,
        appname="cityfinance-mcp-data-api",
    )


def connect() -> None:
    global _client, _cf_client
    _client = _make_client(config.MONGO_URI)
    _cf_client = _client if config.CF_MONGO_URI == config.MONGO_URI else _make_client(config.CF_MONGO_URI)


def disconnect() -> None:
    global _client, _cf_client
    for c in {id(c): c for c in (_client, _cf_client) if c is not None}.values():
        c.close()
    _client = _cf_client = None


class McpDataRepository:
    def __init__(self, tables: AsyncIOMotorCollection, jobs: AsyncIOMotorCollection) -> None:
        self._tables = tables
        self._jobs = jobs

    async def ulb_names(self, search: str = "", limit: int = 200) -> List[Dict[str, Any]]:
        """Distinct digitized ULB names, each with the years on record."""
        match: Dict[str, Any] = {"ulb_name": {"$nin": [None, ""]}}
        if search.strip():
            match["ulb_name"] = {"$regex": contains_pattern(search), "$options": "i"}
        pipeline = [
            {"$match": match},
            {"$group": {"_id": "$ulb_name", "years": {"$addToSet": "$financial_year"}}},
            {"$sort": {"_id": 1}},
            {"$limit": limit},
        ]
        return [
            {"ulb_name": d["_id"], "years": sorted(y for y in d["years"] if y)}
            async for d in self._tables.aggregate(pipeline, maxTimeMS=MAX_TIME_MS)
        ]

    async def tables(
        self,
        *,
        ulb_name: Optional[str] = None,
        financial_years: Optional[List[str]] = None,
        label_contains: Optional[str] = None,
        with_rows: bool = True,
    ) -> List[Dict[str, Any]]:
        query: Dict[str, Any] = {}
        if ulb_name is not None:
            query["ulb_name"] = ulb_name
        if financial_years:
            query["financial_year"] = {"$in": financial_years}
        if label_contains:
            query["rows.label"] = {"$regex": contains_pattern(label_contains), "$options": "i"}
        projection = TABLE_PROJECTION if with_rows else TABLE_SUMMARY_PROJECTION
        cursor = self._tables.find(query, projection, max_time_ms=MAX_TIME_MS)
        return await cursor.to_list(length=MAX_TABLES)

    async def completed_jobs(self, job_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """job_id -> {created_at, s3_key, s3_bucket} for completed jobs only.
        Status is used to filter here and is never returned to a caller."""
        ids = sorted({j for j in job_ids if j})
        if not ids:
            return {}
        cursor = self._jobs.find(
            {"job_id": {"$in": ids}, "status": "completed"},
            {"_id": 0, "job_id": 1, "created_at": 1, "s3_key": 1, "s3_bucket": 1},
            max_time_ms=MAX_TIME_MS,
        )
        return {d["job_id"]: d async for d in cursor}


def make_mcp_data_repository() -> McpDataRepository:
    if _client is None:
        raise RuntimeError("Mongo is not connected; start the app through data_api.main.")
    db = _client[config.MONGO_DB]
    return McpDataRepository(db[config.TABLES_COLLECTION], db[config.JOBS_COLLECTION])


#: Upper bound on ledger docs read for one request (one head, one year, all ULBs
#: is about 4,000; a derived metric over every ULB about 40,000).
MAX_LEDGERS = 60000
_ULB_PROJECTION = {
    "_id": 1, "name": 1, "code": 1, "slug": 1, "state": 1, "ulbType": 1, "natureOfUlb": 1,
    "district": 1, "population": 1, "area": 1, "wards": 1, "isMillionPlus": 1, "isUA": 1,
    "censusCode": 1,
}


class CityFinanceRepository:
    """Read-only access to ULB profiles and standardised financial data."""

    def __init__(self, db) -> None:
        self._db = db

    async def states(self) -> Dict[Any, str]:
        """Published states only (this leaves out test states)."""
        cursor = self._db.states.find({"isPublish": True}, {"name": 1}, max_time_ms=MAX_TIME_MS)
        return {d["_id"]: d["name"] async for d in cursor}

    async def ulb_types(self) -> Dict[Any, str]:
        cursor = self._db.ulbtypes.find({}, {"name": 1}, max_time_ms=MAX_TIME_MS)
        return {d["_id"]: d["name"] async for d in cursor}

    async def line_items(self) -> List[Dict[str, Any]]:
        cursor = self._db.lineitems.find(
            {"isActive": {"$ne": False}}, {"code": 1, "name": 1, "headOfAccount": 1},
            max_time_ms=MAX_TIME_MS,
        )
        return [d async for d in cursor]

    async def find_ulbs(
        self,
        *,
        search: str = "",
        field: str = "name",
        state_ids: Optional[List[Any]] = None,
        type_ids: Optional[List[Any]] = None,
        ids: Optional[List[Any]] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        query: Dict[str, Any] = {"isActive": {"$ne": False}}
        if search.strip():
            if field == "code":
                query["code"] = search.strip().upper()
            else:
                query[field] = {"$regex": contains_pattern(search), "$options": "i"}
        if state_ids is not None:
            query["state"] = {"$in": state_ids}
        if type_ids is not None:
            query["ulbType"] = {"$in": type_ids}
        if ids is not None:
            query["_id"] = {"$in": ids}
        cursor = self._db.ulbs.find(query, _ULB_PROJECTION, max_time_ms=MAX_TIME_MS).sort("name", 1)
        return await cursor.to_list(length=limit)

    async def ledgers(
        self,
        *,
        ulb_ids: Optional[List[Any]] = None,
        years: Optional[List[str]] = None,
        line_item_ids: Optional[List[Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Ledger amounts with a figure (amount not null)."""
        query: Dict[str, Any] = {"amount": {"$ne": None}}
        if ulb_ids is not None:
            query["ulb"] = {"$in": ulb_ids}
        if years:
            query["financialYear"] = {"$in": years}
        if line_item_ids is not None:
            query["lineItem"] = {"$in": line_item_ids}
        cursor = self._db.ulbledgers.find(
            query,
            {"_id": 0, "ulb": 1, "financialYear": 1, "lineItem": 1, "amount": 1, "audit_status": 1},
            max_time_ms=MAX_TIME_MS,
        )
        return await cursor.to_list(length=MAX_LEDGERS)

    async def years_with_data(self, ulb_id: Any) -> List[str]:
        years = await self._db.ulbledgers.distinct(
            "financialYear", {"ulb": ulb_id, "amount": {"$nin": [None, 0]}}
        )
        return sorted(y for y in years if y)


def make_cityfinance_repository() -> CityFinanceRepository:
    if _cf_client is None:
        raise RuntimeError("Mongo is not connected; start the app through data_api.main.")
    return CityFinanceRepository(_cf_client[config.CF_MONGO_DB])
