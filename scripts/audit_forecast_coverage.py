"""Offline coverage/preparation only. Reuse verified bundle and monthly-v1 rules.

No database, fitted model, source merge, imputation or recommendation calls.
Always choose a new output directory. report.json is the completion marker.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import redirect_stdout
import csv
from datetime import date
import gzip
import importlib.util
import io
from itertools import chain, groupby
import json
from pathlib import Path
import sqlite3
import tempfile

from prepare_forecast_research import SERIES_FIELDS, sha256
from standardize_karnataka import key, pack, stable_id, transform
from verify_karnataka import read_rows, require, verify

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('coverage_monthly_rules', ROOT / 'Backend/app/forecast_engine.py')
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)


def write_csv(path, fields, records):
    with path.open('x', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for record in records:
            writer.writerow({k: pack(v) if isinstance(v, (list, dict)) else v
                             for k, v in record.items()})


def gaps(days):
    """Internal calendar gaps only: no assumed exchange/trading-day calendar."""
    days = sorted(set(days))
    intervals = [(a.isoformat(), b.isoformat(), (b-a).days-1)
                 for a, b in zip(days, days[1:]) if (b-a).days > 1]
    return dict(internal_missing_calendar_days=sum(x[2] for x in intervals),
                longest_internal_calendar_gap_days=max((x[2] for x in intervals), default=0),
                internal_gap_intervals=intervals)


def month_gaps(numbers):
    numbers = set(numbers)
    return [engine.month_date(m).isoformat()[:7]
            for m in range(min(numbers), max(numbers)+1) if m not in numbers] if numbers else []


def assess(rows, today):
    """Pure series audit. MonthlySeries is reused, but evaluate/predict never run."""
    series = dict(source_id=rows[0]['source_id'], market_id=rows[0]['market_id'],
                  crop_id=rows[0]['commodity_id'], variety_id=rows[0]['variety_key'],
                  grade=rows[0]['grade_key'], origin=rows[0]['origin_key'], unit=rows[0]['price_unit'])
    accumulator = engine.MonthlySeries(series, today)
    reasons, daily_members = Counter(), defaultdict(list)
    for row in rows:
        row_reasons = []
        if row['price_checks_passed'] != 'true':
            row_reasons.append('failed_price_or_source_checks')
        for field, reason in (('grade_key', 'unknown_grade'), ('variety_key', 'unknown_variety'),
                              ('price_unit', 'unknown_unit')):
            if not row[field]:
                row_reasons.append(reason)
        if row.get('_source_verified') is False:
            row_reasons.append('unverified_local_download_provenance')
        reasons.update(row_reasons)
        comparable = not row_reasons
        accumulator.add(dict(observation_id=row['observation_id'], reporting_date=row['date'],
                             modal_price=row['modal_price'], comparison_eligible=comparable,
                             quality_flags=list(filter(None, row['quality_flags'].split(';')))))
        if comparable and row['date']:
            day = date.fromisoformat(row['date'])
            if engine.month_number(day) < engine.month_number(today):
                daily_members[day].append(row)
    months, eligibility = accumulator.finish()
    members = {m: [row for day, values in daily_members.items()
                   if engine.month_number(day) == m and len(values) == 1 for row in values]
               for m in months}
    return months, eligibility, reasons, members


def staged_groups(bundle, completed_rows, counts, quality, crop_counts, market_counts):
    """Disk-backed sort; retain one series, not the whole observation archive."""
    fields = list(dict.fromkeys([*SERIES_FIELDS, 'observation_id','source_file_sha256',
        'source_record_number','date','modal_price','quality_flags','price_checks_passed',
        'district_original','variety_original','grade_original','origin_original',
        'price_unit_original','_source_verified','_raw_path']))
    with tempfile.TemporaryDirectory(prefix='agrivalue-coverage-') as scratch:
        db=sqlite3.connect(str(Path(scratch)/'stage.sqlite'))
        try:
            db.execute('PRAGMA cache_size=-16384')
            db.execute('PRAGMA temp_store=FILE')
            db.execute('CREATE TABLE observations (series TEXT NOT NULL, payload TEXT NOT NULL)')
            batch=[]
            for row in chain(read_rows(bundle/'price_observations.csv.gz'), completed_rows):
                counts[row['source_id']]+=1
                if row['source_id'] in {'old','new','snapshot'}:
                    quality.update(filter(None,row['quality_flags'].split(';')))
                    crop_counts[row['commodity_id']]+=1
                    market_counts[row['market_id']]+=1
                identity=tuple(row[f] for f in SERIES_FIELDS)
                batch.append((pack(identity),pack([row.get(f) for f in fields])))
                if len(batch)==5000:
                    db.executemany('INSERT INTO observations VALUES (?,?)',batch)
                    batch.clear()
            db.executemany('INSERT INTO observations VALUES (?,?)',batch)
            db.commit()
            cursor=db.execute('SELECT series,payload FROM observations ORDER BY series')
            for identity, records in groupby(cursor,key=lambda r:r[0]):
                yield tuple(json.loads(identity)), [dict(zip(fields,json.loads(r[1]))) for r in records]
        finally:
            db.close()


def live_inputs(live, fingerprints):
    """Audit local downloads, never pretend their local summary is import history."""
    accepted, inventory = [], []
    associated = set()
    for summary_path in sorted(live.glob('*.summary.json')):
        summary = json.loads(summary_path.read_text(encoding='utf-8'))
        data = summary_path.with_name(summary_path.name.replace('.summary.json', '.jsonl'))
        csv_path = data.with_suffix('.csv')
        require(data.exists() and csv_path.exists(), 'Completed download files missing')
        records = [json.loads(line) for line in data.read_text(encoding='utf-8').splitlines()]
        # Collector hashes canonical LF JSON lines, not Windows CRLF file bytes.
        digest = engine.hashlib.sha256(''.join(
            json.dumps(r, sort_keys=True, ensure_ascii=False, separators=(',', ':'))+'\n'
            for r in records).encode()).hexdigest()
        require(summary['status'] == 'completed' and len(records) == summary['rows'] == summary['expected_total'],
                'Download completion/count mismatch')
        require(digest == summary['sha256'], 'Collector canonical digest mismatch')
        with csv_path.open(encoding='utf-8-sig', newline='') as stream:
            exported = list(csv.DictReader(stream))
        require(exported == [{k: str(v) if v is not None else '' for k, v in r.items()} for r in records],
                'Download CSV/JSONL content mismatch')
        associated.update((summary_path, data, csv_path))
        # A distinct archive namespace prevents an unverified source merge with
        # application provider IDs, historical sources or other downloaded files.
        source = 'local_download_' + digest
        counts = Counter(pack({k: v for k, v in r.items() if k != 'id'}) for r in records)
        converted = []
        for number, raw in enumerate(records, 1):
            require(key(str(raw.get('state', ''))) == 'karnataka', 'Non-Karnataka download row')
            adapted = dict(State=raw.get('state', ''), District=raw.get('district', ''),
                           Market=raw.get('market', ''), Commodity=raw.get('commodity', ''),
                           Variety=raw.get('variety', ''), Grade=raw.get('grade', ''),
                           Arrival_Date=raw.get('arrival_date', ''),
                           Min_x0020_Price=str(raw.get('min_price', '')),
                           Max_x0020_Price=str(raw.get('max_price', '')),
                           Modal_x0020_Price=str(raw.get('modal_price', '')))
            row, flags = transform(adapted, 'snapshot', fingerprints[data], number)
            row['source_id'] = source
            row['market_id'] = stable_id('audit_mkt', [source, key(row['district_original']), key(row['market_name_original'])])
            row['commodity_id'] = stable_id('audit_cmd', [source, key(row['commodity_name_original'])])
            row['observation_id'] = stable_id('audit_obs', [source, fingerprints[data], number])
            row['source_payload_sha256'] = engine.digest(raw)
            row['source_record_id'] = str(raw.get('id', ''))
            row['quality_flags'] = ';'.join(sorted(flags | {'local_download_provenance_not_import_verified'}))
            row['price_checks_passed'] = 'false'  # Unknown units/provenance cannot pass.
            row['_source_verified'] = False
            row['_raw_path'] = str(data.relative_to(ROOT))
            if counts[pack({k: v for k, v in raw.items() if k != 'id'})] > 1:
                row['quality_flags'] += ';duplicate_local_payload'
            converted.append(row)
        accepted.extend(converted)
        inventory.append(dict(path=str(data.relative_to(ROOT)), status='locally_completed_not_import_verified',
                              rows=len(records), source_id=source, canonical_collector_sha256=digest,
                              file_sha256=fingerprints[data], publisher_authentication='not established by local files'))
    for path in sorted(live.glob('*.jsonl')):
        if path not in associated:
            records = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
            inventory.append(dict(path=str(path.relative_to(ROOT)), status='excluded_no_completion_marker',
                                  rows=len(records), file_sha256=fingerprints[path]))
    return accepted, inventory


def audit(bundle, datasets, live, output, today):
    bundle, datasets, live, output = [Path(p).resolve() for p in (bundle, datasets, live, output)]
    require(not output.exists(), 'Choose a new output directory')
    manifest_path = bundle / 'manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    # Reject silently omitted new CSV datasets: extend an existing adapter first.
    expected_csv = {datasets / x['path'] for x in manifest['sources']}
    require(set(datasets.rglob('*.csv')) == expected_csv, 'Uninventoried raw CSV: update source audit first')
    inputs = set(datasets.rglob('*')) | set(live.rglob('*'))
    inputs = {p for p in inputs if p.is_file()}
    inputs |= {manifest_path, *(bundle / x['path'] for x in manifest['outputs'])}
    inputs |= {ROOT / 'Backend/app/development_crops.json', ROOT / 'Backend/app/forecast_engine.py',
               ROOT / 'ForecastingScope/SCOPE.txt', ROOT / 'ForecastingScope/PAPER_REVIEW.txt',
               ROOT / 'Docs/Forecasting_Agricultural_Commodity_Prices_Using_Model_Selection_Framework_With_Time_Series_Features_and_Forecast_Horizons.pdf'}
    inputs |= {Path(__file__).resolve(), ROOT/'scripts/prepare_forecast_research.py',
               ROOT/'scripts/standardize_karnataka.py', ROOT/'scripts/verify_karnataka.py',
               ROOT/'scripts/audit_apmc.py'}
    fingerprints = {p: sha256(p) for p in sorted(inputs)}
    for item in manifest['inputs']:
        require(fingerprints[datasets/item['path']] == item['sha256'], 'Original input differs from bundle: '+item['path'])
    print('Original hashes matched; verifying bundle lineage and all output hashes.', flush=True)
    with redirect_stdout(io.StringIO()) as verification:
        verify(bundle)
    original_verification = json.loads(verification.getvalue())
    completed_rows, downloads = live_inputs(live, fingerprints)
    directories = {}
    for kind in ('market', 'commodity'):
        with (bundle/(kind+'_directory.csv')).open(encoding='utf-8', newline='') as stream:
            directories[kind] = {r['id']: r for r in csv.DictReader(stream)}
    for row in completed_rows:
        for kind, field in (('market', 'market_name_original'), ('commodity', 'commodity_name_original')):
            ident = row[kind+'_id']
            entry = directories[kind].setdefault(ident, dict(id=ident, source_id=row['source_id'], names_json='[]'))
            entry['names_json'] = pack(sorted(set(json.loads(entry['names_json'])) | {row[field]}))
    # Existing grouping projection, extended with source namespace and origin as
    # already specified by SERIES_FIELDS. Unknown values remain empty strings.
    counts, quality, crop_counts, market_counts = Counter(), Counter(), Counter(), Counter()
    output.mkdir(parents=True, exist_ok=False)
    matrix, monthly, eligible, missing = [], [], [], []
    exclusion_counts, eligible_counts = Counter(), Counter()
    lineage_count = 0
    with gzip.open(output/'monthly_lineage.csv.gz', 'xt', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=['series_id','month','observation_id','source_id',
            'source_file_sha256','source_record_number','raw_reference'])
        writer.writeheader()
        for identity, rows in staged_groups(bundle, completed_rows, counts, quality, crop_counts, market_counts):
            dimensions = dict(zip(SERIES_FIELDS, identity))
            sid = engine.digest(dimensions)
            months, policy, reasons, members = assess(rows, today)
            dates = [date.fromisoformat(r['date']) for r in rows if r['date']]
            observed_months = {engine.month_number(d) for d in dates}
            first, last = min(dates, default=None), max(dates, default=None)
            entry = dict(series_id=sid, **dimensions,
                crop_names=json.loads(directories['commodity'][dimensions['commodity_id']]['names_json']),
                market_names=json.loads(directories['market'][dimensions['market_id']]['names_json']),
                districts=sorted({r['district_original'] for r in rows}),
                variety_originals=sorted({r['variety_original'] for r in rows}),
                grade_originals=sorted({r['grade_original'] for r in rows}),
                origin_originals=sorted({r['origin_original'] for r in rows}),
                price_unit_originals=sorted({r['price_unit_original'] for r in rows}),
                rows=len(rows), first_date=first.isoformat() if first else '',
                last_date=last.isoformat() if last else '', distinct_dates=len(set(dates)),
                missing_date_rows=len(rows)-len(dates), observed_months=len(observed_months),
                missing_observed_months=month_gaps(observed_months),
                days_since_last_report=(today-last).days if last else '',
                missing_tail_months=[engine.month_date(n).isoformat()[:7] for n in
                    range(max(observed_months)+1,engine.month_number(today))] if observed_months else [],
                **gaps(dates), price_checks_passed_rows=sum(r['price_checks_passed']=='true' for r in rows),
                quality_counts=dict(sorted(Counter(f for r in rows for f in r['quality_flags'].split(';') if f).items())),
                row_exclusion_counts=dict(reasons), usable_months=len(months),
                usable_calendar_span=policy['calendar_months'], usable_first_month=policy['first_month'] or '',
                usable_last_month=policy['last_month'] or '', usable_missing_months=month_gaps(months),
                usable_missing_fraction=policy['missing_fraction'], thin_months=policy['thin_months'],
                ambiguous_day_rows=policy['excluded_records'].get('ambiguous_day',0),
                eligible_under_existing_history_policy=policy['eligible'], stale=policy['stale'],
                eligibility_flags=policy['flags'], input_fingerprint=policy['input_fingerprint'])
            matrix.append(entry)
            exclusion_counts.update(policy['flags'])
            for reason in policy['flags']:
                missing.append(dict(series_id=sid,source_id=dimensions['source_id'], reason=reason,
                    usable_months=len(months), usable_calendar_span=policy['calendar_months'],
                    observed_grade=dimensions['grade_key'], observed_unit=dimensions['price_unit'],
                    observed_variety=dimensions['variety_key']))
            for month, value in sorted(months.items()):
                target = dict(series_id=sid, **dimensions, month=engine.month_date(month).isoformat(),
                              modal_price=str(value), reporting_days=len(members[month]),
                              series_eligible=policy['eligible'], stale=policy['stale'])
                monthly.append(target)
                if policy['eligible']:
                    eligible.append(target)
                for r in members[month]:
                    writer.writerow(dict(series_id=sid,month=target['month'],
                        observation_id=r['observation_id'],source_id=r['source_id'],
                        source_file_sha256=r['source_file_sha256'],source_record_number=r['source_record_number'],
                        raw_reference=r.get('_raw_path') or str((bundle/'source_rows.csv.gz').relative_to(ROOT))))
                    lineage_count += 1
            eligible_counts[dimensions['source_id']] += policy['eligible']
    require({s:counts[s] for s in manifest['validation']['output_rows_by_source']} == manifest['validation']['output_rows_by_source'],
            'Bundle source counts do not reconcile')
    require(dict(quality) == manifest['validation']['flags'], 'Bundle quality counts do not reconcile')
    for kind, counter in (('commodity', crop_counts), ('market', market_counts)):
        for ident, entry in directories[kind].items():
            if 'rows' in entry:
                require(counter[ident] == int(entry['rows']), kind+' directory row count mismatch')
    write_csv(output/'coverage_matrix.csv',list(matrix[0]),matrix)
    month_fields=['series_id',*SERIES_FIELDS,'month','modal_price','reporting_days','series_eligible','stale']
    write_csv(output/'monthly_candidates.csv',month_fields,monthly)
    write_csv(output/'eligible_research_series.csv',month_fields,eligible)
    write_csv(output/'series_missing_inputs.csv',list(missing[0]) if missing else ['series_id','reason'],missing)
    candidate_records = []
    for kind, entries in directories.items():
        labels = defaultdict(set)
        for ident, entry in entries.items():
            for label in json.loads(entry['names_json']):
                labels[key(label)].add(ident)
        for label, ids in sorted(labels.items()):
            if len(ids)>1:
                candidate_records.append(dict(kind=kind, normalized_label=label, candidate_ids=sorted(ids),
                    source_ids=sorted({entries[i]['source_id'] for i in ids}), approved=False,
                    status='label_candidate_only_no_merge'))
    write_csv(output/'unresolved_label_candidates.csv',
              ['kind','normalized_label','candidate_ids','source_ids','approved','status'],candidate_records)
    configured=json.loads((ROOT/'Backend/app/development_crops.json').read_text(encoding='utf-8'))
    crop_inventory=[]
    for name in configured:
        matches=[dict(id=i,source_id=e['source_id'],names=json.loads(e['names_json']))
                 for i,e in directories['commodity'].items() if key(name) in {key(n) for n in json.loads(e['names_json'])}]
        crop_inventory.append(dict(configured_crop=name, exact_label_candidates=matches, approved_mapping=False,
            status='unresolved_mapping' if matches else 'no_exact_label_evidence_not_proof_crop_absent'))
    write_csv(output/'configured_crop_gaps.csv', ['configured_crop','exact_label_candidates','approved_mapping','status'],crop_inventory)
    print('Coverage complete; rechecking all input hashes before publication.',flush=True)
    for p, digest in fingerprints.items():
        require(sha256(p)==digest,'Input changed during audit: '+str(p))
    report=dict(completed=True, stage='coverage_and_preparation_only', as_of=today.isoformat(),
        paper=dict(doi='10.1109/ACCESS.2020.2971591',reproduction=False), policy=engine.POLICY,
        original_bundle_verification=original_verification, downloads=downloads,
        rows_by_source=dict(counts), total_rows=sum(counts.values()), series=len(matrix),
        source_scoped_crop_ids=len(directories['commodity']),source_scoped_market_ids=len(directories['market']),
        usable_monthly_candidates=len(monthly),monthly_lineage_memberships=lineage_count,
        eligible_series_by_source=dict(eligible_counts),eligible_monthly_rows=len(eligible),
        series_exclusion_counts=dict(exclusion_counts),unresolved_label_groups=len(candidate_records),
        configured_crops_without_exact_label_evidence=[r['configured_crop'] for r in crop_inventory if not r['exact_label_candidates']],
        statewide_missing_crops='not determinable: verified inventory of crops grown in Karnataka absent',
        missing_global_inputs=['verified Karnataka grown-crop catalogue','approved farmer-to-source crop/variety/grade mappings',
            'historical publication-time vintages','IEEE feature-count/list clarification and reproducible lag/split/missing-data protocol'],
        limitations=['Local archive, not live API or application DB import history; corrections/reverts cannot be reconstructed from these files.',
            'Derived operations/research bundles are not additional independent observations; failed/unmarked downloads excluded.',
            'Calendar gaps are not inferred trading-day absences. Unknown origin retained as its own identity; unknown grade/unit not filled.',
            'Monthly candidates are diagnostic only; eligibility is existing data-history policy, not evaluated forecast support or paper selector readiness.',
            'Raw byte hashes match prior manifests; historical raw row counts reused from that exact hashed inventory, not rescanned across all states.',
            'No models, historical winner labels, forecast errors, intervals, recommendations or crop suitability scores generated.'],
        input_hashes=[dict(path=str(p.relative_to(ROOT)),sha256=h,unchanged=True) for p,h in sorted(fingerprints.items())],
        output_hashes={p.name:sha256(p) for p in sorted(output.iterdir()) if p.is_file()})
    (output/'report.json').write_text(json.dumps(report,indent=2,ensure_ascii=False,allow_nan=False)+'\n',encoding='utf-8')
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle',type=Path,default=ROOT/'processed/karnataka')
    parser.add_argument('--datasets',type=Path,default=ROOT/'Datasets')
    parser.add_argument('--live',type=Path,default=ROOT/'processed/live-mandi')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--as-of',type=date.fromisoformat,required=True)
    args=parser.parse_args()
    report=audit(args.bundle,args.datasets,args.live,args.output,args.as_of)
    print(json.dumps({k:report[k] for k in ('total_rows','series','usable_monthly_candidates','eligible_monthly_rows')}))


if __name__=='__main__':
    main()
