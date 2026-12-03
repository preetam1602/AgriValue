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

Errors return stable `code` and localized `message` fields. `Accept-Language: kn` selects Kannada; English is the default. Validation errors use HTTP 400 and do not echo submitted values. OpenAPI exposes required input fields. Administrative CRUD, forecasts and recommendation engines remain outside this implementation; market queries and imports are described below.

## Validation

```powershell
python -m pytest -q
```

Tests apply the actual Alembic migration to isolated SQLite databases with foreign keys enabled, then check registration, encryption, language, token rotation/revocation, ownership, consent expiry/revocation, author attribution, OTP expiry/retry/lockout/replay, pending buyer denial, SMS failures, dates, residue limits and quantity conversion. SQLite tests do not validate PostGIS or PostgreSQL locking; those require a dedicated PostgreSQL/PostGIS test database and credentials. No live SMS delivery is claimed.

## Market-data storage and imports

Migration `0002` adds source-scoped `markets`, `commodities`, `varieties`, immutable
`price_observations`, `market_import_runs` and per-run `market_import_rows` lineage.
It adds no demo data and changes no account/harvest tables, endpoints, frontend or
configured crop choices. Admin APIs and recommendations remain separate work.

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

## Karnataka market queries

Public read-only routes under `/api/v1/market-data` use imported, completed bundles.
They do not contact upstream providers, seed data or change the frontend. An empty
database returns empty lists. IDs come from these directories, independently of the
harvest form's configured crop codes. All lists have `items`, `limit` (1–500,
default 100), `offset` and `has_more`, with deterministic ordering.

| GET route | Filters and behavior |
| --- | --- |
| `/markets` | Optional `district`, `source_id`, `crop_id`; Karnataka markets with observed records |
| `/crops` | Optional `market_id`, `district`, `source_id`; crops observed in the selected scope |
| `/varieties` | Required `crop_id`; optional `market_id`; varieties belonging to that crop |
| `/prices/latest` | Optional `market_id`, `crop_id`, `variety_id`, `grade`, `unit`, `district`, `source_id`; latest reporting day per compatible series |
| `/prices/history` | Required `market_id`, `crop_id`, `variety_id`, `grade`, `unit`; optional inclusive `start_date`, `end_date` |
| `/prices/compare` | Required `crop_id`, `variety_id`, nonempty known `grade`, `unit`; optional `origin` (default empty) and exact `reporting_date` |

Directory availability means observed in retained records, not current stock or
confirmation that a market is open. Directories return first/latest reporting dates
and identity quality flags; varieties flag an unknown variety. No cross-source
identity mapping is assumed. A crop from one source and a variety from another
returns no matches. Names and IDs remain source scoped.

Latest prices select the latest **reporting date per source, market, crop, variety,
grade, origin and price unit**, after resolving import corrections. They never use
collection/import time as the reporting date. Different units and origins remain
separate; unknown units remain visible in latest browsing. Invalid latest prices do
not fall back to an earlier valid report. Conflicting latest versions all survive.
History returns the currently authoritative versions for each reporting date, newest
first, without interpolation, daily averaging or filling gaps. Import-version audit
history remains in the database. Date filters exclude undated records.

Every price response includes exact decimal strings, reporting date/age, original
names, `price_checks_passed`, `quality_flags`, `comparison_eligible`, `source_verified`
and per-row `provenance` with original columns, file and payload hashes, source row
numbers, source IDs, import run and UTC import time. `as_of` is the UTC query time;
age uses the calendar date in IST. `stale_after_days` is a configurable query
threshold (0–3650, default 7); exceeding it sets `stale_reporting_date`. This is a
display policy, not an official reporting schedule. Future, missing-date,
unknown-variety/grade/unit, invalid-price, conflicting and failed-verification records
are ineligible for comparison. Stale historical prices remain comparable with the
stale flag and explicit reporting dates.

Comparisons hold crop, variety, grade, canonical unit and origin constant and keep
source identities separate. They return eligible records in `items` and ineligible
records in `excluded`, without ranking or averaging. Pagination applies to candidates
before exclusion; advance `offset` by `limit` even if `items` is empty.
`reporting_dates_differ` covers all candidate pages; supply `reporting_date` to
compare a single day. Missing grade is never a wildcard. No unit conversion or
assumed grade equivalence is performed.

Each returned price is revalidated against its retained original rows using the
importer's independent category, date, exact numeric, unit and checksum checks;
the reconstructed immutable version is compared with the stored query values.
A mismatch sets `source_verification_failed` and excludes it from comparison.
`source_verified` describes this retained-row check, not a fresh network fetch or
an authentication of the publisher. Original multi-gigabyte CSVs are not reread
on every API request.

Run `python -m pytest -q` from `Backend`. Query tests cover filtering, exact
compatibility, corrections, competing versions, duplicate lineage, newest invalid
reports, stale/unknown records, pagination and tampering. The optional
`test_queries_against_local_original_csv_records` test reads the first three
Karnataka rows directly from each original CSV identified by the local manifest,
imports an isolated sample bundle, and checks API prices/dates/provenance against
those original rows. It skips when local datasets are unavailable. This is sample
verification, not a full-dataset or PostgreSQL performance test; existing bundle
verification instructions are in `MARKET_DATASET_TESTING.md`.

## Monthly forecast evaluation

Recommendation input snapshots are documented in [RECOMMENDATION_INPUTS.txt](RECOMMENDATION_INPUTS.txt).
They reuse existing farms/harvests, require explicit provenance and effective dates,
and report missing inputs without ranking or publishing an option. Migration 0007
adds storage only; no operational crop/cost defaults are seeded.

The [full-lot calculator](CROP_CALCULATOR.txt) compares supported sell-now and
one-month storage inputs, with itemized net returns and dated cash constraints.
It issues rankings only, with explicit exclusions and no profit probability or
automatic storage recommendation.

Forecast evaluation is an offline command. Apply migration `0004` with
`python -m alembic upgrade head`, then run from `Backend`:

```powershell
python -m app.evaluate_forecasts --output ../audits/forecasts/new-evaluation.json
```

This evaluates the configured database's current successful observation versions,
stores an append-only evaluation batch and approved forecast points, and writes
a JSON report. Failed runs retain an error type and publish no partial results.
The input watermark, observation fingerprints, monthly target data, generation time
(UTC), engine source hash, model versions, policy and per-fold test predictions are
retained. PostgreSQL evaluation reads a repeatable snapshot. Original-row checks
reuse the market query verifier; no API training job is started by a GET request.

A standardized local bundle can also be evaluated without changing the configured
application database. Choose new file paths; the command refuses existing outputs:

```powershell
python -m app.evaluate_forecasts --bundle ../processed/karnataka --evaluation-db ../processed/forecast-evaluation.sqlite --output ../audits/forecasts/bundle-evaluation.json
```

The SQLite artifact stores the complete evaluation. Bundle outputs are checksum
verified, and each source row is independently checked against its canonical
identity, reporting date, unit and exact numeric values. A bundle artifact cannot
be served as an application forecast; import and evaluate the application database
to publish forecasts there. These commands do not install a scheduler.

Series keep source, market, crop, variety, grade, price unit and origin separate.
Unknown grades/varieties/units, invalid or conflicting prices and failed source
checks never become training values. One verified daily modal price is allowed
per date; ambiguous days are excluded. A monthly target is the median of daily
modal prices in a completed calendar month with at least five reporting days.
It is not an arrival-weighted transaction price. Incomplete current months are
excluded. Missing months remain missing; targets are never interpolated.

Data eligibility requires at least 36 calendar months of usable monthly history
and at most 20% missing months. Backtest folds independently enforce that rule
on training data. Additional history is needed to support selection, calibration
and a separate holdout; 36 months alone cannot justify publication. Thin months,
excluded records, source quality flags, coverage gaps and freshness are reported.
Only a series ending in the most recent completed month may publish a forecast.

The versioned model set is last-price, same-month-last-year, simple exponential
smoothing (`alpha=0.3`), and additive Holt–Winters with a 12-month seasonal period
(`alpha=0.3`, `beta=0.1`, `gamma=0.1`). Parameters are fixed in advance. Models
advance over missing months without treating predicted values as observations.
At each monthly origin, forecasts for horizons 1–6 use only earlier complete
months. The origin label denotes the training month, whose aggregate becomes
available after month end. Targets unavailable to any model are excluded from all
models so comparisons use identical dates. Unavailable folds remain visible in
the reduced sample counts; there is no fallback model score on different dates.

Model selection uses the 12 calendar months before the final 12-month test period.
The better baseline is chosen on selection MAE; a challenger must improve on it
by at least 5%. The model is then frozen for holdout assessment, with refitting at
each chronological origin. No alternative is selected after seeing holdout results.
Each model/horizon report includes MAE, RMSE, WAPE, scored target count, empirical
interval coverage, mean width, relative width and the 80% interval score.
Errors and widths stay in the series' own unit; incompatible series are not pooled.

Intervals use the finite-sample 80th percentile of absolute earlier forecast errors,
separately for each model and horizon, with at least 20 matured errors. An error
enters calibration only once its target month is available at the forecast origin.
These are empirical 80% prediction intervals; time dependence means nominal
coverage is not guaranteed. Point prices are model estimates, not asserted P50
quantiles, and interval bounds are not asserted exact P10/P90 quantiles.

The versioned publication policy requires at least nine selection and nine test
targets, nine calibrated test intervals, holdout WAPE at most 25%, coverage at
least 70% for nominal 80% intervals, and mean relative width at most 75%.
Challengers must also beat the selection-chosen baseline's holdout MAE by 5%
and have no worse interval score. A selected baseline is withheld if the other
baseline beats its test MAE by more than 5%. Final points/bounds must be positive,
finite, representable and sufficiently narrow. These are initial operational
thresholds, not an official standard or a significance test. Each horizon passes
independently; unsupported horizons store reasons and no forecast prices.

`GET /api/v1/market-data/forecasts/evaluations` reports the latest completed run's
eligibility, errors, interval results and withholding reasons. `GET
/api/v1/market-data/forecasts` returns only supported, current horizons, with
generation date, model version, training month, target month, unit and interval.
Both support `market_id`, `crop_id`, `variety_id`, `grade`, `unit`, `limit`, `offset`;
the forecast route also accepts `horizon_months`. New completed imports or an
engine code change require reevaluation. A newer completed evaluation that
withholds forecasts cannot fall back to an older supported run. Month rollover
hides outdated forecasts until the latest completed month is evaluated.

Backtests are retrospective on reporting dates using the latest supplied source
revisions. The datasets do not provide historical publication-time vintages, so
this does not claim a reconstruction of what was actually published on each
historical decision date. Evaluation supports price forecasting only; no trading
returns or storage recommendations are claimed. The frontend is unchanged.

The local bundle assessment on 2026-11-25 checked all 708,964 retained source rows
and found 10,297 distinct series, zero data-eligible series and zero publishable
forecasts. The 6,150 old-source series have missing grades; the 3,573 new-source
series have at most eight usable monthly observations; the 574 snapshot series
have unknown price units. Error and interval metrics are unavailable because no
series qualified for backtesting. See the committed
[assessment summary](../audits/forecasts/karnataka-summary-v1.json).
The full per-series report and persisted SQLite evaluation are local ignored
artifacts at `processed/karnataka-forecast-evaluation-v1.json` and
`processed/karnataka-forecast-evaluation-v1.sqlite`; they do not publish anything
to the configured application database.

For full historical import/replay validation, real one-shot update attempts,
controlled recovery drills, detailed crop/market/series coverage exports and
operating/recovery commands, see [MARKET_OPERATIONS.txt](MARKET_OPERATIONS.txt).
The local acceptance results and coverage artifact locations are recorded in
[audits/operations/RESULTS.txt](../audits/operations/RESULTS.txt).

### Nearby market filtering

`GET /api/v1/market-data/markets` accepts paired `latitude` and `longitude`
and optional `radius_km` (default 5, greater than zero and at most 50).
Without coordinates it retains ordinary all-market browsing; a radius without
coordinates is rejected. Coordinates and radius must be finite.

Nearby lookup reads `coordinates_json` from imported market directory details,
with support for direct latitude/longitude metadata. It uses one distinct valid
pair per market; conflicting or missing pairs are excluded. Haversine distances
are in kilometres, inclusive of the radius boundary, ordered by distance then
market ID before pagination. Source IDs remain independent.

Nearby responses include `distance_km` on items and `radius_km`, `total_markets`,
`markets_with_coordinates`, `markets_without_coordinates` for the full directory
matching district/source/crop filters. These distinguish missing imports, missing
coordinates and no markets in range. Location search uses stored metadata only;
it does not call a third-party geocoder.

### Maintained directory availability

Migration `0005` adds `market_current_observations`, `market_availability` and
`market_read_model_state`, and backfills existing successful import history.
Migration `0006` initializes PostgreSQL statistics for import runs, maintained
observations and availability. Successful imports and rebuilds refresh those
statistics; request handlers do not run maintenance. Existing indexes are retained
because the measured covering-index candidate showed no consistent benefit.
Market/crop/variety directories read the compact availability table, avoiding
history ranking and JSON reads on each request. Coverage is grouped by source,
market, crop, variety, state and district; NULL labels/dates remain distinct.
Only the latest successful appearance of each record key contributes, retaining
all conflicting versions tied in its winning run. State and district filtering
therefore cannot resurrect obsolete versions.

Both historical imports and live collection publish winners and availability
atomically with successful completion. Missing keys in a newer import remain
current, skipped replays do not republish, and genuine reverts reuse retained
versions. Imports refresh only touched record keys and affected market summaries.
Price lists and original-source verification keep their existing retrieval path.
Historical observations and raw lineage are never deleted by read-model upkeep.

Before deploying this application version, stop old import/collector writers,
back up the database, then run from `Backend`:

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m app.market_read_model status
```

The migration includes the backfill; no reimport is needed. Start the updated
application and writers after it succeeds. Do not leave old writer processes
running after migration: they do not maintain these new tables. Allow a rollout
window for the one-time full-history backfill. See
[MARKET_READ_MODEL.txt](MARKET_READ_MODEL.txt) for rebuild, locking, rollback and
validation details. PostgreSQL evidence is under `audits/performance/`.

### Pagination

Price latest/history/comparison endpoints retain limit/offset compatibility and
also accept `pagination=cursor`. Continue with `next_cursor`; keep `page_cursor`
tokens for Previous. Completed imports/rebuilds invalidate outstanding market
cursors with `409 CURSOR_STALE`; reload to start a new walk.

Farms, harvests, residues and consents now default to bounded 100-row pages
(maximum 500). Legacy array responses expose continuation headers; cursor mode
returns an envelope. The frontend uses those envelopes and explicit navigation
or load-more controls. See [PAGINATION.txt](PAGINATION.txt) for ordering,
authorization, compatibility and import-boundary behavior.
