# Testing the Karnataka market datasets after cloning

Use this guide to validate the market data **before testing the application**. Start with the small fixture tests, then verify a generated dataset or rebuild it from the original files.

The local dataset steps use Python's standard library. They do not require PostgreSQL, a running API/frontend, an OGD API key, or `Backend/.env`. They do not import prices into a database.

Commands below use **PowerShell**, run from the **repository root**: the folder containing `Backend`, `Datasets`, and `scripts`. If your terminal is inside `Backend`, run `cd ..` first.

## 1. Check the checkout

After cloning or pulling the intended GitHub branch, check Python and the required scripts:

```powershell
python --version
Test-Path scripts/audit_apmc.py
Test-Path scripts/standardize_karnataka.py
Test-Path scripts/verify_karnataka.py
Test-Path scripts/test_audit_apmc.py
Test-Path scripts/test_standardize_karnataka.py
```

Use Python **3.10 or newer**. Every `Test-Path` command should return `True`. If scripts are missing, confirm the branch contains the market-data changes before continuing.

**A GitHub checkout is not sufficient to reproduce the full historical dataset by itself.** `/Datasets/` is intentionally ignored by Git. Obtain the original dataset archive from the maintainer, or obtain a completed standardized bundle separately. This repository does not currently specify a download URL for that archive. The current-day OGD API is not a substitute for the historical CSVs and codebooks.

| What you have | Tests you can run |
| --- | --- |
| Repository scripts only | Small fixture tests in step 2 |
| A completed standardized bundle | Step 2, then bundle verification in step 3 |
| All original source files | Step 2, then the complete rebuild in step 4 |

## 2. Run the small dataset tests first

```powershell
python -B -m unittest discover -s scripts -p "test_*.py"
```

For the current version, expect **8 tests** and a final `OK`, with exit code `0`. Temporary fixture directories are normal. These tests check:

- Old/new column mappings and original name/identifier preservation.
- Missing values, zero values, invalid dates, and invalid numeric values.
- Unit precedence over generic codebook descriptions.
- Duplicate definitions, conflicting values, and potential source overlaps.
- Source-scoped identities when codes or names differ.
- Original-row lineage and directory references.
- Identical generated files across two fixture runs.
- Rejection of changed inputs and reuse of a nonempty output directory.

These tests use tiny artificial records. Passing them validates the processing rules; it does **not** validate the contents of the multi-gigabyte source files.

## 3. Verify an existing standardized bundle

If a completed bundle was supplied at `processed/karnataka`, run:

```powershell
python -B scripts/verify_karnataka.py processed/karnataka
```

Replace the last argument if the bundle is elsewhere. A complete bundle must include `manifest.json` and **all files declared in its `outputs` list**, including the compressed observations and original source rows. Copying just the market directory or price CSV is insufficient.

For the original audited snapshot, successful output includes:

```json
{
  "verified": true,
  "rows": 708964,
  "sources": {
    "old": 603696,
    "new": 104694,
    "snapshot": 574
  },
  "numeric_values_preserved": true,
  "lineage_one_to_one": true,
  "directory_references_valid": true,
  "output_hashes_verified": 11
}
```

The verifier checks output hashes, observation-to-source-row links, original source IDs, exact numeric preservation, directory references, and reconciliation of row and quality-flag counts. It reads compressed data one record at a time.

The verifier checks original **numeric** values against stored source rows. Unit mapping is covered by the fixture tests and must also be reviewed in the unit summaries below. A supplied bundle's manifest is not independent evidence of authenticity: use a trusted release/archive and, when available, compare the original files against the maintainer's audited hashes.

If the bundle is missing, continue with step 4. If a hash or reconciliation check fails, keep the failed bundle for investigation and obtain or rebuild a complete copy. Do not edit its manifest to force a successful result.

## 4. Rebuild and test the complete dataset

### Obtain the original files

For reproducing the existing baseline, preserve this exact layout and filenames:

```text
Datasets/
  9ef84268-d588-465a-a308-a864a43d0070 (1).csv
  doc_10300_20261029_11082501.pdf
  eNAM_Directory_20210720.pdf
  APMC_Arrivals_And_Prices__Old_Data_download/
    apmc-arrivals-and-prices-old-data.csv
    APMC_Arrivals_And_Prices__Old_Data_codebook.xlsx
  APMC_Arrivals_And_Prices__New_Source_download/
    apmc-arrivals-and-prices-new-source.csv
    APMC_Arrivals_And_Prices__New_Source_codebook.xlsx
```

The old/new CSVs total approximately **4.45 GB**. Allow additional space for the original reference files, generated outputs, and several GB of temporary database/sort files. Processing can take many minutes. The scripts stream CSVs and use temporary disk-backed SQLite; do not load the originals into a spreadsheet or read them entirely into memory.

The two PDFs are reference inventory items, not daily price observations. Including all seven files is required to reproduce the original archive's input manifest. Adding, removing or replacing files changes the input set.

### Check against the original audit, if supplied

If the maintainer provided the trusted baseline `audits/apmc/manifest.json`, compare its hashes **before generating a new audit**:

```powershell
$ErrorActionPreference = 'Stop'
$reference = Get-Content -LiteralPath audits/apmc/manifest.json -Raw | ConvertFrom-Json
foreach ($item in $reference) {
    $sourcePath = Join-Path 'Datasets' $item.path
    $actual = (Get-FileHash -LiteralPath $sourcePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $item.sha256_after) {
        throw "Original file differs from the audited baseline: $($item.path)"
    }
}
Write-Output 'All supplied original files match the trusted audit hashes.'
```

This is a baseline comparison. The audit's separate before/after hashes establish that files did not change **during that audit**, not that an unknown archive is authoritative. If you intentionally obtained a newer dataset, retain its provenance and create a new audit; do not claim that it matches the old baseline.

### Run audit, extraction and verification in order

Use new output directories to preserve previous results:

```powershell
$run = Get-Date -Format 'yyyyMMdd-HHmmss'
$auditDir = "audits/market-test-$run"
$bundleDir = "processed/market-test-$run"

python -B scripts/audit_apmc.py --datasets Datasets --output "$auditDir"
if ($LASTEXITCODE -ne 0) { throw 'Audit failed. Stop and investigate.' }

python -B scripts/standardize_karnataka.py --datasets Datasets --audit "$auditDir" --output "$bundleDir"
if ($LASTEXITCODE -ne 0) { throw 'Standardization failed. Stop and investigate.' }

python -B scripts/verify_karnataka.py "$bundleDir"
if ($LASTEXITCODE -ne 0) { throw 'Verification failed. Stop and investigate.' }
```

Expected results:

1. Audit finishes with a coverage report, per-column missing-value files, inventories, overlap/duplicate diagnostics, and unchanged input hashes.
2. Standardization finishes with source counts matching the audit, complete directories, source-row lineage, quality flags, and a completed manifest.
3. Verification prints `"verified": true` and reconciled counts.

The extractor refuses a nonempty output directory and refuses inputs that differ from its audit. On failure, investigate the reported issue and use another new directory for the next attempt. Keep originals unchanged; do not delete flagged source rows or fill missing prices merely to make checks pass.

Inspect the reports:

```powershell
Get-Content "$auditDir/coverage_report.txt"
Get-Content "$bundleDir/run_report.txt"
```

## 5. Review market coverage and units

The main files to inspect are:

| File | What to check |
| --- | --- |
| `market_directory.csv` | Source IDs, original name aliases/codes, date coverage, identity flags |
| `commodity_directory.csv` | Commodity identifiers, aliases and coverage |
| `market_crosswalk_candidates.csv` | Proposed name-based links requiring review |
| `commodity_crosswalk_candidates.csv` | Proposed commodity links requiring review |
| `price_observations.csv.gz` | Reporting dates, original values, standardized units and price-check flags |
| `source_rows.csv.gz` | Original selected rows, joined by `observation_id` |
| `quality_issues.csv.gz` | Every observation/flag combination |
| `observation_conflicts.csv` | Repeated payloads, duplicate keys and conflicting values |

For a newly generated bundle, list a few directory entries:

```powershell
Import-Csv "$bundleDir/market_directory.csv" |
    Select-Object -First 5 id, source_id, names_json, codes_json, first_date, last_date, rows, identity_flags |
    Format-List
```

For a supplied bundle, set `$bundleDir = 'processed/karnataka'` first.

Before comparing prices for a market:

1. Confirm its source identifier and original names/codes. Similar names alone are not an approved crosswalk.
2. Match commodity, variety, grade and reporting date.
3. Compare compatible price units only. Keep per-number, per-unit and per-bundle values separate from per-quintal prices.
4. Review failed price checks and other quality flags. Metadata warnings can exist even when price checks pass.
5. Check date coverage and freshness. Collection time does not make an old reporting date current.
6. Spot-check selected values against their original source rows and, where available, the corresponding official report. Automated consistency checks do not prove that a source reported the real-world price correctly.

## 6. Understand the current baseline

These expectations apply to the **original audited archive**, not every future download:

| Source | Karnataka observations | Source-specific market IDs | Reporting dates |
| --- | ---: | ---: | --- |
| Old | 603,696 | 291 | 2021-01-01 to 2025-10-26 |
| New | 104,694 | 160 | 2025-10-27 to 2026-05-31 |
| Snapshot | 574 | 68 | 2026-11-21 only |
| Total | 708,964 | 519 | Discontinuous coverage |

The 519 IDs are **not** 519 confirmed distinct physical markets. The old source has 160 distinct market-name labels but 291 source-scoped market IDs. Preserve those distinctions until reviewed.

| Price unit | Observations |
| --- | ---: |
| INR/quintal | 701,219 |
| INR/number | 6,070 |
| INR/unit | 1,018 |
| INR/bundle | 83 |
| Unknown | 574 |

Known quality findings:

- **706,947 observations pass** the implemented price checks; **2,017 fail** and remain preserved for review.
- There are 114 price-order violations, 1,329 missing maximum prices, 51 missing minimum prices, and 1,278 nonpositive minimum prices. These counts overlap; do not add them as distinct failed rows.
- The snapshot's 574 rows have unspecified price units.
- There are no supplied Karnataka observations from **2026-06-01 through 2026-11-20**, a 173-day gap.
- The audited duplicate/conflict groups are zero under the documented definitions. This does not prove that differently named or coded markets are different real-world entities.
- Original files, source identifiers and numeric values are preserved. Crosswalk candidates remain unapproved.

Passing tests means the processing and integrity checks succeeded. It does not establish complete daily coverage, approved market identities, current live prices, or readiness for forecasting/recommendations.

## Troubleshooting

| Symptom | Action |
| --- | --- |
| `scripts/...` does not exist | Confirm the correct branch and that the maintainer committed/pushed the scripts |
| `Datasets` is absent after cloning | Obtain the original archive separately; it is Git-ignored |
| Generated bundle is absent | Obtain a complete bundle or rebuild from the originals |
| `No dataset inputs found` or unexpected schema | Check the source archive, filenames and headers; do not rename an unrelated current-day export to imitate a historical file |
| `Datasets differ from the audited inputs` | Match the trusted archive, or audit the intentionally changed input set into a new directory |
| `Output directory is not empty` | Choose a new output directory |
| Output hash/lineage/count mismatch | Keep the failed artifacts and investigate/rebuild; do not edit hashes or expected counts |
| A test passes but rows have review flags | Expected: integrity and data-quality suitability are separate checks |
| Processing takes a long time | Check free disk space and wait for completion; the original CSVs are multi-gigabyte files |

## What comes after dataset validation

Application startup, database imports and live collection are separate stages. Once the dataset findings have been reviewed, use [README.md](README.md) for database/import/application steps and [MARKET_COLLECTION.txt](MARKET_COLLECTION.txt) for API credentials and scheduled live collection. Neither is needed for the dataset-only tests above.

## Maintainer checklist before sharing the GitHub branch

- Commit and push this guide, the dataset scripts, their tests, and `scripts/KARNATAKA_PIPELINE.txt`. Locally created/untracked files do not appear in another person's clone.
- Publish the approved source-archive location or a completed bundle location separately; this guide cannot supply an archive URL that is absent from the repository.
- If users should reproduce the original baseline, include its small trusted audit manifest/summary and explain which source archive they describe.
- Keep credentials and `.env` outside source control. Preserve `/Datasets/` as a local input directory.
- Record a new baseline when source files intentionally change, rather than treating historical counts as permanent assertions.
