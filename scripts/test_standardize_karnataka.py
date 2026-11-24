"""Transformation, conflict, lineage and byte-repeatability tests on tiny inputs."""
import csv
import gzip
import json
from pathlib import Path
import tempfile
import unittest

import audit_apmc as audit
import standardize_karnataka as pipeline
import verify_karnataka


def record(source, **changes):
    spec = audit.SPECS[source]
    row = {c: '' for c in spec.values() if isinstance(c, str)}
    row.update({c: '' for c in spec['prices']})
    for field, value in dict(state='Karnataka', district='D', market='M', commodity='Ragi',
                             variety='Local', detail='NR' if source == 'old' else 'FAQ',
                             date='21/11/2026' if source == 'snapshot' else '2026-11-21').items():
        row[spec[field]] = value
    for c, value in zip(spec['prices'], ['10.0', '30.00', '20']):
        row[c] = value
    if source != 'snapshot':
        row.update(id='1', latitude='12.0', longitude='77.0', state_code='29', district_code='001')
        row[spec['market_code']] = '001'
        row[spec['arrival']] = '2.50'
        row[spec['arrival_unit']] = 'Metric Tonnes' if source == 'new' else 'Tonnes'
        row[spec['price_unit']] = 'Rs./Quintal' if source == 'new' else 'Rs/Quintal'
    if source == 'new':
        row['commodity_id'] = '007'
        row['year_of_establishment'] = '1950'
    row.update(changes)
    return row


def read_gzip(path):
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as f:
        return list(csv.DictReader(f))


class StandardizeTests(unittest.TestCase):
    def test_unit_priority_and_original_preservation(self):
        raw = record('old', arrivals_unit='Nos', price_unit='Rs/Number', market_center='  M  ')
        r, flags = pipeline.transform(raw, 'old', 'abc', 2)
        self.assertEqual(r['arrival_unit'], 'number')
        self.assertEqual(r['price_unit'], 'INR/number')
        self.assertEqual(r['market_name_original'], '  M  ')
        self.assertEqual(r['market_code_original'], '001')
        self.assertEqual(r['origin_original'], 'NR')
        self.assertEqual(r['grade_original'], '')
        self.assertIn('arrival_unit_differs_from_old_codebook', flags)
        self.assertEqual(r['arrival_quantity'], '2.50')
        new, _ = pipeline.transform(record('new'), 'new', 'abc', 2)
        self.assertNotEqual(r['market_id'], new['market_id'])

    def test_no_price_invention_and_dates(self):
        r, flags = pipeline.transform(record('old', min_price='0', max_price='', modal_price='Infinity'), 'old', 'abc', 2)
        self.assertEqual((r['min_price'], r['max_price'], r['modal_price']), ('0', '', ''))
        self.assertEqual(r['modal_price_original'], 'Infinity')
        self.assertIn('nonpositive_price:min_price', flags)
        self.assertIn('missing_price:max_price', flags)
        self.assertIn('invalid_price:modal_price', flags)
        self.assertEqual(pipeline.parsed_date('21/11/2026', 'old'), '')
        self.assertEqual(pipeline.parsed_date('31/02/2026', 'snapshot'), '')
        snap, flags = pipeline.transform(record('snapshot'), 'snapshot', 'abc', 2)
        self.assertEqual(snap['date'], '2026-11-21')
        self.assertEqual((snap['currency'], snap['price_unit'], snap['arrival_quantity']), ('', '', ''))
        self.assertIn('unknown_price_unit', flags)
        r, flags = pipeline.transform(record('new', min_price='30', max_price='10', modal_price=''), 'new', 'abc', 2)
        self.assertIn('price_order_violation', flags)

    def test_numeric_conflicts_ignore_decimal_scale(self):
        a, _ = pipeline.transform(record('old'), 'old', 'abc', 2)
        b, _ = pipeline.transform(record('old', min_price='10', max_price='30.0',
                                         modal_price='20.00', arrivals_tonnes='2.5000'), 'old', 'abc', 3)
        self.assertEqual(pipeline.value_signature(a), pipeline.value_signature(b))
        b['modal_price'] = '20.01'
        self.assertNotEqual(pipeline.value_signature(a), pipeline.value_signature(b))

    def test_reused_market_code_preserves_conflicting_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            directories = dict(market={}, commodity={})
            for raw in [record('old'), record('old', market_center='Different yard')]:
                r, _ = pipeline.transform(raw, 'old', 'abc', 2)
                for kind in directories:
                    ident = r[kind + '_id']
                    if ident not in directories[kind]:
                        directories[kind][ident] = pipeline.directory_entry(r, kind, 'old.csv')
                    pipeline.update_directory(directories[kind][ident], r, kind)
            conflicts, counts = pipeline.export_directories(Path(tmp), directories)
            self.assertEqual(counts['market']['directory_entries'], 1)
            self.assertEqual(counts['market']['identity_conflicts'], 1)
            self.assertIn('market_identity_conflict', conflicts.values())
            self.assertEqual(next(iter(directories['market'].values()))['names'], {'M', 'Different yard'})

    def test_end_to_end_conflicts_lineage_and_repeatability(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data, audit_dir = root / 'data', root / 'audit'
            data.mkdir()
            audit_dir.mkdir()
            rows = {
                'old': [record('old'), record('old', modal_price='25'),
                        record('old', id='2', report_date='2021-01-01')],
                'new': [record('new', market_center_name='M APMC')],
                'snapshot': [record('snapshot')],
            }
            manifest, sources = [], []
            for source in ('old', 'new', 'snapshot'):
                filename = f'apmc-arrivals-and-prices-{source}-data.csv' if source == 'old' else 'apmc-arrivals-and-prices-new-source.csv' if source == 'new' else 'snapshot.csv'
                path = data / filename
                with path.open('w', encoding='utf-8', newline='') as f:
                    writer = csv.DictWriter(f, fieldnames=list(rows[source][0]))
                    writer.writeheader()
                    writer.writerows(rows[source])
                    if source == 'old':
                        f.write('malformed\n')
                manifest.append(dict(path=filename, sha256_after=audit.digest(path)))
                sources.append(dict(source=source, counts=dict(total_rows=len(rows[source]) + (source == 'old'), karnataka_rows=len(rows[source]))))
            (audit_dir / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
            (audit_dir / 'summary.json').write_text(json.dumps(dict(sources=sources)), encoding='utf-8')
            out1, out2 = root / 'out1', root / 'out2'
            result = pipeline.run(data, out1, audit_dir)
            pipeline.run(data, out2, audit_dir)
            for p in out1.iterdir():
                self.assertEqual(audit.digest(p), audit.digest(out2 / p.name), p.name)
            verify_karnataka.verify(out1)
            observations = read_gzip(out1 / 'price_observations.csv.gz')
            self.assertEqual(len(observations), 5)
            self.assertEqual(len({r['observation_id'] for r in observations}), 5)
            raw_rows = read_gzip(out1 / 'source_rows.csv.gz')
            self.assertEqual(len(raw_rows), len(observations))
            self.assertEqual(json.loads(raw_rows[0]['raw_record_json']), rows['old'][0])
            self.assertEqual(raw_rows[0]['observation_id'], observations[0]['observation_id'])
            self.assertIn('duplicate_source_record_id', observations[0]['quality_flags'])
            self.assertIn('conflicting_values', observations[1]['quality_flags'])
            self.assertIn('cross_source_candidate_overlap', observations[3]['quality_flags'])
            self.assertEqual(observations[2]['price_checks_passed'], 'true')
            self.assertEqual(result['validation']['price_checks_passed'], {'false': 4, 'true': 1})
            self.assertEqual(len(read_gzip(out1 / 'rejected_records.csv.gz')), 1)
            self.assertEqual(result['sources'][0]['rejected_bad_width_all_states'], 1)
            for kind in ('market', 'commodity'):
                with (out1 / f'{kind}_directory.csv').open(encoding='utf-8', newline='') as f:
                    ids = {r['id'] for r in csv.DictReader(f)}
                self.assertTrue(all(r[kind + '_id'] in ids for r in observations))
            with self.assertRaisesRegex(ValueError, 'not empty'):
                pipeline.run(data, out1, audit_dir)
            (data / 'snapshot.csv').write_text('changed', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'differ from the audited inputs'):
                pipeline.run(data, root / 'out3', audit_dir)


if __name__ == '__main__':
    unittest.main()
