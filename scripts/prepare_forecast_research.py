"""Extract explicitly selected commodity identities for offline research, not training.

Standard library only. Preserve source rows and missing values without merging
sources, imputing prices, selecting a model, or producing recommendations.
"""
import argparse
from collections import Counter
import csv
import gzip
import hashlib
import json
from pathlib import Path


PAPER = {
    'title': 'Explainable AI-Based Crop Price Prediction Model for Robust Stakeholder Decision-Making',
    'doi': '10.1109/IC2PCT68894.2026.11584437',
    'url': 'https://ieeexplore.ieee.org/abstract/document/11584437',
    'evidence_level': 'abstract_only; full methodology not reviewed',
    'abstract_describes': [
        'historical commodity prices, agro-climatic variables, market arrivals and macroeconomic indicators',
        'BiLSTM plus gradient boosting for multi-step forecasting',
        'SHAP, LIME and permutation importance',
        'dashboard with prediction intervals and scenario analysis',
    ],
    'unverified_details': [
        'dataset identities and exact feature definitions',
        'sampling frequency, preprocessing and missing-data handling',
        'forecast horizons, network architecture and hyperparameters',
        'hybrid model coupling and chronological evaluation procedure',
        'prediction interval construction',
        'farmer selling/storage decision objective and constraints',
    ],
}
SERIES_FIELDS = ('source_id', 'market_id', 'commodity_id', 'variety_key',
                 'grade_key', 'origin_key', 'price_unit')


def sha256(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def checked_inputs(bundle):
    manifest_path = bundle / 'manifest.json'
    manifest_hash = sha256(manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    result = {'manifest.json': manifest_hash}
    for name in ('commodity_directory.csv', 'price_observations.csv.gz'):
        entries = [entry for entry in manifest['outputs'] if entry['path'] == name]
        if len(entries) != 1 or sha256(bundle / name) != entries[0]['sha256']:
            raise ValueError('Missing or mismatched manifest checksum: ' + name)
        result[name] = entries[0]['sha256']
    return result


def prepare(bundle, output, commodity_ids):
    bundle, output = Path(bundle).resolve(), Path(output).resolve()
    requested = set(commodity_ids)
    if not requested:
        raise ValueError('Select at least one explicit commodity identity')
    fingerprints = checked_inputs(bundle)
    with (bundle / 'commodity_directory.csv').open(encoding='utf-8', newline='') as stream:
        selected = [row for row in csv.DictReader(stream) if row['id'] in requested]
    if {row['id'] for row in selected} != requested:
        raise ValueError('Requested commodity identity not found in bundle')
    # A new directory prevents overwriting a previous research artifact.
    output.mkdir(parents=True, exist_ok=False)
    counts = Counter()
    quality = Counter()
    series = {}
    retained = 0
    with gzip.open(bundle / 'price_observations.csv.gz', 'rt', encoding='utf-8', newline='') as stream:
        reader = csv.DictReader(stream)
        with (output / 'observations.csv').open('x', encoding='utf-8', newline='') as destination:
            writer = csv.DictWriter(destination, fieldnames=reader.fieldnames)
            writer.writeheader()
            for row in reader:
                if row['commodity_id'] not in requested:
                    continue
                writer.writerow(row)  # Every selected canonical field and value survives.
                retained += 1
                counts[row['source_id']] += 1
                quality.update(filter(None, row['quality_flags'].split(';')))
                key = tuple(row[field] for field in SERIES_FIELDS)
                if key not in series:
                    series[key] = {
                        'rows': 0, 'dates': Counter(), 'months': set(),
                        'price_checks_passed_rows': 0, 'arrival_quantity_present_rows': 0,
                        'arrival_with_unit_rows': 0, 'missing_grade_rows': 0,
                        'missing_price_unit_rows': 0,
                    }
                item = series[key]
                item['rows'] += 1
                if row['date']:
                    item['dates'][row['date']] += 1
                    item['months'].add(row['date'][:7])
                item['price_checks_passed_rows'] += row['price_checks_passed'] == 'true'
                item['arrival_quantity_present_rows'] += bool(row['arrival_quantity'])
                item['arrival_with_unit_rows'] += bool(row['arrival_quantity'] and row['arrival_unit'])
                item['missing_grade_rows'] += not bool(row['grade_key'])
                item['missing_price_unit_rows'] += not bool(row['price_unit'])
    expected = sum(int(row['rows']) for row in selected)
    if retained != expected:
        raise ValueError(f'Directory count mismatch: expected {expected}, read {retained}')
    summaries = []
    for key, item in sorted(series.items()):
        dates = item.pop('dates')
        months = item.pop('months')
        summaries.append(dict(zip(SERIES_FIELDS, key), **item,
            first_date=min(dates, default=''), last_date=max(dates, default=''),
            distinct_reporting_dates=len(dates), observed_calendar_months=len(months),
            dates_with_multiple_rows=sum(count > 1 for count in dates.values())))
    with (output / 'series.csv').open('x', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(summaries[0]) if summaries else SERIES_FIELDS)
        writer.writeheader()
        writer.writerows(summaries)
    # A failed or interrupted run has no report.json completion marker.
    for name, fingerprint in fingerprints.items():
        if sha256(bundle / name) != fingerprint:
            raise ValueError('Input changed during extraction: ' + name)
    report = {
        'stage': 'data_inventory_only', 'completed': True,
        'paper': PAPER, 'selected_commodity_identities': selected,
        'input_hashes': fingerprints, 'script_sha256': sha256(Path(__file__)),
        'selected_rows': retained, 'rows_by_source': dict(sorted(counts.items())),
        'series_count': len(summaries), 'quality_flag_counts': dict(sorted(quality.items())),
        'max_observed_calendar_months_by_source': {
            source: max(row['observed_calendar_months'] for row in summaries if row['source_id'] == source)
            for source in sorted(counts)
        },
        'forecast_status': 'not_trained; full paper methodology required',
        'recommendation_status': 'not_implemented; no verified decision rule from paper',
        'limitations': [
            'Checksums verify consistency with the local bundle, not publisher accuracy.',
            'Commodity IDs are explicitly selected, not approved cross-source equivalences.',
            'Observed months count any supplied row, including failed price checks; not model eligibility.',
            'Price checks passed is the existing pipeline flag, not training readiness.',
            'Unknown grades and units remain unknown; sources and series are not merged.',
            'No agro-climatic or macroeconomic feature dataset is joined by this step.',
            'Existing monthly-v1 models and thresholds are not a reproduction of the paper.',
            'No prices, costs, forecast ranges, thresholds or recommendation scores are invented.',
        ],
        'output_hashes': {name: sha256(output / name) for name in ('observations.csv', 'series.csv')},
    }
    with (output / 'report.json').open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write('\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--commodity-id', action='append', required=True)
    args = parser.parse_args()
    report = prepare(args.bundle, args.output, args.commodity_id)
    print(json.dumps({key: report[key] for key in
                     ('stage', 'selected_rows', 'rows_by_source', 'series_count',
                      'max_observed_calendar_months_by_source', 'forecast_status')}))


if __name__ == '__main__':
    main()
