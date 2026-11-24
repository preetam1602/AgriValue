# AgriValue backend — Step 1

Implements **Step 1 — Accounts and harvest records** from `Docs/implementation (1).md`, following FSD sections 3, 4.1, 4.2 and 7 and SDD sections 4, 5 and 8. All implementation files are under `Backend`. Source documents are unchanged.

In development, an empty `PILOT_DISTRICTS` setting allows farmers to enter their district manually and save farms and harvests. The reference-data response exposes `allow_manual_district` so the form can show a text field. Configured district lists still apply when present; production continues to require configured pilot districts. Farm coordinates, area, crop, quantity and date validation still apply.

## Setup (PowerShell, from Backend)

The farmer form uses `POST /api/v1/harvest-records` to save a complete record in one transaction. Supply harvest details plus either a nested `farm` object or an existing `farm_id`. The response contains `farm` and `harvest`; the saved harvest immediately appears in `GET /api/v1/harvests` for subsequent operations. Failed validation or a database write failure creates no partial farm record. Existing farm and harvest endpoints remain available for API compatibility.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python -c "import secrets; from cryptography.fernet import Fernet; print('JWT_SECRET=' + secrets.token_urlsafe(48)); print('LOOKUP_SECRET=' + secrets.token_urlsafe(48)); print('ENCRYPTION_KEY=' + Fernet.generate_key().decode())"
```

Put the generated values in `.env`. Set `DATABASE_URL` to a dedicated PostgreSQL database with PostGIS available. The initial migration enables PostGIS, creates the Step 1 tables and inserts the six role names. It creates no user, farm, harvest, price or facility demo records. The database migration account needs permission to enable PostGIS, or a database administrator must enable it first.

Set `PILOT_DISTRICTS` to a JSON array of the approved pilot districts. Set `CROPS` to a JSON object keyed by the approved crop code. Each crop entry requires `active`, `varieties` and `grades`; bag conversion additionally requires `bag_weight_kg`. Optional `high_quantity_qtl_per_acre` enables the farm-area warning. These settings are supplied by the operator for Step 1; crop reference tables and administrative management belong to Step 2. No region, variety, grade, bag weight or yield threshold is invented or seeded here.

`MAX_FARM_ACRES=100` and `MAX_STORAGE_MONTHS=6` are configurable FSD placeholders. OTP resend cooldown is configurable, initially 60 seconds. Money is INR, capacities and stored quantities are quintals, and original quantity and area inputs are preserved. Decimal response fields are strings to preserve precision.

In development, an empty `CROPS` setting loads `app/development_crops.json` to populate the harvest dropdowns. Its generic variety categories and A/B/C labels are development choices, not official grading standards. No bag weights or yield thresholds are assumed. Explicit `CROPS` settings take precedence; production and tests do not use this fallback. Restart the backend after changing configuration. Production still requires the operator's approved crop, variety and grade list.

```powershell
python -m alembic upgrade head
python -m uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000/docs` for the API demonstration.

Farm location capture can fill district and village through authenticated
`POST /api/v1/location/reverse`. It sends coordinates to OpenStreetMap Nominatim
only after the user requests location capture. Names can be corrected manually;
detected districts do not expand the approved pilot list. Provider errors leave
manual entry available. `GEOCODING_URL` can point to a compatible reverse endpoint
(default: `https://nominatim.openstreetmap.org/reverse`). Responses are cached in
memory (512 entries); PostgreSQL advisory locking and a one-second gap serialize
uncached requests across workers sharing the database. Separate deployments
sharing a provider must use a shared rate limiter or their own geocoding service.
Production proxies should not log location request bodies.

### Storage capacity warning

The harvest form also checks quantity against the new or saved farm's storage
capacity after converting kg, tonnes or bags to quintals. If quantity exceeds
capacity, an inline warning shows the excess and requires acknowledgement before
the form is saved. Editing the farm, crop, quantity, unit or storage capacity
clears that acknowledgement. Equal quantities do not warn; zero storage warns
for any positive harvest. Farmers can still record the harvest and plan a sale
or extra storage. The API returns `QUANTITY_EXCEEDS_STORAGE` on create/update
and rechecks it on harvest list/detail reads using current farm capacity. The
API warning does not reject the record. This is a per-harvest check against
total recorded capacity, not an inventory occupancy calculation.

### Vehicle capacity without a transport provider

The harvest form calculates capacity locally without a transport API or key.
Farmers can enter a known load in kg/quintals, enter the number of bags per
trip and each bag's weight, or choose **Arrange transport later**. No vehicle
model capacities, availability or prices are assumed. Confirm the usable load
with the vehicle owner; straw can fill a vehicle before reaching its weight limit.

The form converts the entered load to quintals and estimates whole trips for
the harvest quantity. Calculations run in the browser. Unknown capacity is saved
as 0 (the existing schema's sentinel) and displayed as unknown; it never implies
zero trips. Saving still uses the application's normal harvest endpoint.
`POST /api/v1/harvest-records` accepts optional `vehicle_capacity_qtl`, updating
the authorized farm in the same transaction as the harvest. The original kg/bag
inputs are form helpers; the stored value is normalized quintals. No migration
is needed. Previously saved farm capacities remain editable.

Farm location capture and address lookup continue independently. Coordinates
are saved with the farm but are not sent to a transport provider. Transport
quotations and recommendation pricing are not included in this capacity helper.

For local development on PostgreSQL without PostGIS installed, use
`python -m alembic -x skip_postgis=true upgrade head` instead of the normal
migration command. This option requires `ENVIRONMENT=development`; the current
Step 1 tables use numeric coordinates, not spatial types. Install and enable
PostGIS before adding spatial features or deploying to production. Missing
tables (including `otp_states`) cause API requests to fail, so complete the
migration before requesting an OTP.

## OTP and security

- Explicit development demo mode (`ENVIRONMENT=development`, `SMS_MODE=demo`) returns `demo_otp` in the OTP request response. It never prints OTPs or phone numbers. Production configuration rejects demo mode.
- No SMS provider was identified in the documents. The HTTP adapter expects a configured HTTPS service accepting `{phone, otp, expires_in_seconds}` with bearer `SMS_TOKEN`; a successful HTTP response means accepted delivery. Configure a compatible provider adapter before real use. Errors return `OTP_FAILED` without exposing provider payloads.
- OTPs are six digits, expire after five minutes, and can be used once. Three wrong attempts exhaust one OTP. Five failures across OTPs in a rolling one-hour window lock the phone for one hour; requesting a new OTP does not reset failures. PostgreSQL row and advisory locks serialize OTP changes across API processes.
- Access JWTs expire after 15 minutes. Opaque refresh tokens expire after seven days and are stored only as keyed hashes. Refresh rotates the token; logout revokes the supplied refresh token. Existing access tokens expire normally after logout.
- Names and phones are encrypted using Fernet. Phone lookup and OTP/token verification use keyed hashes. Profile responses omit phone numbers; audit rows contain IDs and action codes, without names, phones or tokens. Keep keys outside version control and retain the encryption key securely to read existing data.
- Production rejects HTTP. Terminate TLS at the reverse proxy and configure Uvicorn `--proxy-headers --forwarded-allow-ips` for only the trusted proxy addresses. Do not log request bodies, authorization headers or query strings containing personal data at the proxy. Use encrypted database storage/volumes and TLS (`sslmode=verify-full` with the appropriate CA) for remote PostgreSQL connections.
- Registration cannot assign the admin role. Buyer/logistics registration creates pending accounts. Role management and verification operations are Step 2.

## Routes and acceptance flow

All application routes are under `/api/v1`.

1. `POST /auth/otp/request` with `phone`, `language` (`en` or `kn`) and optional `role` (default `farmer`). `POST /auth/otp/verify` with `phone` and `otp` returns tokens. Use the access token with the Swagger **Authorize** button.
2. `GET/PUT /me` reads or changes `name` and `language`. `POST /auth/refresh` rotates a `refresh_token`; authenticated `POST /auth/logout` revokes it.
3. `POST/GET /farms`, `GET/PUT /farms/{id}` manage farm location, area, storage and vehicle capacities. Farmers own their farms. Advisors specify `owner_id` and need active consent.
4. `POST/GET /harvests`, `GET/PUT /harvests/{id}` manage crop, variety, grade, quantity, harvest/sale dates and optional cash need/deadline. Supported quantity units: `kg`, `qtl`, `tonne`, `bags`. High-quantity warnings require resubmission with `confirm_high_quantity=true`; the saved response retains `HIGH_QUANTITY_FOR_AREA` in `warnings`.
5. `POST/GET /harvests/{id}/residues`, `GET/PUT /residues/{id}` manage residue type, optional moisture, measured recoverable quantity and kept quantity. Kept quantity cannot exceed recoverable quantity. Automatic residue estimation belongs to Step 4.
6. Farmer `POST /me/consents` with `advisor_id` and timezone-aware `expires_at` grants access; `GET /me/consents` lists grants and `DELETE /me/consents/{id}` revokes one. Only owners can grant/revoke consent. Expired or revoked consent immediately removes advisor access on subsequent requests. Entry and update user IDs are recorded.
7. Sign in as a second farmer or buyer and request the first farmer's farm, harvest or residue: expect `403 FORBIDDEN`. Lists include only accessible records. Admin accounts have read-only record access under the FSD permission table; optional FPO membership access is not implemented in Step 1.

Errors return stable `code` and localized `message` fields. `Accept-Language: kn` selects Kannada; English is the default. Validation errors use HTTP 400 and do not echo submitted values. OpenAPI exposes required input fields. Market browsing APIs, administrative CRUD, forecasts and recommendation engines remain outside this implementation; market-data storage and offline imports are described below.

## Validation

```powershell
python -m pytest -q
```

Tests apply the actual Alembic migration to isolated SQLite databases with foreign keys enabled, then check registration, encryption, language, token rotation/revocation, ownership, consent expiry/revocation, author attribution, OTP expiry/retry/lockout/replay, pending buyer denial, SMS failures, dates, residue limits and quantity conversion. SQLite tests do not validate PostGIS or PostgreSQL locking; those require a dedicated PostgreSQL/PostGIS test database and credentials. No live SMS delivery is claimed.

## Market-data storage and imports

Migration `0002` adds source-scoped `markets`, `commodities`, `varieties`, immutable
`price_observations`, `market_import_runs` and per-run `market_import_rows` lineage.
It adds no demo data and changes no account/harvest tables, endpoints, frontend or
configured crop choices. Market browsing, admin APIs and recommendations remain
separate work.

From `Backend`, with the existing environment and database configured:

```powershell
python -m alembic upgrade head
python -m app.import_market_data ../processed/karnataka
```

The existing development-only `-x skip_postgis=true` option still applies when
bootstrapping PostgreSQL without PostGIS. The importer never creates tables or
silently migrates a configured database. It uses the installed SQLAlchemy stack;
no new dependencies are required. `--batch-size` accepts 1–5000 (default 1000).
The input is a completed version-1 standardization bundle, including its manifest,
directories, compressed observations and original source rows. Run
`scripts/standardize_karnataka.py` from the repository root to build a new bundle.

Identical manifest/files produce a `skipped` attempt linked to the first completed
run; no directories, varieties, observation versions or row links are duplicated.
All declared output hashes are checked even for skipped attempts. A changed bundle
gets a new run. Unchanged rows reuse their existing observation versions, with new
per-run provenance links. Concurrent imports serialize using a PostgreSQL
transaction advisory lock (or SQLite immediate write transaction); a partial unique
index also permits only one completed run per bundle fingerprint.

Observation identity is source + market ID + commodity ID + normalized variety +
date + grade + origin + price unit. Changing prices or other source payload under
that identity appends a version. Neither file-row positions nor the old source's
index-like `id` are treated as stable observation identity. Versions hash the
standardized payload and original columns excluding that index, so a source-file
reorder or index change alone adds lineage, not a duplicate price version. Raw source
IDs, file hashes, record numbers and all original columns remain on each run's row.
Original names, unit labels, coordinates and other source metadata remain in the
standardized JSON and raw rows. Every completed run also saves its full directory
snapshot; live directory metadata reflects the last committed supplied snapshot.
Varieties are scoped to commodities and retain their observed original names.

`app.import_market_data.latest_observations()` returns a SQLAlchemy select for each
key's latest successful appearance, ordered by completion time with run ID as a
tie-breaker. It returns all competing versions when the latest run itself contains
conflicts. Replaying an older, already imported bundle cannot undo a correction.
A genuinely new source revision reverting a price reuses the earlier version and
records the revert in its run links. Absence from a later bundle does not delete
history or imply a source tombstone. Date, unit, variety, grade or identity changes
create different keys; no unverified cross-key correction link is invented.

The importer independently validates file hashes, original-to-canonical numeric
equality, date/category mappings, source IDs, lineage and directory references.
Prices are PostgreSQL `NUMERIC(24,8)`; values outside that exact representation fail
the import rather than being rounded. Original strings are always retained.
Per-quintal, per-number, per-unit and per-bundle prices stay separate; arrivals keep
tonnes, numbers and bundles. No conversions or replacement prices are invented.
Unknown units are SQL NULL with review flags, including the snapshot's unspecified
price unit. Nonpositive, missing or misordered source prices remain stored with
failed price checks; database constraints prohibit unsupported canonical units and
claimed valid prices with missing/nonpositive/misordered values. A passing price
check is not an approved market identity, freshness or recommendation eligibility.

Within-run identical payloads share a version but retain each source row and get
`duplicate_in_run`; conflicting versions under one key get `conflicting_in_run`.
Run statistics report duplicate excess rows, conflicting keys, units and counts by
source. Do not aggregate competing rows without reviewing these flags.
Observed rows must match every source's extraction count and the manifest's source
and price-check counts; database rows must equal inserted + reused versions. All
data changes commit together. Failure rolls them back and retains a `failed` run
with error type and, for validation failures, a short diagnostic. A killed process
can leave a `running` attempt; its uncommitted data rolls back, and a retry is safe.
There is no automatic purge or deletion of missing source records.

Tests use real migrations and tiny bundles built by the actual standardization
pipeline, covering repeated/concurrent imports, corrections/reverts, duplicate and
conflicting rows, bad units/precision/checksums/lineage/counts, rollback, schema
constraints and migration upgrade/downgrade. PostgreSQL locking and numeric storage
still require a PostgreSQL integration environment; SQLite is not equivalent proof.

## Scheduled official price collection

Migration `0003` and `app.collect_market_prices` add a paginated OGD/AGMARKNET
collector with bounded retries, rate-limit cooldowns, durable daily IST scheduling,
shared worker leases and collection/import logs. Reporting dates remain separate
from UTC collection time; failed collections preserve the last successful data.
Personal API credentials belong in ignored `.env` or service secrets. See
[MARKET_COLLECTION.txt](MARKET_COLLECTION.txt) for official sources, exact key
setup, configuration, one-shot/worker commands and the Windows Task Scheduler
template. No live authenticated fetch or installed scheduler is implied.
