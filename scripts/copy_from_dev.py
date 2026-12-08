"""Copy digitized statements for a few ULBs from the dev MongoDB into local MongoDB.

Only READS from the source. Writes only to the target (local by default), and
refuses to run if source and target are the same database.

Copies, for matching ULBs/years:
  afs-digitization-tables  -> only the fields the data API reads
  afs-digitization-jobs    -> only job_id, status, created_at, s3_key, s3_bucket, expected, filename
(OCR engine, confidence, row checks and the big result_json are not copied.)

Usage (PowerShell or bash; keep the dev URI out of shell history by using the env var):
  $env:DEV_MONGO_URI = "mongodb://<user>:<password>@<dev-host>/?authSource=admin"
  .venv/Scripts/python.exe scripts/copy_from_dev.py --dry-run
  .venv/Scripts/python.exe scripts/copy_from_dev.py

By default it copies the four test ULBs (all years) and every ULB for 2022-23
(needed for "property tax above Rs 50 crore in 2022-23").
"""

from __future__ import annotations

import argparse
import os
import re
import sys

from pymongo import MongoClient, ReplaceOne

TABLES = os.getenv("AFS_DIGITIZATION_TABLES_COLLECTION_NAME", "afs-digitization-tables")
JOBS = os.getenv("AFS_DIGITIZATION_JOB_COLLECTION_NAME", "afs-digitization-jobs")

# Name variants seen for the test ULBs.
DEFAULT_ULBS = ["Mysuru", "Mysore", "Hubballi", "Hubli", "Shivamogga", "Shimoga", "Kalaburagi", "Gulbarga"]
DEFAULT_YEARS = ["2022-23"]

TABLE_FIELDS = {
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
    "rows.row": 1,
    "rows.code": 1,
    "rows.label": 1,
    "rows.schedule": 1,
    "rows.bold": 1,
    "rows.is_total": 1,
    "rows.v": 1,
    "created_at": 1,
}
JOB_FIELDS = {
    "_id": 0,
    "job_id": 1,
    "status": 1,
    "created_at": 1,
    "s3_key": 1,
    "s3_bucket": 1,
    "expected": 1,
    "filename": 1,
}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--source", default=os.getenv("DEV_MONGO_URI"), help="dev Mongo URI (default: $DEV_MONGO_URI)")
    p.add_argument("--source-db", default="cf_digitization")
    p.add_argument("--target", default="mongodb://localhost:27017/")
    p.add_argument("--target-db", default="cf_digitization")
    p.add_argument("--ulb", nargs="*", default=DEFAULT_ULBS, help="parts of ULB names to copy (all years)")
    p.add_argument("--year", nargs="*", default=DEFAULT_YEARS, help="years to copy for every ULB")
    p.add_argument("--dry-run", action="store_true", help="only count what would be copied")
    args = p.parse_args()

    if not args.source:
        p.error("give --source or set DEV_MONGO_URI")

    src = MongoClient(args.source, readPreference="secondaryPreferred", serverSelectionTimeoutMS=10000)
    dst = MongoClient(args.target, serverSelectionTimeoutMS=5000)
    src.admin.command("ping")
    dst.admin.command("ping")
    src_nodes = {f"{h}:{pt}" for h, pt in src.topology_description.server_descriptions()}
    dst_nodes = {f"{h}:{pt}" for h, pt in dst.topology_description.server_descriptions()}
    if src_nodes & dst_nodes and args.source_db == args.target_db:
        print("Refusing: source and target are the same database.", file=sys.stderr)
        return 2

    sdb, ddb = src[args.source_db], dst[args.target_db]
    ors = [{"ulb_name": {"$regex": re.escape(u), "$options": "i"}} for u in args.ulb]
    if args.year:
        ors.append({"financial_year": {"$in": args.year}})
    query = {"$or": ors}

    tables = list(sdb[TABLES].find(query, TABLE_FIELDS))
    job_ids = sorted({t["job_id"] for t in tables if t.get("job_id")})
    jobs = list(sdb[JOBS].find({"job_id": {"$in": job_ids}}, JOB_FIELDS)) if job_ids else []
    ulbs = sorted({t.get("ulb_name") or "?" for t in tables})

    print(f"Source {args.source_db}: {len(tables)} tables, {len(jobs)} jobs, {len(ulbs)} ULBs")
    for name in ulbs[:40]:
        years = sorted({t.get("financial_year") or "?" for t in tables if t.get("ulb_name") == name})
        print(f"  {name}: {', '.join(years)}")
    if len(ulbs) > 40:
        print(f"  … and {len(ulbs) - 40} more")
    if args.dry_run or not tables:
        print("Nothing written." if not tables else "Dry run: nothing written.")
        return 0

    ddb[TABLES].bulk_write(
        [ReplaceOne({"job_id": t["job_id"], "table_index": t.get("table_index")}, t, upsert=True) for t in tables]
    )
    if jobs:
        ddb[JOBS].bulk_write([ReplaceOne({"job_id": j["job_id"]}, j, upsert=True) for j in jobs])
    ddb[TABLES].create_index([("job_id", 1), ("table_index", 1)])
    ddb[TABLES].create_index([("ulb_name", 1), ("financial_year", 1), ("doc_type", 1)])
    ddb[TABLES].create_index([("rows.label", 1)])
    ddb[JOBS].create_index("job_id", unique=True)
    print(f"Copied into {args.target_db} on the target: {len(tables)} tables, {len(jobs)} jobs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
