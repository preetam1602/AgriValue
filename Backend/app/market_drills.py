"""Controlled synthetic failure drills, confined to a dedicated validation database."""
import csv
from datetime import timezone
import gzip
import json
from pathlib import Path
import sys
import tempfile

import httpx
from sqlalchemy import select

from .clock import utcnow
from .collect_market_prices import collect_once
from .import_market_data import file_hash, import_bundle, latest_observations, require
from .market_models import ImportRunObservation, Market, MarketCollectionState, MarketImportRun, PriceObservation
from .market_operations import artifact_database, counts, write_report
from .market_queries import serialize
from .market_source import CollectorSettings, PROVIDER


def tiny_bundle(root, price='20', renamed=False, revision='initial'):
    # Real production pipeline; synthetic names/values are never imported into the
    # historical coverage database or claimed as real provider responses.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
    import standardize_karnataka as pipeline
    from audit_apmc import SPECS
    root.mkdir()
    data, audit, output = root / 'data', root / 'audit', root / 'out'
    data.mkdir()
    audit.mkdir()
    manifests, sources = [], []
    for source in ('old', 'new', 'snapshot'):
        spec = SPECS[source]
        row = {column: '' for column in spec.values() if isinstance(column, str)}
        for field, value in dict(state='Karnataka', district='OPERATIONS DRILL',
                market='DRILL RENAMED' if renamed and source == 'old' else 'DRILL MARKET',
                commodity='DRILL CROP', variety='DRILL VARIETY',
                detail='NR' if source == 'old' else 'FAQ',
                date='21/11/2026' if source == 'snapshot' else '2026-11-21').items():
            row[spec[field]] = value
        row.update(zip(spec['prices'], ['10', '30', price if source == 'old' else '20']))
        if source != 'snapshot':
            row.update(id=revision, state_code='29', district_code='001', latitude='12', longitude='77')
            row[spec['market_code']] = '001'
            row[spec['arrival']] = '2'
            row[spec['arrival_unit']] = 'Tonnes' if source == 'old' else 'Metric Tonnes'
            row[spec['price_unit']] = 'Rs/Quintal' if source == 'old' else 'Rs./Quintal'
        if source == 'new':
            row.update(commodity_id='001', year_of_establishment='1950')
        filename = {'old': 'apmc-arrivals-and-prices-old-data.csv',
                    'new': 'apmc-arrivals-and-prices-new-source.csv', 'snapshot': 'snapshot.csv'}[source]
        path = data / filename
        with path.open('w', encoding='utf-8', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)
        manifests.append(dict(path=filename, sha256_after=file_hash(path)))
        sources.append(dict(source=source, counts=dict(total_rows=1, karnataka_rows=1)))
    (audit / 'manifest.json').write_text(json.dumps(manifests), encoding='utf-8')
    (audit / 'summary.json').write_text(json.dumps(dict(sources=sources)), encoding='utf-8')
    pipeline.run(data, output, audit)
    return output


def invalid_canonical_unit(bundle):
    path = bundle / 'price_observations.csv.gz'
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as stream:
        reader = csv.DictReader(stream)
        fields, records = reader.fieldnames, list(reader)
    next(r for r in records if r['source_id'] == 'new')['price_unit'] = 'INR/bundle'
    with gzip.open(path, 'wt', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(records)
    manifest_path = bundle / 'manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    for item in manifest['outputs']:
        if item['path'] == path.name:
            item.update(sha256=file_hash(path), bytes=path.stat().st_size)
    manifest_path.write_text(json.dumps(manifest), encoding='utf-8')


def current_old(factory):
    with factory() as db:
        row = db.scalar(latest_observations().where(PriceObservation.source_id == 'old'))
        return dict(observation_id=row.id, modal_price=str(row.modal_price))


def replay(factory, records, fail_second_page=False):
    class Clock:
        value = 0
        def sleep(self, seconds):
            self.value += seconds
        def monotonic(self):
            return self.value
    clock = Clock()
    offsets = []
    def response(request):
        offset = int(request.url.params['offset'])
        offsets.append(offset)
        if fail_second_page and offset:
            return httpx.Response(503)
        return httpx.Response(200, json=dict(total=len(records), count=1, offset=offset,
            updated=1, records=records[offset:offset + 1]))
    config = CollectorSettings(_env_file=None, api_key='operations-drill-placeholder',
        page_size=2, max_attempts=2, min_interval_seconds=0.1)
    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        result = collect_once(factory, config, client=client, sleep=clock.sleep, monotonic=clock.monotonic)
    return dict(result, requested_offsets=offsets)


def successful_pointer(factory):
    with factory() as db:
        return db.get(MarketCollectionState, PROVIDER).last_successful_run_id


def run_drills(database, output):
    engine, factory = artifact_database(database, create=True)
    try:
        with tempfile.TemporaryDirectory(prefix='agrivalue-operations-drill-') as temporary:
            root = Path(temporary)
            first_bundle = tiny_bundle(root / 'first')
            first = import_bundle(factory, first_bundle, batch_size=1)
            repeated = import_bundle(factory, first_bundle)
            baseline = counts(factory)
            original = current_old(factory)
            bad = tiny_bundle(root / 'bad', price='22', renamed=True)
            invalid_canonical_unit(bad)
            try:
                import_bundle(factory, bad, batch_size=1)
                raise AssertionError('Invalid correction unexpectedly committed')
            except ValueError:
                pass
            require(counts(factory) == baseline and current_old(factory) == original,
                    'Late validation failure changed historical prices')
            with factory() as db:
                require(db.scalar(select(Market).where(Market.source_id == 'old')).names == ['DRILL MARKET'],
                        'Failed import changed directory names')
            recovered = import_bundle(factory, tiny_bundle(root / 'recovered', price='22', renamed=True), batch_size=1)
            corrected = current_old(factory)
            require(corrected['observation_id'] != original['observation_id']
                    and corrected['modal_price'].startswith('22'), 'Source correction not selected')
            replayed_old = import_bundle(factory, first_bundle)
            require(current_old(factory) == corrected, 'Replayed old bundle undid a correction')
            reverted = import_bundle(factory, tiny_bundle(root / 'revert', revision='new-source-revision'), batch_size=1)
            require(reverted['inserted_versions'] == 0 and current_old(factory) == original,
                    'Explicit source reversion failed to reuse its prior version')

        a = dict(state='Karnataka', district='OPERATIONS DRILL', market='DRILL LIVE A', commodity='DRILL CROP',
            variety='DRILL VARIETY', grade='FAQ', arrival_date='21/11/2026',
            min_price='10', max_price='30', modal_price='20', price_unit='Rs./Quintal')
        b = dict(a, market='DRILL LIVE B')
        b.pop('price_unit')
        fresh_first = replay(factory, [a, b])
        fresh_before_repeat = counts(factory)
        fresh_repeat = replay(factory, [a, b])
        require(fresh_repeat['status'] == 'skipped' and counts(factory) == fresh_before_repeat,
                'Repeated update duplicated records')
        fresh_correction = replay(factory, [dict(a, modal_price='22'), b])
        before_failure, pointer = counts(factory), successful_pointer(factory)
        failed = replay(factory, [dict(a, modal_price='23'), b], fail_second_page=True)
        require(failed['status'] == 'failed' and counts(factory) == before_failure
                and successful_pointer(factory) == pointer, 'Failed paginated update changed last good data')
        recovered_update = replay(factory, [dict(a, modal_price='23'), b])
        require(recovered_update['status'] == 'completed' and successful_pointer(factory) != pointer,
                'Collector did not recover after failure')
        before_reorder = counts(factory)
        reordered = replay(factory, [b, dict(a, modal_price='23')])
        require(counts(factory)['price_observations'] == before_reorder['price_observations'],
                'Reordering created new price versions')
        with factory() as db:
            active = list(db.scalars(latest_observations().where(PriceObservation.source_id == PROVIDER)))
            traced = serialize(db, active, 7)
            require(len(traced) == 2 and all(r['source_verified'] for r in traced), 'Live traceability verification failed')
            require(not next(r for r in traced if r['unit'] is None)['comparison_eligible'],
                    'Unknown-unit row became comparable')
            attempts = [dict(id=r.id, status=r.status, inserted_versions=r.inserted_versions,
                             reused_versions=r.reused_versions, previous_run_id=r.previous_run_id,
                             error_type=r.error_type) for r in db.scalars(select(MarketImportRun).order_by(MarketImportRun.id))]
        report = dict(generated_at=utcnow().replace(tzinfo=timezone.utc).isoformat(),
            evidence_type='controlled synthetic replay; not a live provider fetch', database=str(database.resolve()),
            historical=dict(initial=first, repeated=repeated, recovered=recovered,
                replayed_older_bundle=replayed_old, explicit_reversion=reverted,
                original=original, corrected=corrected, late_failure_rolled_back=True),
            fresh_updates=dict(initial=fresh_first, repeated=fresh_repeat, correction=fresh_correction,
                failed=failed, recovered=recovered_update, reordered=reordered,
                last_good_pointer_preserved_on_failure=True, traceability_verified=True,
                unknown_units_excluded=True), import_attempts=attempts,
            checks_passed=True, final_counts=counts(factory))
        write_report(output, report)
        print(json.dumps(dict(stage='recovery_drills_completed', checks_passed=True)), flush=True)
    finally:
        engine.dispose()
