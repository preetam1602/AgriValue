"""Stream Karnataka APMC records into provenance-preserving, reviewable CSVs.

Run: python scripts/standardize_karnataka.py
Python 3.10+, standard library only. See scripts/KARNATAKA_PIPELINE.txt.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import csv
from datetime import date, datetime
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import sqlite3
import tempfile

from audit_apmc import SPECS, codebook, digest, missing, norm, numeric, pack


VERSION = '1'
PRICE_UNITS = {'rs/quintal': 'INR/quintal', 'rs./quintal': 'INR/quintal',
               'rs/number': 'INR/number', 'rs./unit': 'INR/unit', 'rs./bundle': 'INR/bundle'}
ARRIVAL_UNITS = {'tonnes': 'tonne', 'metric tonnes': 'tonne', 'nos': 'number', 'bundle': 'bundle'}
FIELDS = [
    'observation_id', 'source_id', 'source_file_sha256', 'source_record_number',
    'source_record_id', 'source_payload_sha256', 'market_id', 'commodity_id',
    'date', 'date_original', 'state_original', 'state_code_original',
    'district_original', 'district_code_original', 'market_name_original',
    'market_code_original', 'commodity_name_original', 'commodity_code_original',
    'variety_original', 'variety_key', 'grade_original', 'grade_key',
    'origin_original', 'origin_key', 'arrival_quantity', 'arrival_quantity_original',
    'arrival_unit', 'arrival_unit_original', 'min_price', 'min_price_original',
    'max_price', 'max_price_original', 'modal_price', 'modal_price_original',
    'price_unit', 'price_unit_original', 'currency', 'latitude_original',
    'longitude_original', 'quality_flags', 'price_checks_passed',
]
PRICE_BLOCKERS = {'invalid_date', 'missing_identity', 'unknown_price_unit',
                  'missing_price', 'invalid_price', 'nonpositive_price', 'price_order_violation',
                  'duplicate_source_record_id', 'duplicate_source_payload',
                  'duplicate_logical_key', 'conflicting_values', 'cross_source_candidate_overlap',
                  'market_identity_conflict', 'commodity_identity_conflict'}


def key(value):
    return '' if missing(value) else norm(value)


def stable_id(prefix, parts):
    return prefix + '_' + hashlib.sha256(pack(parts).encode('utf-8')).hexdigest()


def decimal_text(n):
    return '' if n is None else format(n, 'f')


def value_signature(record):
    """Compare exact decimal values without scale-dependent false conflicts."""
    values = []
    for field in ('min_price', 'max_price', 'modal_price', 'arrival_quantity'):
        text = record[field]
        if text and '.' in text:
            text = text.rstrip('0').rstrip('.')
        values.append('0' if text in ('-0', '+0') else text)
    return pack(values + [record['arrival_unit']])


def parsed_date(value, source):
    try:
        value = value.strip()
        pattern = r'\d{2}/\d{2}/\d{4}' if source == 'snapshot' else r'\d{4}-\d{2}-\d{2}'
        if not re.fullmatch(pattern, value):
            return ''
        return (datetime.strptime(value, '%d/%m/%Y').date() if source == 'snapshot'
                else date.fromisoformat(value)).isoformat()
    except ValueError:
        return ''


def matching_market(district, name):
    return pack([key(district), re.sub(r'\s+apmc$', '', key(name))])


def transform(raw, source, file_hash, record_number):
    spec = SPECS[source]
    get = lambda field: raw.get(spec.get(field, ''), '')
    flags = set()
    r = dict.fromkeys(FIELDS, '')
    r.update(observation_id=stable_id('obs', [source, file_hash, record_number]), source_id=source,
             source_file_sha256=file_hash, source_record_number=record_number,
             source_record_id=raw.get('id', ''),
             source_payload_sha256=hashlib.sha256(pack({k: v for k, v in raw.items() if k != 'id'}).encode()).hexdigest())
    for field in ('state', 'district', 'variety'):
        r[field + '_original'] = get(field)
    r.update(date_original=get('date'), date=parsed_date(get('date'), source),
             state_code_original=raw.get('state_code', ''), district_code_original=raw.get('district_code', ''),
             market_name_original=get('market'), market_code_original=get('market_code'),
             commodity_name_original=get('commodity'), commodity_code_original=raw.get('commodity_id', ''),
             grade_original=raw.get('grade', raw.get('Grade', '')), origin_original=raw.get('origin', ''),
             latitude_original=raw.get('latitude', ''), longitude_original=raw.get('longitude', ''))
    for field in ('variety', 'grade', 'origin'):
        r[field + '_key'] = key(r[field + '_original'])
    market_identity = (['code', key(r['state_original']), key(r['market_code_original'])]
                       if key(r['market_code_original']) else
                       ['label', key(r['state_original']), key(r['district_original']), key(r['market_name_original'])])
    commodity_identity = (['code', key(r['commodity_code_original'])] if key(r['commodity_code_original'])
                          else ['label', key(r['commodity_name_original'])])
    r['market_id'] = stable_id('mkt', [source, market_identity])
    r['commodity_id'] = stable_id('cmd', [source, commodity_identity])
    if not r['date']:
        flags.add('invalid_date')
    if any(not key(r[c]) for c in ('district_original', 'market_name_original', 'commodity_name_original', 'variety_original')):
        flags.add('missing_identity')
    r['price_unit_original'] = get('price_unit')
    r['arrival_unit_original'] = get('arrival_unit')
    r['price_unit'] = PRICE_UNITS.get(norm(r['price_unit_original']), '')
    r['arrival_unit'] = ARRIVAL_UNITS.get(norm(r['arrival_unit_original']), '')
    r['currency'] = 'INR' if r['price_unit'] else ''
    if not r['price_unit']:
        flags.add('unknown_price_unit')
    if source == 'snapshot':
        flags.update(['unspecified_snapshot_provenance', 'arrival_not_supplied', 'coordinates_not_supplied'])
    else:
        if not r['arrival_unit']:
            flags.add('unknown_arrival_unit')
        if r['price_unit'] and r['price_unit'] != 'INR/quintal':
            flags.add('price_unit_differs_from_codebook')
        if source == 'old' and r['arrival_unit'] != 'tonne':
            flags.add('arrival_unit_differs_from_old_codebook')
        for field, limit in [('latitude', 90), ('longitude', 180)]:
            value = raw.get(field, '')
            number = numeric(value)
            if missing(value):
                flags.add('missing_' + field)
            elif number is None or not -limit <= number <= limit:
                flags.add('invalid_' + field)
        if source == 'old' and missing(r['origin_original']):
            flags.add('missing_origin')
        if source == 'new' and missing(raw.get('year_of_establishment', '')):
            flags.add('missing_year_of_establishment')
    if source != 'old' and missing(r['grade_original']):
        flags.add('missing_grade')
    nums = []
    for field, column in zip(('min_price', 'max_price', 'modal_price'), spec['prices']):
        value = raw[column]
        number = numeric(value)
        r[field + '_original'] = value
        r[field] = decimal_text(number)
        nums.append(number)
        if missing(value):
            flags.add('missing_price:' + field)
        elif number is None:
            flags.add('invalid_price:' + field)
        elif number <= 0:
            flags.add('nonpositive_price:' + field)
    lo, hi, modal = nums
    if ((lo is not None and hi is not None and lo > hi) or
        (lo is not None and modal is not None and modal < lo) or
        (hi is not None and modal is not None and modal > hi)):
        flags.add('price_order_violation')
    value = get('arrival')
    number = numeric(value)
    r['arrival_quantity_original'] = value
    r['arrival_quantity'] = decimal_text(number)
    if source != 'snapshot':
        if missing(value):
            flags.add('missing_arrival')
        elif number is None:
            flags.add('invalid_arrival')
        elif number < 0:
            flags.add('negative_arrival')
        elif number == 0:
            flags.add('zero_arrival')
    return r, flags


@contextmanager
def compressed_csv(path, fields):
    # No timestamp or input filename in gzip header: identical inputs => identical bytes.
    with path.open('wb') as binary:
        with gzip.GzipFile(filename='', mode='wb', fileobj=binary, mtime=0) as zipped:
            with io.TextIOWrapper(zipped, encoding='utf-8', newline='') as text:
                writer = csv.DictWriter(text, fieldnames=fields, lineterminator='\n')
                writer.writeheader()
                yield writer


def write_csv(path, fields, rows):
    with path.open('w', encoding='utf-8', newline='') as text:
        writer = csv.DictWriter(text, fieldnames=fields, lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def directory_entry(r, kind, source_file):
    ident = r[kind + '_id']
    return dict(id=ident, source_id=r['source_id'], source_file=source_file,
                source_file_sha256=r['source_file_sha256'], names=set(), codes=set(),
                districts=set(), district_codes=set(), coordinates=set(), match_keys=set(),
                rows=0, first_date='', last_date='')


def update_directory(entry, r, kind):
    entry['rows'] += 1
    entry['names'].add(r[kind + '_name_original'])
    entry['codes'].add(r[kind + '_code_original'])
    if kind == 'market':
        entry['districts'].add(r['district_original'])
        entry['district_codes'].add(r['district_code_original'])
        entry['coordinates'].add((r['latitude_original'], r['longitude_original']))
        entry['match_keys'].add(matching_market(r['district_original'], r['market_name_original']))
    else:
        entry['match_keys'].add(key(r['commodity_name_original']))
    if r['date']:
        entry['first_date'] = min(entry['first_date'], r['date']) if entry['first_date'] else r['date']
        entry['last_date'] = max(entry['last_date'], r['date'])


def export_directories(out, directories):
    conflicts = {}
    counts = {}
    for kind, entries in directories.items():
        rows, candidates = [], {}
        for ident, entry in sorted(entries.items()):
            flags = []
            names = {key(x) for x in entry['names'] if key(x)}
            districts = {key(x) for x in entry['districts'] if key(x)}
            if len(names) > 1 or len(districts) > 1:
                flags.append(kind + '_identity_conflict')
                conflicts[ident] = flags[0]
            row = {k: v for k, v in entry.items() if not isinstance(v, set)}
            for k, v in entry.items():
                if isinstance(v, set):
                    row[k + '_json'] = pack(sorted(v))
            row['identity_flags'] = ';'.join(flags)
            rows.append(row)
            for match in entry['match_keys']:
                # Empty/missing labels never provide a usable crosswalk.
                parts = json.loads(match) if kind == 'market' else [match]
                if all(parts):
                    candidates.setdefault(match, []).append((ident, entry['source_id']))
        fields = ['id', 'source_id', 'source_file', 'source_file_sha256', 'names_json', 'codes_json',
                  'districts_json', 'district_codes_json', 'coordinates_json', 'match_keys_json',
                  'rows', 'first_date', 'last_date', 'identity_flags']
        write_csv(out / (kind + '_directory.csv'), fields, rows)
        candidate_rows = []
        for match, members in sorted(candidates.items()):
            if len({s for _, s in members}) > 1:
                candidate_rows.append(dict(matching_key=match, member_ids_json=pack(sorted(i for i, _ in members)),
                                           source_ids_json=pack(sorted({s for _, s in members})),
                                           decision='candidate_only_no_automatic_merge'))
        write_csv(out / (kind + '_crosswalk_candidates.csv'),
                  ['matching_key', 'member_ids_json', 'source_ids_json', 'decision'], candidate_rows)
        counts[kind] = dict(directory_entries=len(rows), crosswalk_candidate_groups=len(candidate_rows),
                            identity_conflicts=sum(bool(r['identity_flags']) for r in rows))
    return conflicts, counts


def initialize(db):
    db.executescript('PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-16384;'
                     'PRAGMA temp_store=FILE; CREATE TABLE records ('
                     'seq INTEGER PRIMARY KEY,source TEXT,source_record_id TEXT,logical_key TEXT,'
                     'cross_key TEXT,payload_hash TEXT,value_signature TEXT,standard_json TEXT,flags TEXT);'
                     'CREATE TABLE extra_flags(seq INTEGER,flag TEXT,PRIMARY KEY(seq,flag));')


def extract(path, source, file_hash, db, out_raw, rejected, directories):
    spec = SPECS[source]
    counts = Counter()
    batch = []
    with path.open(encoding='utf-8-sig', newline='') as text:
        reader = csv.reader(text, strict=True)
        header = next(reader)
        expected = set([x for x in spec.values() if isinstance(x, str)] + spec['prices'])
        if not expected <= set(header) or len(set(header)) != len(header):
            raise ValueError(f'Unsupported schema for {source}: {header}')
        state_index = header.index(spec['state'])
        for number, values in enumerate(reader, 2):
            counts['all_source_records'] += 1
            if len(values) != len(header):
                counts['rejected_bad_width_all_states'] += 1
                rejected.writerow(dict(source_id=source, source_record_number=number,
                                       reason='wrong_column_count_state_not_trusted', raw_values_json=pack(values)))
                continue
            if norm(values[state_index]) != 'karnataka':
                counts['other_state_records'] += 1
                continue
            raw = dict(zip(header, values))
            r, flags = transform(raw, source, file_hash, number)
            counts['karnataka_records'] += 1
            for kind in directories:
                ident = r[kind + '_id']
                if ident not in directories[kind]:
                    directories[kind][ident] = directory_entry(r, kind, path.name)
                update_directory(directories[kind][ident], r, kind)
            logical = pack([source, r['date'] or r['date_original'], r['market_id'], r['commodity_id'],
                            r['variety_key'], r['grade_key'], r['origin_key'],
                            r['price_unit'] or norm(r['price_unit_original'])])
            match = matching_market(r['district_original'], r['market_name_original'])
            cross = (pack([r['date'], match, key(r['commodity_name_original']), r['variety_key']])
                     if r['date'] and 'missing_identity' not in flags else None)
            signature = value_signature(r)
            batch.append((source, r['source_record_id'], logical, cross, r['source_payload_sha256'],
                          signature, pack(r), ';'.join(sorted(flags))))
            out_raw.writerow(dict(observation_id=r['observation_id'], source_id=source,
                                  source_record_number=number, raw_record_json=pack(raw)))
            if len(batch) == 5000:
                db.executemany('INSERT INTO records(source,source_record_id,logical_key,cross_key,'
                               'payload_hash,value_signature,standard_json,flags) VALUES (?,?,?,?,?,?,?,?)', batch)
                batch.clear()
            if counts['karnataka_records'] % 100000 == 0:
                print(f'{source}: extracted {counts["karnataka_records"]:,} Karnataka records', flush=True)
        if batch:
            db.executemany('INSERT INTO records(source,source_record_id,logical_key,cross_key,'
                           'payload_hash,value_signature,standard_json,flags) VALUES (?,?,?,?,?,?,?,?)', batch)
    db.commit()
    print(f'{source}: finished {counts["all_source_records"]:,} total / {counts["karnataka_records"]:,} Karnataka', flush=True)
    return dict(counts)


def detect_conflicts(db, out):
    """Flag all participants. No dropping, overwriting, averaging or source priority."""
    queries = [
        ('duplicate_source_record_id', 'source,source_record_id', "WHERE source_record_id<>''", 'count(*)>1'),
        ('duplicate_source_payload', 'source,payload_hash', '', 'count(*)>1'),
        ('duplicate_logical_key', 'logical_key', '', 'count(*)>1'),
        ('conflicting_values', 'logical_key', '', 'count(DISTINCT value_signature)>1'),
        ('cross_source_candidate_overlap', 'cross_key', 'WHERE cross_key IS NOT NULL', 'count(DISTINCT source)>1'),
    ]
    counts = {}
    with (out / 'observation_conflicts.csv').open('w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f, lineterminator='\n')
        writer.writerow(['flag', 'group_key_json', 'participant_rows'])
        for flag, cols, where, having in queries:
            print('Checking ' + flag + '...', flush=True)
            db.execute('DROP TABLE IF EXISTS groups_found')
            db.execute(f'CREATE TEMP TABLE groups_found AS SELECT {cols},count(*) AS n FROM records '
                       f'{where} GROUP BY {cols} HAVING {having}')
            parts = cols.split(',')
            condition = ' AND '.join('r.' + c + '=g.' + c for c in parts)
            db.execute(f'INSERT OR IGNORE INTO extra_flags SELECT r.seq,? FROM records r '
                       f'JOIN groups_found g ON {condition}', (flag,))
            counts[flag] = dict(groups=0, participant_rows=0)
            for row in db.execute('SELECT * FROM groups_found ORDER BY ' + cols):
                writer.writerow([flag, pack(row[:-1]), row[-1]])
                counts[flag]['groups'] += 1
                counts[flag]['participant_rows'] += row[-1]
    db.commit()
    return counts


def export_observations(db, out, identity_conflicts):
    flags_count, status_count, sources = Counter(), Counter(), Counter()
    # Ordered disk cursors avoid an in-memory set of all flagged observations.
    extras = iter(db.execute('SELECT seq,flag FROM extra_flags ORDER BY seq,flag'))
    extra = next(extras, None)
    with compressed_csv(out / 'price_observations.csv.gz', FIELDS) as writer, compressed_csv(
            out / 'quality_issues.csv.gz', ['observation_id', 'source_id', 'flag', 'blocks_price_checks']) as issues:
        for seq, standard, encoded_flags in db.execute('SELECT seq,standard_json,flags FROM records ORDER BY seq'):
            r = json.loads(standard)
            flags = set(encoded_flags.split(';')) if encoded_flags else set()
            while extra is not None and extra[0] == seq:
                flags.add(extra[1])
                extra = next(extras, None)
            for kind in ('market', 'commodity'):
                if r[kind + '_id'] in identity_conflicts:
                    flags.add(identity_conflicts[r[kind + '_id']])
            blocked = any(flag.split(':')[0] in PRICE_BLOCKERS for flag in flags)
            r['quality_flags'] = ';'.join(sorted(flags))
            r['price_checks_passed'] = 'false' if blocked else 'true'
            writer.writerow(r)
            status_count[r['price_checks_passed']] += 1
            sources[r['source_id']] += 1
            for flag in sorted(flags):
                flags_count[flag] += 1
                issues.writerow(dict(observation_id=r['observation_id'], source_id=r['source_id'],
                                     flag=flag, blocks_price_checks=str(flag.split(':')[0] in PRICE_BLOCKERS).lower()))
    return dict(output_rows_by_source=dict(sources), price_checks_passed=dict(status_count), flags=dict(sorted(flags_count.items())))


def run(data, out, audit_dir):
    data, out, audit_dir = data.resolve(), out.resolve(), audit_dir.resolve()
    if data == out or data in out.parents or out in data.parents or out == audit_dir or audit_dir in out.parents:
        raise ValueError('Output must be separate from Datasets, audit outputs and their ancestors')
    # A new run directory prevents half-written refreshes from replacing successful outputs.
    if out.exists() and any(out.iterdir()):
        raise ValueError('Output directory is not empty; choose a new --output path')
    audit_manifest = json.loads((audit_dir / 'manifest.json').read_text(encoding='utf-8'))
    before = {p.relative_to(data).as_posix(): digest(p) for p in sorted(data.rglob('*')) if p.is_file()}
    expected = {x['path']: x['sha256_after'] for x in audit_manifest}
    if before != expected:
        raise ValueError('Datasets differ from the audited inputs; rerun the audit before extracting')
    audit_summary = json.loads((audit_dir / 'summary.json').read_text(encoding='utf-8'))
    paths = {}
    for name in before:
        if name.endswith('.csv'):
            source = ('old' if name.endswith('apmc-arrivals-and-prices-old-data.csv') else
                      'new' if name.endswith('apmc-arrivals-and-prices-new-source.csv') else 'snapshot')
            if source in paths:
                raise ValueError('Ambiguous input source ' + source)
            paths[source] = name
    if set(paths) != set(SPECS):
        raise ValueError('Expected old, new and snapshot CSVs')
    out.mkdir(parents=True, exist_ok=True)
    books = {name: codebook(data / name) for name in before if name.endswith('.xlsx')}
    (out / 'codebooks.json').write_text(json.dumps(books, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    directories = dict(market={}, commodity={})
    source_counts = {}
    with tempfile.TemporaryDirectory(prefix='stage-', dir=out) as temp:
        db = sqlite3.connect(str(Path(temp) / 'stage.sqlite'))
        try:
            initialize(db)
            with compressed_csv(out / 'source_rows.csv.gz', ['observation_id', 'source_id', 'source_record_number', 'raw_record_json']) as raw, compressed_csv(
                    out / 'rejected_records.csv.gz', ['source_id', 'source_record_number', 'reason', 'raw_values_json']) as rejected:
                for source in ('old', 'new', 'snapshot'):
                    print('Extracting ' + source + '...', flush=True)
                    source_counts[source] = extract(data / paths[source], source, before[paths[source]], db, raw, rejected, directories)
            conflicts, directory_counts = export_directories(out, directories)
            conflict_counts = detect_conflicts(db, out)
            validation = export_observations(db, out, conflicts)
            for audited in audit_summary['sources']:
                source = audited['source']
                count = source_counts[source]
                if count['all_source_records'] != audited['counts']['total_rows'] or count['karnataka_records'] != audited['counts']['karnataka_rows']:
                    raise ValueError('Extracted counts differ from audit: ' + source)
                if validation['output_rows_by_source'][source] != count['karnataka_records']:
                    raise ValueError('Output row reconciliation failed: ' + source)
            if db.execute('SELECT count(*) FROM records').fetchone()[0] != sum(validation['output_rows_by_source'].values()):
                raise ValueError('SQLite reconciliation failed')
        finally:
            db.close()
    after = {p.relative_to(data).as_posix(): digest(p) for p in sorted(data.rglob('*')) if p.is_file()}
    if before != after:
        raise ValueError('Input changed during extraction; outputs cannot be certified')
    manifest = dict(pipeline_version=VERSION, script_sha256=digest(Path(__file__)),
                    audit_script_sha256=digest(Path(__file__).with_name('audit_apmc.py')),
                    audit_manifest_sha256=digest(audit_dir / 'manifest.json'),
                    inputs=[dict(path=p, sha256=h, unchanged=True) for p, h in sorted(before.items())],
                    sources=[dict(source_id=s, path=paths[s], sha256=before[paths[s]],
                                  publisher=('Ministry of Agriculture & Farmers Welfare / AGMARKNET' if s != 'snapshot' else 'not established'),
                                  codebook_path=next((p for p in books if p.startswith(str(Path(paths[s]).parent).replace('\\', '/') + '/')), ''),
                                  **source_counts[s]) for s in ('old', 'new', 'snapshot')],
                    directories=directory_counts, conflicts=conflict_counts, validation=validation)
    manifest['outputs'] = [dict(path=p.name, bytes=p.stat().st_size, sha256=digest(p)) for p in sorted(out.iterdir()) if p.is_file()]
    (out / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    text = ['KARNATAKA STANDARDISATION RUN', '============================',
            'All observations retained; price checks do not imply readiness for recommendations.',
            'Original values join via observation_id to source_rows.csv.gz. No prices filled or averaged.',
            'Rules and field definitions: scripts/KARNATAKA_PIPELINE.txt', '',
            json.dumps(dict(sources=source_counts, directories=directory_counts, conflicts=conflict_counts,
                            validation=validation), ensure_ascii=False, indent=2), '',
            f'Original inputs verified unchanged: {len(before)}.',
            'Source counts match the audit; output row counts reconcile to extracted Karnataka rows.',
            'Temporary SQLite removed; output files and hashes recorded in manifest.json.']
    (out / 'run_report.txt').write_text('\n'.join(text) + '\n', encoding='utf-8')
    # Include the report itself in the manifest without a self-referential manifest hash.
    manifest['outputs'].append(dict(path='run_report.txt', bytes=(out / 'run_report.txt').stat().st_size,
                                    sha256=digest(out / 'run_report.txt')))
    (out / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print('Completed: ' + str(out), flush=True)
    return manifest


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--datasets', type=Path, default=root / 'Datasets')
    parser.add_argument('--audit', type=Path, default=root / 'audits' / 'apmc')
    parser.add_argument('--output', type=Path, default=root / 'processed' / 'karnataka')
    args = parser.parse_args()
    run(args.datasets, args.output, args.audit)


if __name__ == '__main__':
    main()
