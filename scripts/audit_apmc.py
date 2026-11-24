"""Read-only Karnataka APMC audit. Python 3.10+, standard library only.

Run from any directory: python scripts/audit_apmc.py
CSV rows are streamed, Karnataka comparison records are spooled to temporary
SQLite on disk, and original inputs are hashed before and after processing.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import itertools
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile


MISSING = {'', 'na', 'n/a', 'nan', 'null', 'none'}
NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
SPECS = {
    'old': dict(date='report_date', state='state_name', district='district_name',
                market='market_center', market_code='market_code', commodity='commodity',
                variety='variety', detail='origin', arrival='arrivals_tonnes',
                arrival_unit='arrivals_unit', prices=['min_price', 'max_price', 'modal_price'],
                price_unit='price_unit'),
    'new': dict(date='date', state='state_name', district='district_name',
                market='market_center_name', market_code='market_center_code', commodity='commodity_name',
                variety='variety', detail='grade', arrival='arrival_quantity',
                arrival_unit='arrival_units', prices=['min_price', 'max_price', 'modal_price'],
                price_unit='price_unit'),
    'snapshot': dict(date='Arrival_Date', state='State', district='District',
                     market='Market', commodity='Commodity', variety='Variety', detail='Grade',
                     prices=['Min_x0020_Price', 'Max_x0020_Price', 'Modal_x0020_Price']),
}


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def pack(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def norm(value):
    return ' '.join(value.strip().casefold().split())


def missing(value):
    return norm(value) in MISSING


def parse_date(value):
    try:
        if '/' in value:
            return datetime.strptime(value.strip(), '%d/%m/%Y').date().isoformat()
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        return ''


def numeric(value):
    if missing(value):
        return None
    try:
        n = Decimal(value)
        return n if n.is_finite() else None
    except InvalidOperation:
        return None


def codebook(path):
    """Read every sheet, preserving cell columns, without Excel dependencies."""
    with zipfile.ZipFile(path) as z:
        strings = []
        if 'xl/sharedStrings.xml' in z.namelist():
            strings = [''.join(n.itertext()) for n in
                       ET.fromstring(z.read('xl/sharedStrings.xml')).findall('m:si', NS)]
        sheets = {}
        for name in sorted(z.namelist()):
            if not re.fullmatch(r'xl/worksheets/sheet\d+\.xml', name):
                continue
            rows = []
            for row in ET.fromstring(z.read(name)).findall('.//m:sheetData/m:row', NS):
                values = []
                for cell in row.findall('m:c', NS):
                    letters = re.match('[A-Z]+', cell.attrib['r'])[0]
                    col = 0
                    for letter in letters:
                        col = col * 26 + ord(letter) - 64
                    while len(values) < col:
                        values.append('')
                    v = cell.find('m:v', NS)
                    inline = cell.find('m:is', NS)
                    value = v.text if v is not None else ''.join(inline.itertext()) if inline is not None else ''
                    values[col - 1] = strings[int(value)] if cell.get('t') == 's' else value
                rows.append(values)
            sheets[name] = rows
        return sheets


def export_csv(path, header, rows):
    with path.open('w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)


def query_csv(db, out, name, sql, params=()):
    cursor = db.execute(sql, params)
    export_csv(out / name, [c[0] for c in cursor.description], cursor)


def scan(path, source, db, out):
    spec = SPECS[source]
    counts = Counter()
    states = Counter()
    nulls = Counter()
    blanks = Counter()
    sentinels = Counter()
    units = Counter()
    dimensions = {x: Counter() for x in ('district', 'market', 'commodity', 'variety', 'detail')}
    dates = Counter()
    date_cache = {}
    first = last = ''
    ka_first = ka_last = ''
    batch = []
    with path.open(encoding='utf-8-sig', newline='') as f:
        reader = csv.reader(f, strict=True)
        header = next(reader)
        if len(set(header)) != len(header):
            raise ValueError(f'Duplicate headers: {path}')
        ix = {c: i for i, c in enumerate(header)}
        required = [v for v in spec.values() if isinstance(v, str)] + spec['prices']
        if any(c not in ix for c in required):
            raise ValueError(f'Unexpected schema: {path}: {header}')
        state_i, date_i = ix[spec['state']], ix[spec['date']]
        for line, row in enumerate(reader, 2):
            counts['total_rows'] += 1
            if len(row) != len(header):
                counts['malformed_rows'] += 1
                continue
            state = row[state_i]
            states[state] += 1
            raw_date = row[date_i]
            if raw_date not in date_cache:
                date_cache[raw_date] = parse_date(raw_date)
            day = date_cache[raw_date]
            if day:
                first = min(first, day) if first else day
                last = max(last, day)
            else:
                counts['invalid_or_missing_dates_all_states'] += 1
            if norm(state) != 'karnataka':
                continue
            counts['karnataka_rows'] += 1
            if day:
                dates[day] += 1
                ka_first = min(ka_first, day) if ka_first else day
                ka_last = max(ka_last, day)
            else:
                counts['invalid_or_missing_dates_karnataka'] += 1
            for c, value in zip(header, row):
                if not value.strip():
                    blanks[c] += 1
                elif norm(value) in MISSING:
                    sentinels[c] += 1
                if missing(value):
                    nulls[c] += 1
            values = {k: row[ix[spec[k]]].strip() for k in dimensions}
            for k, value in values.items():
                dimensions[k][value] += 1
            for kind in ('arrival_unit', 'price_unit'):
                value = row[ix[spec[kind]]].strip() if kind in spec else '(not supplied)'
                units[kind, value] += 1
            prices = [numeric(row[ix[c]]) for c in spec['prices']]
            for c, n in zip(spec['prices'], prices):
                if n is None and not missing(row[ix[c]]):
                    counts[f'invalid_numeric:{c}'] += 1
                if n is not None and n < 0:
                    counts[f'negative:{c}'] += 1
                if n == 0:
                    counts[f'zero:{c}'] += 1
            if all(n is not None for n in prices):
                counts['complete_price_triplets'] += 1
                if not prices[0] <= prices[2] <= prices[1]:
                    counts['price_order_violations'] += 1
            if 'arrival' in spec:
                n = numeric(row[ix[spec['arrival']]])
                if n is None and not missing(row[ix[spec['arrival']]]):
                    counts['invalid_arrival_numeric'] += 1
                if n is not None and n < 0:
                    counts['negative_arrivals'] += 1
                if n == 0:
                    counts['zero_arrivals'] += 1
            # Raw logical key retains source spelling/case and grade OR origin.
            logical = pack([day or raw_date, values['district'], values['market'],
                            values['commodity'], values['variety'], values['detail']])
            # Cross-source candidate key deliberately excludes grade/origin:
            # different concepts, and grade is unavailable in the old source.
            market = re.sub(r'\s+apmc$', '', norm(values['market']))
            key_parts = [day, norm(values['district']), market,
                         norm(values['commodity']), norm(values['variety'])]
            eligible = bool(day) and all(not missing(v) for v in key_parts[1:])
            cross = pack(key_parts) if eligible else None
            full = hashlib.sha256(pack(row).encode()).digest()
            payload = hashlib.sha256(pack([v for c, v in zip(header, row) if c != 'id']).encode()).digest()
            price = pack([str(n.normalize()) if n is not None else None for n in prices])
            code = row[ix[spec['market_code']]].strip() if 'market_code' in spec else ''
            batch.append((source, line, day, values['district'], values['market'], code,
                          values['commodity'], values['variety'], values['detail'],
                          logical, cross, full, payload, price))
            if len(batch) >= 10000:
                db.executemany('INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', batch)
                batch.clear()
        if batch:
            db.executemany('INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', batch)
    db.commit()
    export_csv(out / f'{source}_missing_values.csv',
               ['column', 'karnataka_rows', 'blank_or_whitespace', 'null_sentinel', 'missing_total', 'missing_percent'],
               ((c, counts['karnataka_rows'], blanks[c], sentinels[c], nulls[c],
                 round(100 * nulls[c] / counts['karnataka_rows'], 6) if counts['karnataka_rows'] else '') for c in header))
    export_csv(out / f'{source}_daily_coverage.csv', ['date', 'rows'], sorted(dates.items()))
    export_csv(out / f'{source}_states.csv', ['state_raw', 'rows'], sorted(states.items()))
    for dim, counter in dimensions.items():
        export_csv(out / f'{source}_{dim}_labels.csv', [dim, 'rows'], sorted(counter.items()))
    result = dict(source=source, columns=header, counts=dict(counts),
                  all_states_date_range=[first, last], karnataka_date_range=[ka_first, ka_last],
                  distinct_reporting_dates=len(dates),
                  missing_by_column=dict(nulls),
                  distinct_nonmissing_labels={k: sum(not missing(v) for v in vs) for k, vs in dimensions.items()},
                  units=[dict(kind=k, label=v, rows=n) for (k, v), n in sorted(units.items())])
    print(f'{source}: {counts["total_rows"]:,} rows; Karnataka {counts["karnataka_rows"]:,}', flush=True)
    return result


def analyze(db, out, sources):
    print('Building disk-backed comparison indexes...', flush=True)
    db.executescript('CREATE INDEX cross_idx ON records(cross_key,source);'
                     'CREATE INDEX source_idx ON records(source);')
    for result in sources:
        s = result['source']
        dup = {}
        for label, col in [('exact_including_id', 'full_hash'), ('exact_excluding_id', 'payload_hash'),
                           ('logical_key', 'logical_key')]:
            row = db.execute(f'SELECT count(*),coalesce(sum(n-1),0),coalesce(sum(n),0) FROM '
                             f'(SELECT count(*) n FROM records WHERE source=? GROUP BY {col} HAVING count(*)>1)', (s,)).fetchone()
            dup[label] = dict(groups=row[0], excess_rows=row[1], rows_in_groups=row[2])
        result['duplicates'] = dup
        query_csv(db, out, f'{s}_duplicate_keys.csv',
                  'SELECT logical_key,count(*) AS rows,min(line) AS first_csv_record,max(line) AS last_csv_record,'
                  'count(DISTINCT payload_hash) AS distinct_payloads FROM records WHERE source=? '
                  'GROUP BY logical_key HAVING count(*)>1 ORDER BY rows DESC,logical_key', (s,))
        for dimension, cols in [('markets', 'district,market,market_code'),
                                ('commodities', 'commodity'), ('varieties', 'commodity,variety'),
                                ('series', 'district,market,commodity,variety')]:
            query_csv(db, out, f'{s}_{dimension}_coverage.csv',
                      f'SELECT {cols},count(*) AS rows,min(nullif(day,\'\')) AS first_date,'
                      f'max(nullif(day,\'\')) AS last_date,count(DISTINCT nullif(day,\'\')) AS reporting_days '
                      f'FROM records WHERE source=? GROUP BY {cols} ORDER BY {cols}', (s,))
        query_csv(db, out, f'{s}_monthly_coverage.csv',
                  "SELECT substr(day,1,7) AS month,count(*) AS rows,count(DISTINCT day) AS reporting_days "
                  "FROM records WHERE source=? AND day<>'' GROUP BY month ORDER BY month", (s,))
    overlaps = []
    for a, b in itertools.combinations([r['source'] for r in sources], 2):
        db.execute('DROP TABLE IF EXISTS matched')
        db.execute('CREATE TEMP TABLE matched AS SELECT cross_key FROM records WHERE source=? '
                   'AND cross_key IS NOT NULL INTERSECT SELECT cross_key FROM records WHERE source=? '
                   'AND cross_key IS NOT NULL', (a, b))
        db.execute('CREATE INDEX IF NOT EXISTS temp.matched_idx ON matched(cross_key)')
        n = db.execute('SELECT count(*) FROM matched').fetchone()[0]
        common_days = db.execute("SELECT count(*) FROM (SELECT day FROM records WHERE source=? AND day<>'' "
                                 "INTERSECT SELECT day FROM records WHERE source=? AND day<>'')", (a, b)).fetchone()[0]
        matching_prices = db.execute('SELECT count(*) FROM (SELECT cross_key,prices FROM records '
                                     'WHERE source=? AND cross_key IN (SELECT cross_key FROM matched) '
                                     'INTERSECT SELECT cross_key,prices FROM records WHERE source=? '
                                     'AND cross_key IN (SELECT cross_key FROM matched))', (a, b)).fetchone()[0]
        overlap = dict(sources=[a, b], shared_reporting_dates=common_days, candidate_keys=n,
                       matching_key_price_triplets=matching_prices)
        for s in (a, b):
            overlap[f'{s}_rows_on_candidate_keys'] = db.execute(
                'SELECT count(*) FROM records WHERE source=? AND cross_key IN (SELECT cross_key FROM matched)', (s,)).fetchone()[0]
        overlaps.append(overlap)
        query_csv(db, out, f'overlap_{a}_{b}.csv',
                  'SELECT cross_key,source,count(*) AS rows,count(DISTINCT prices) AS distinct_price_triplets '
                  'FROM records WHERE source IN (?,?) AND cross_key IN (SELECT cross_key FROM matched) '
                  'GROUP BY cross_key,source ORDER BY cross_key,source', (a, b))
    return overlaps


def dimension_overlaps(out, sources, overlaps):
    """Compare small, already-aggregated inventories independently of dates."""
    inventories = {}
    for result in sources:
        s = result['source']
        dims = {name: set() for name in ('markets', 'commodities', 'commodity_varieties')}
        with (out / f'{s}_markets_coverage.csv').open(encoding='utf-8', newline='') as f:
            for row in csv.DictReader(f):
                if not missing(row['district']) and not missing(row['market']):
                    dims['markets'].add((norm(row['district']), re.sub(r'\s+apmc$', '', norm(row['market']))))
        with (out / f'{s}_varieties_coverage.csv').open(encoding='utf-8', newline='') as f:
            for row in csv.DictReader(f):
                if not missing(row['commodity']):
                    dims['commodities'].add((norm(row['commodity']),))
                    if not missing(row['variety']):
                        dims['commodity_varieties'].add((norm(row['commodity']), norm(row['variety'])))
        inventories[s] = dims
    rows = []
    for overlap in overlaps:
        a, b = overlap['sources']
        overlap['shared_normalized_dimensions_without_date'] = {}
        for dimension in inventories[a]:
            common = inventories[a][dimension] & inventories[b][dimension]
            overlap['shared_normalized_dimensions_without_date'][dimension] = len(common)
            rows.extend((a, b, dimension, pack(key)) for key in sorted(common))
    export_csv(out / 'overlap_dimensions.csv', ['source_a', 'source_b', 'dimension', 'normalized_key'], rows)


def report(out, results, overlaps, manifest, books):
    lines = ['KARNATAKA APMC DATA COVERAGE AUDIT', '=' * 36, '',
             'COVERAGE AT A GLANCE',
             'Source      Karnataka rows  Market labels  Commodities  Variety labels  First date  Last date']
    ordered = sorted(results, key=lambda r: r['karnataka_date_range'][0])
    for r in ordered:
        dims = r['distinct_nonmissing_labels']
        lines.append(f'{r["source"]:<10} {r["counts"].get("karnataka_rows", 0):>14,} '
                     f'{dims["market"]:>14} {dims["commodity"]:>12} {dims["variety"]:>15} '
                     + '  '.join(r['karnataka_date_range']))
    lines += ['', f'Total CSV rows scanned: {sum(r["counts"]["total_rows"] for r in results):,}.',
              f'Total Karnataka rows: {sum(r["counts"].get("karnataka_rows", 0) for r in results):,}.',
              'KEY FINDINGS']
    for r in ordered:
        lines.append(f'{r["source"]}: missing cells by column: {pack(r["missing_by_column"])}.')
        lines.append(f'{r["source"]}: price-order violations: {r["counts"].get("price_order_violations", 0):,}; '
                     f'exact duplicate excess rows excluding id: {r["duplicates"]["exact_excluding_id"]["excess_rows"]:,}; '
                     f'logical-key duplicate excess rows: {r["duplicates"]["logical_key"]["excess_rows"]:,}.')
    for a, b in zip(ordered, ordered[1:]):
        end = date.fromisoformat(a['karnataka_date_range'][1])
        start = date.fromisoformat(b['karnataka_date_range'][0])
        gap = (start - end).days - 1
        if gap > 0:
            lines.append(f'No supplied Karnataka observations between {end + timedelta(days=1)} and '
                         f'{start - timedelta(days=1)} ({gap} calendar days between sources).')
    lines += ['Observed unit fields take precedence over the codebooks\' generic INR/Quintal description.',
              'Old arrivals_tonnes also contains Nos; new arrivals include Metric Tonnes, Nos and',
              'Bundle. Prices include per-number/unit and per-bundle observations. Conversion to',
              'tonnes or quintals requires commodity-specific information and is not attempted.',
              ('Source reporting dates do not overlap in the supplied files.' if
               all(x['shared_reporting_dates'] == 0 for x in overlaps) else
               'Some source reporting dates overlap. See the pairwise counts below.'),
              'Shared market/commodity scope',
              'is listed below and in overlap_dimensions.csv. The November snapshot is one day only.', '',
             'Reproduce: python scripts/audit_apmc.py',
             'Requires Python 3.10+ standard library only. Run from any working directory.',
             'Optional: --datasets PATH --output PATH (output must be outside Datasets).', '',
             'SCOPE AND METHOD',
             'All CSV records are streamed. Row totals and date ranges cover all states; all other',
             'quality, duplicate, unit and coverage statistics concern Karnataka only.',
             'Karnataka selection: state label stripped, whitespace collapsed and casefolded.',
             'Raw category labels and source-specific codes are retained. Counts of labels are',
             'not counts of reconciled real-world entities. No market-code crosswalk is assumed.',
             'Daily and monthly files show observed reporting dates, not an expected trading calendar.',
             'CSV record numbers include the header; quoted multiline records need not equal physical lines.',
             'Blank and whitespace plus case-insensitive NA, N/A, NaN, NULL, None are missing.',
             'Zero is retained as a value. NR, Other and FAQ are not treated as missing.',
             'Date parsing: ISO YYYY-MM-DD for APMC; DD/MM/YYYY for the snapshot. Invalid dates',
             'are counted and excluded from ranges. Malformed row widths are counted and excluded.',
             'SHA-256 checks before/after verify input content preservation. No inputs are rewritten.',
             'Memory: one CSV record plus a 10,000-record insert buffer, date/label counters,',
             '16 MiB SQLite page cache and disk-backed sorts. No full CSV or Karnataka row set',
             'is loaded in memory. Temporary SQLite is removed automatically after completion.', '',
             'CODEBOOK INTERPRETATION',
             'Both codebooks describe daily market-center data from the Ministry of Agriculture',
             '& Farmers Welfare / AGMARKNET. Prices are documented as INR / Quintal.',
             'Old: last updated 2025-10-26, retrieved 2026-01-21; arrivals documented in Tonnes.',
             'New: last updated 2026-05-31, retrieved 2026-06-02; arrival unit is a separate field.',
             'Old codebook commodity_name maps to CSV commodity; arrival_quantity maps to',
             'arrivals_tonnes. The old origin field and new grade field are different concepts.',
             'Old codebook Unit Type values are literal 0, not evidence of a measurement unit.',
             'The standalone snapshot has no supplied codebook or unit fields. Its price units',
             'and provenance cannot be established from the CSV alone. Do not silently assign units.',
             'Reference PDFs are inventory items only, not transactional price sources. Their',
             'presence does not establish Karnataka market coverage in the CSVs.',
             'doc_10300_20261029_11082501.pdf: 7-page MSP brief, Rabi Marketing Season 2027-28.',
             'eNAM_Directory_20210720.pdf: 188-page e-NAM directory. Only title pages were',
             'inspected for context; directory markets were not substituted for CSV coverage.',
             'Full codebook cell contents are saved in codebooks.json.', '']
    for r in results:
        c = r['counts']
        lines += [f'SOURCE: {r["source"]}', f'CSV records all states: {c["total_rows"]:,}',
                  f'Karnataka records: {c.get("karnataka_rows", 0):,}',
                  f'All-state date range: {r["all_states_date_range"]}',
                  f'Karnataka date range: {r["karnataka_date_range"]}',
                  f'Distinct Karnataka reporting days: {r["distinct_reporting_dates"]:,}',
                  'Distinct nonmissing raw labels: ' + pack(r['distinct_nonmissing_labels']),
                  'Observed Karnataka units: ' + pack(r['units']),
                  'Missing Karnataka cells by column (omitted columns have zero): ' + pack(r['missing_by_column']),
                  'Quality counts (absent counters mean zero): ' + pack(c),
                  'Duplicates: ' + pack(r['duplicates']), '']
    lines += ['DUPLICATES AND SOURCE OVERLAP',
              'Exact duplicates compare original parsed strings across every column; a second',
              'measure excludes only id. SHA-256 collision risk is negligible but not mathematically zero.',
              'Logical key = date, district, market, commodity, variety, and source grade/origin.',
              'Different payloads under a logical key are not automatically errors or deletable records.',
              'Excess rows = sum(group size - 1); rows in groups includes the first occurrence.',
              'Overlap candidate key = valid date, district, market, commodity, variety; text is',
              'casefolded and whitespace collapsed, and a terminal APMC is removed from market.',
              'Missing key fields are ineligible. No fuzzy spelling/alias reconciliation is performed.',
              'Grade/origin and units are excluded from the candidate key. Matching numeric price',
              'triplets count distinct (candidate key, min, max, modal) intersections, with numeric',
              'formatting normalized. These are potential repeated observations, not proof of',
              'equivalent grade, origin, units or provenance. Do not sum overlapping source rows.',
              'Zero exact candidate overlap does not rule out spelling or market-identity aliases.', '']
    lines += ['Date-independent dimension intersections use the same text normalization.',
              'Markets are district + market label; varieties are commodity + variety label.',
              'Shared dimensions indicate scope overlap even when reporting dates do not overlap.', '']
    lines += [pack(x) for x in overlaps]
    lines += ['', 'DELIVERABLES',
              'summary.json: machine-readable metrics and pairwise overlap.',
              '*_markets_coverage.csv: full district / market / code inventory with date ranges.',
              '*_commodities_coverage.csv and *_varieties_coverage.csv: complete observed inventories.',
              '*_series_coverage.csv: market-commodity-variety ranges and observed reporting days.',
              '*_daily_coverage.csv and *_monthly_coverage.csv: time coverage.',
              '*_missing_values.csv: every column including zero missing counts.',
              '*_duplicate_keys.csv: every repeated logical key and distinct payload count.',
              'overlap_*.csv: all candidate intersections, with per-source multiplicities.',
              'overlap_dimensions.csv: full date-independent shared dimension inventories.',
              '*_labels.csv: original category labels; *_states.csv: all-state row reconciliation.',
              'manifest.json: relative input paths, sizes and before/after SHA-256.',
              'codebooks.json: all sheets extracted read-only using ZIP/XML.', '',
              'SOURCE PRESERVATION',
              f'Inputs verified unchanged: {len(manifest)} / {len(manifest)}.',
              'This audit does not modify frontend, backend, dependencies, application behavior, or source data.']
    (out / 'coverage_report.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--datasets', type=Path, default=root / 'Datasets')
    parser.add_argument('--output', type=Path, default=root / 'audits' / 'apmc')
    args = parser.parse_args()
    data, out = args.datasets.resolve(), args.output.resolve()
    if out == data or data in out.parents:
        parser.error('Output must be outside the original Datasets directory')
    paths = sorted(p for p in data.rglob('*') if p.is_file())
    if not paths:
        parser.error('No dataset inputs found')
    csvs = [p for p in paths if p.suffix.lower() == '.csv']
    classified = []
    for p in csvs:
        source = 'old' if p.name == 'apmc-arrivals-and-prices-old-data.csv' else 'new' if p.name == 'apmc-arrivals-and-prices-new-source.csv' else 'snapshot'
        if source in [s for _, s in classified]:
            parser.error(f'Multiple CSVs classify as {source}; explicit schema mapping required')
        classified.append((p, source))
    if {s for _, s in classified} != set(SPECS):
        parser.error('Expected the old, new and standalone snapshot CSVs')
    out.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    manifest = []
    print('Hashing original inputs...', flush=True)
    for p in paths:
        manifest.append(dict(path=p.relative_to(data).as_posix(), bytes=p.stat().st_size,
                             sha256_before=digest(p)))
    books = {p.relative_to(data).as_posix(): codebook(p) for p in paths if p.suffix.lower() == '.xlsx'}
    (out / 'codebooks.json').write_text(json.dumps(books, ensure_ascii=False, indent=2), encoding='utf-8')
    with tempfile.TemporaryDirectory(prefix='apmc-audit-', dir=out) as temp:
        with sqlite3.connect(str(Path(temp) / 'records.sqlite')) as db:
            db.executescript('PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-16384;'
                             'PRAGMA temp_store=FILE; CREATE TABLE records ('
                             'source TEXT,line INTEGER,day TEXT,district TEXT,market TEXT,market_code TEXT,'
                             'commodity TEXT,variety TEXT,detail TEXT,logical_key TEXT,cross_key TEXT,'
                             'full_hash BLOB,payload_hash BLOB,prices TEXT);')
            results = [scan(p, source, db, out) for p, source in classified]
            overlaps = analyze(db, out, results)
            dimension_overlaps(out, results, overlaps)
            total = db.execute('SELECT count(*) FROM records').fetchone()[0]
            assert total == sum(r['counts'].get('karnataka_rows', 0) for r in results)
        # Close explicitly on Windows before TemporaryDirectory cleanup.
        db.close()
    print('Verifying original input hashes...', flush=True)
    for p, item in zip(paths, manifest):
        item['sha256_after'] = digest(p)
        item['unchanged'] = item['sha256_before'] == item['sha256_after']
        if not item['unchanged']:
            raise RuntimeError(f'Input changed during audit: {p}')
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    summary = dict(sources=results, overlaps=overlaps, elapsed_seconds=round(time.monotonic() - started, 2))
    (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    report(out, results, overlaps, manifest, books)
    print(f'Audit completed in {summary["elapsed_seconds"]} seconds: {out}', flush=True)


if __name__ == '__main__':
    main()
