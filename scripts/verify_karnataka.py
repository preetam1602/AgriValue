"""Independently verify exported lineage, unchanged numeric values and file hashes.

Run: python scripts/verify_karnataka.py [processed/karnataka]
Reads compressed outputs one record at a time; never reads application state.
"""
from collections import Counter
import csv
from decimal import Decimal, InvalidOperation
import gzip
from itertools import zip_longest
import json
from pathlib import Path
import sys

from audit_apmc import digest


def read_rows(path):
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as text:
        yield from csv.DictReader(text)


def finite(value):
    if value.strip().casefold() in ('', 'na', 'n/a', 'nan', 'null', 'none'):
        return None
    try:
        number = Decimal(value)
        return number if number.is_finite() else None
    except InvalidOperation:
        return None


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def verify(out):
    manifest = json.loads((out / 'manifest.json').read_text(encoding='utf-8'))
    for item in manifest['outputs']:
        require(digest(out / item['path']) == item['sha256'], 'Output hash mismatch: ' + item['path'])
    directories = {}
    for kind in ('market', 'commodity'):
        with (out / (kind + '_directory.csv')).open(encoding='utf-8', newline='') as f:
            rows = list(csv.DictReader(f))
        directories[kind] = {r['id'] for r in rows}
        require(len(rows) == len(directories[kind]), 'Duplicate directory IDs: ' + kind)
    counts, flags, status, last_record = Counter(), Counter(), Counter(), Counter()
    input_hashes = {r['source_id']: r['sha256'] for r in manifest['sources']}
    for observation, lineage in zip_longest(read_rows(out / 'price_observations.csv.gz'), read_rows(out / 'source_rows.csv.gz')):
        require(observation is not None and lineage is not None, 'Observation/lineage row count mismatch')
        oid = observation['observation_id']
        require(all(observation[k] == lineage[k] for k in ('observation_id', 'source_id', 'source_record_number')), 'Lineage mismatch: ' + oid)
        raw = json.loads(lineage['raw_record_json'])
        source = observation['source_id']
        record_number = int(observation['source_record_number'])
        require(record_number > last_record[source], 'Repeated or unordered source record: ' + oid)
        last_record[source] = record_number
        require(observation['source_file_sha256'] == input_hashes[source], 'Input hash lineage mismatch: ' + oid)
        require(observation['source_record_id'] == raw.get('id', ''), 'Original source ID changed: ' + oid)
        for kind in directories:
            require(observation[kind + '_id'] in directories[kind], 'Missing directory reference: ' + oid)
        # Numeric values must equal the originals exactly, even when zero or negative.
        for field in ('min_price', 'max_price', 'modal_price', 'arrival_quantity'):
            column = ({'min_price': 'Min_x0020_Price', 'max_price': 'Max_x0020_Price',
                       'modal_price': 'Modal_x0020_Price'}.get(field, '') if source == 'snapshot' else
                      ('arrivals_tonnes' if source == 'old' else 'arrival_quantity') if field == 'arrival_quantity' else field)
            require(observation[field + '_original'] == raw.get(column, ''), 'Mapped original value changed: ' + oid)
            original, standardized = finite(observation[field + '_original']), finite(observation[field])
            require(original == standardized and (not observation[field] or standardized is not None),
                    'Numeric value changed or fabricated: ' + oid + ':' + field)
        counts[source] += 1
        flags.update(filter(None, observation['quality_flags'].split(';')))
        status[observation['price_checks_passed']] += 1
    require(dict(counts) == manifest['validation']['output_rows_by_source'], 'Source count mismatch')
    require(dict(flags) == manifest['validation']['flags'], 'Quality flag count mismatch')
    require(dict(status) == manifest['validation']['price_checks_passed'], 'Price check count mismatch')
    issues = Counter(r['flag'] for r in read_rows(out / 'quality_issues.csv.gz'))
    require(issues == flags, 'Quality issue export does not reconcile to observations')
    print(json.dumps(dict(verified=True, rows=sum(counts.values()), sources=dict(counts),
                          numeric_values_preserved=True, lineage_one_to_one=True,
                          directory_references_valid=True, output_hashes_verified=len(manifest['outputs'])), indent=2))


if __name__ == '__main__':
    verify(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / 'processed' / 'karnataka')
