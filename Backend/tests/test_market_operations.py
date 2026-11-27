import csv
from datetime import datetime
import json

import pytest

from app.import_market_data import import_bundle
from app.market_coverage import finalize_coverage, generate_coverage
from app.market_drills import run_drills
from app.market_operations import artifact_database, historical, live_update
from app.market_source import CollectorSettings
from test_market_import import bundle, source_row


def test_historical_validation_replays_without_duplicate_records(tmp_path):
    out = bundle(tmp_path / 'bundle')
    database, report = tmp_path / 'history.sqlite', tmp_path / 'report.json'
    historical(database, out, report)
    result = json.loads(report.read_text(encoding='utf-8'))
    assert result['initial_import']['rows'] == 3
    assert result['repeated_import']['status'] == 'skipped'
    assert result['counts_before_repeat'] == result['counts_after_repeat']
    assert result['foreign_key_errors'] == 0
    with pytest.raises(ValueError, match='new validation database'):
        artifact_database(database, create=True)


def test_coverage_flags_latest_invalid_prices_and_unapproved_crop_mapping(tmp_path, monkeypatch):
    monkeypatch.setattr('app.market_coverage.utcnow', lambda: datetime(2026, 11, 25, 12))
    database = tmp_path / 'history.sqlite'
    engine, factory = artifact_database(database, create=True)
    out = bundle(tmp_path / 'bundle', [
        source_row('old', grade='FAQ', origin='', report_date='2026-11-20'),
        source_row('old', grade='FAQ', origin='', modal_price='0', id='2')],
        new=[source_row('new', market_center_name='Separate')],
        snapshot=[source_row('snapshot', Market='Separate snapshot')])
    import_bundle(factory, out)
    engine.dispose()
    folder, summary_file = tmp_path / 'coverage', tmp_path / 'summary.json'
    report = generate_coverage(database, folder, summary_file)
    assert report['current_observations'] == 4
    assert report['forecast_summary']['published_forecasts'] == 0
    assert report['trace_samples'] == 4
    with (folder / 'markets.csv').open(encoding='utf-8', newline='') as stream:
        market = next(row for row in csv.DictReader(stream) if row['source_id'] == 'old')
    assert market['comparable_rows'] == '1'
    assert market['fresh_supported_series'] == '0' and market['latest_supported_series'] == '0'
    with (folder / 'configured-crops.csv').open(encoding='utf-8', newline='') as stream:
        assert all(row['approved_source_mapping'] == 'False' for row in csv.DictReader(stream))
    traces = json.loads((folder / 'traceability.json').read_text(encoding='utf-8'))
    assert all(row['retained_source_row_verified'] for row in traces['samples'])
    # A cached completed assessment can finish exports without scanning history.
    recovered = finalize_coverage(database, folder, tmp_path / 'recovered-summary.json')
    assert recovered['current_observations'] == report['current_observations']
    engine, factory = artifact_database(database)
    import_bundle(factory, bundle(tmp_path / 'changed', [source_row('old', modal_price='22')]))
    engine.dispose()
    with pytest.raises(ValueError, match='Source data changed'):
        finalize_coverage(database, folder, tmp_path / 'obsolete-summary.json')


def test_recovery_drill_records_real_transactions_and_simulated_evidence(tmp_path):
    report_path = tmp_path / 'drill.json'
    run_drills(tmp_path / 'drill.sqlite', report_path)
    report = json.loads(report_path.read_text(encoding='utf-8'))
    assert report['checks_passed']
    assert report['evidence_type'].startswith('controlled synthetic')
    assert report['historical']['late_failure_rolled_back']
    assert report['historical']['explicit_reversion']['inserted_versions'] == 0
    assert report['fresh_updates']['failed']['status'] == 'failed'
    assert report['fresh_updates']['recovered']['status'] == 'completed'
    assert report['fresh_updates']['traceability_verified']


def test_missing_key_attempt_is_logged_without_changing_historical_prices(tmp_path, monkeypatch):
    database = tmp_path / 'history.sqlite'
    engine, factory = artifact_database(database, create=True)
    import_bundle(factory, bundle(tmp_path / 'bundle'))
    engine.dispose()
    monkeypatch.setattr('app.collect_market_prices.CollectorSettings',
                        lambda: CollectorSettings(_env_file=None, api_key=None))
    path = tmp_path / 'live.json'
    live_update(database, path)
    result = json.loads(path.read_text(encoding='utf-8'))
    assert result['result']['error_code'] == 'missing_api_key'
    assert result['historical_data_preserved'] and result['before'] == result['after']
