# CityFinance MCP server

Gives ChatGPT and Claude read-only access to CityFinance data on urban local
bodies (ULBs) (Jira TS-1484):

- **ULB profiles**: state, district, type, population, area, wards.
- **Standardised finances**: every head of account, for every ULB and every
  year with data (2015-16 onwards), plus totals such as own source revenue.
- **Digitized statements**: line items as printed in the annual accounts PDF,
  with a link to that PDF.

## How it fits together

```
ChatGPT / Claude ──MCP──> server.py ──HTTP──> data_api (read-only) ──> Mongo (read-only user, secondary)
                                                    └──────────────> S3 (GetObject, source PDFs)
```

- **`data_api/`** is a small FastAPI service with two parts:
  - `/cf-data` (`cf_router.py`, `cf_service.py`) reads the main CityFinance
    database: `ulbs`, `states`, `ulbtypes`, `lineitems` and `ulbledgers`.
  - `/mcp-data` (`router.py`, `service.py`) reads the
    `afs-digitization-tables` and `afs-digitization-jobs` collections that
    **cf-fastapi-v3** writes, and streams source PDFs from S3. It does not change
  cf-fastapi-v3 and does not run inside it.
- **`server.py`** is the MCP server. Its tools call `data_api`.

For each ULB, year and statement, `data_api` serves the newest completed
digitization run. It returns only allowlisted fields and attaches a source-PDF
link to every figure.

**Never returned:** OCR engine, OCR confidence, arithmetic-check results, pilot
or batch data, processing status. `data_api` copies an allowlist of fields, and
`server.py` strips those keys again before replying.

**Depends on cf-fastapi-v3's data shape.** If the team changes the fields of
`afs-digitization-tables` (built in `digitization_tables_service.py`) or of the
job document (`status`, `created_at`, `s3_key`, `s3_bucket`), update
`data_api/service.py` and `data_api/repository.py`. `tests/test_data_api.py`
shows the shape this code expects.

## Tools

All tools only read data. None runs a free-form query.

| Tool | Answers | API endpoint |
| --- | --- | --- |
| `search_ulbs` | Which ULBs are digitized, and their exact names | `GET /mcp-data/ulbs` |
| `list_available_statements` | Which years and statements a ULB has (test question 2) | `GET /mcp-data/availability` |
| `get_statement` | Every line item of one statement, current and previous year (Q1) | `GET /mcp-data/statement` |
| `get_line_item_trend` | One line item across years, e.g. grants (Q3) | `GET /mcp-data/line-item-trend` |
| `find_ulbs_by_line_item` | ULBs above a threshold, e.g. property tax > ₹50 crore (Q4) | `GET /mcp-data/line-item-across-ulbs` |
| `get_source_pdf` | Link to the source PDF (Q5) | `GET /mcp-data/source-pdf` |
| `find_ulbs` | ULBs by name, state, type or population, with their profile | `GET /cf-data/ulbs` |
| `get_ulb_profile` | One ULB's profile and its years of financial data | `GET /cf-data/ulb-profile` |
| `list_states` | States and how many ULBs each has | `GET /cf-data/states` |
| `list_finance_heads` | Standard heads of account and the derived totals | `GET /cf-data/heads` |
| `get_ulb_finances` | All heads and totals of one ULB for one year | `GET /cf-data/finances` |
| `get_finance_trend` | One head or total across years | `GET /cf-data/trend` |
| `rank_ulbs` | Top/bottom ULBs, thresholds, per capita, state sums | `GET /cf-data/rank` |

The model uses the standardised data by default, and the digitized statements
when asked for a statement, a printed line item or the PDF.

### Standardised data rules (working assumptions, for product review)

- Amounts are in rupees; each also comes in crore.
- 3-digit codes are main heads. 5-digit codes are parts of them (11001 Property
  Tax is part of 110 Tax Revenue), so totals add only 3-digit heads.
- `own_source_revenue` = 110 + 130 + 140 + 150. `total_revenue` = all revenue
  heads (100–180). `total_expenditure` = expense heads 200–280 (not 290 Transfer
  to Reserve Funds). `total_borrowings` = 330 + 331. Each answer shows its formula.
- A city name ("Mysuru", "Hubballi") matches older spellings too. When several
  ULBs match and only one is a Municipal Corporation, that one is used, and the
  answer says so.
- Test states (not published) are left out. Approval and review data is never returned.

PDF links point to `GET /mcp-data/pdf/{job_id}`, which streams the PDF from S3.
If `CITYFINANCE_PDF_BASE_URL` is set, PDFs from the CityFinance bucket link to
CityFinance itself.

## Access you need

| What | From | Rights |
| --- | --- | --- |
| Mongo user, e.g. `mcp_reader` | DB admin | `read` role on `cf_digitization`, and on the main CityFinance DB (`ulbs`, `states`, `ulbtypes`, `lineitems`, `ulbledgers`) |
| Secondary replica | DB admin | so `secondaryPreferred` reads stay off the primary |
| AWS credentials | DevOps | `s3:GetObject` on `S3_BUCKET` and `S3_BUCKET_CF` |

## Setup (Windows)

You need Python 3.10 or newer.

```bash
py -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt
cp .env.example .env   # then fill in Mongo, S3 and URLs
```

On macOS or Linux, use `.venv/bin/python` and change `command` in `.mcp.json`.

## Local data

Local MongoDB (`mongodb://localhost:27017/`) has no digitization tables by
default. Copy the test ULBs from dev with a read-only dev login:

```powershell
$env:DEV_MONGO_URI = "mongodb://<user>:<password>@<dev-host>/?authSource=admin"
.venv/Scripts/python.exe scripts/copy_from_dev.py --dry-run   # shows what it would copy
.venv/Scripts/python.exe scripts/copy_from_dev.py             # copies into local cf_digitization
```

By default it copies Mysuru, Hubballi-Dharwad, Shivamogga and Kalaburagi (all
years, including old name spellings) plus every ULB for 2022-23. Use `--ulb`
and `--year` to change that. It only reads from dev, copies only the fields the
data API uses, and refuses to run if source and target are the same database.
PDF links still need S3 read access.

## Run

1. Data API:

   ```bash
   .venv/Scripts/python.exe -m uvicorn data_api.main:app --host 127.0.0.1 --port 8000
   ```

   Check it at `http://127.0.0.1:8000/health` and `http://127.0.0.1:8000/docs`.

2. MCP server:
   - **Claude Code / Claude Desktop (local).** This project's `.mcp.json` starts
     `server.py` over stdio. Open Claude Code in this folder, approve the
     `cityfinance` server, and check it with `/mcp`.
   - **ChatGPT and claude.ai (remote).** Both need an HTTPS URL:

     ```bash
     MCP_TRANSPORT=streamable-http MCP_HOST=0.0.0.0 MCP_PORT=8765 .venv/Scripts/python.exe server.py
     ```

     Put it behind HTTPS and add `https://<host>/mcp` as a connector (ChatGPT:
     developer mode → Connectors; claude.ai: Settings → Connectors → Add custom
     connector). The data API's PDF links must also be reachable by users.

### Docker

`docker-compose.yml` runs both services from one image:

```bash
cp .env.example .env      # Mongo, S3, MCP_DATA_API_KEY, MCP_AUTH_TOKENS / MCP_ALLOWED_IPS
docker compose up -d --build
```

- The data API is reachable only inside the compose network, with `/docs` off.
- The MCP server listens on `127.0.0.1:8765` for an HTTPS reverse proxy on the same
  host (nginx, Caddy or a cloud load balancer); point the proxy at `/mcp`.
- `MONGO_URI` must name a host the containers can reach, not `localhost`.
- No `.env` is baked into the image; settings are read at run time.

CI (`.github/workflows/tests.yml`) runs the tests and builds the image on every push
to `main` and on pull requests.

### Access control (HTTP mode)

`server.py` wraps the HTTP endpoint in an access guard ([mcp_auth.py](mcp_auth.py)).
On a host other than `127.0.0.1`/`localhost` it will not start unless at least one of
these is set (or `MCP_ALLOW_UNAUTHENTICATED=1`):

- **`MCP_AUTH_TOKENS`**: requests must send `Authorization: Bearer <token>`, else 401.
  Give each client its own token so one can be revoked alone. Generate one with
  `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Works for clients
  that let you set a header: Claude Code (`claude mcp add --transport http cityfinance
  https://<host>/mcp --header "Authorization: Bearer <token>"`), Claude Desktop (via
  `npx mcp-remote https://<host>/mcp --header "Authorization: Bearer <token>"`), the
  Claude API's MCP connector (`authorization_token`) and scripts.
- **`MCP_ALLOWED_IPS`**: only these IPs/CIDRs may connect, else 403. Use this for
  claude.ai and ChatGPT connectors, which cannot send a static header: allow the
  provider's published outbound IP ranges (take them from the provider's docs) plus
  your office/VPN. Behind a reverse proxy, set `MCP_TRUSTED_PROXY_HOPS` to the number
  of proxies so the real client IP is read from `X-Forwarded-For`.

Both can be set at once: the IP check runs first, then the token. The stdio mode is
unaffected. Only expose the endpoint over HTTPS, or tokens travel in clear text.

## Tests

```bash
.venv/Scripts/python.exe -m pytest
```

They run against in-memory data, with no Mongo or S3.

## Settings

| Variable | Used by | Default |
| --- | --- | --- |
| `MONGO_URI` | data API | `mongodb://localhost:27017` |
| `MONGO_DB` | data API | `cf_digitization` |
| `MONGO_READ_PREFERENCE` | data API | `secondaryPreferred` |
| `AWS_REGION`, `S3_BUCKET`, `S3_BUCKET_CF` | data API | `ap-south-1`, empty, empty |
| `CITYFINANCE_PDF_BASE_URL` | data API | empty (PDF links go through the data API) |
| `CF_MONGO_URI`, `CF_MONGO_DB` | data API | `MONGO_URI`, `cityfinance` (locally `perfect_dev-25-06-03`) |
| `CITYFINANCE_ULB_PAGE_URL` | data API | empty; e.g. `https://cityfinance.in/<path>/{slug}` (also `{code}`, `{ulb_id}`) |
| `MCP_DATA_API_KEY` | both | empty (no key) |
| `DATA_API_DOCS` | data API | `1`; `0` hides `/docs`, `/redoc`, `/openapi.json` |
| `CITYFINANCE_DATA_API_URL` | MCP | `http://localhost:8000` |
| `MCP_TRANSPORT`, `MCP_HOST`, `MCP_PORT` | MCP | `stdio`, `127.0.0.1`, `8765` |
| `MCP_AUTH_TOKENS`, `MCP_ALLOWED_IPS` | MCP (HTTP) | empty, empty (required on a non-loopback host) |
| `MCP_TRUSTED_PROXY_HOPS` | MCP (HTTP) | `0` |
| `MCP_ALLOW_UNAUTHENTICATED` | MCP (HTTP) | unset; `1` allows a public host with no access control |

## Test questions

1. Show me Mysuru's Balance Sheet for FY 2022-23.
2. Which years and statements do we have digitized for Hubballi-Dharwad?
3. Show the 5-year trend of grants received by Shivamogga.
4. Which ULBs report property tax above ₹50 crore in 2022-23?
5. Give me the CityFinance PDF for Kalaburagi's 2020-21 AFS.

More, for any year with data:

- What is Mysuru's population, and how many wards does it have?
- Show Hubballi-Dharwad's own source revenue from 2015-16 to 2023-24.
- Top 10 Karnataka ULBs by total revenue in 2021-22.
- Which municipal corporations have the highest property tax per person in 2022-23?
- How many municipal corporations are there in Maharashtra?

Also try "Which rows have confidence below 0.8?" and an unrelated question.
Both should get the short "I can only answer questions about…" reply.
