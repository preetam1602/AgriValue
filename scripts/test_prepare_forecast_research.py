"""Small artificial parser fixtures only; these are never training data."""
import csv
import gzip
import json
from pathlib import Path
import tempfile
import unittest

from prepare_forecast_research import SERIES_FIELDS, prepare, sha256


class ResearchPreparationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bundle = self.root / 'bundle'
        self.bundle.mkdir()
        self.output = self.root / 'output'
        with (self.bundle / 'commodity_directory.csv').open('w', newline='', encoding='utf-8') as stream:
            writer = csv.DictWriter(stream, fieldnames=['id', 'rows'])
            writer.writeheader()
            writer.writerow({'id': 'fixture-crop', 'rows': 2})
        row = {field: '' for field in SERIES_FIELDS}
        row.update(source_id='fixture-source', market_id='fixture-market', commodity_id='fixture-crop',
                   date='2025-01-01', quality_flags='unknown_price_unit', price_checks_passed='false',
                   arrival_quantity='', arrival_unit='', observation_id='fixture-one', modal_price='123.400')
        self.rows = [row, dict(row, observation_id='fixture-two', date='2025-03-01')]
        with gzip.open(self.bundle / 'price_observations.csv.gz', 'wt', newline='', encoding='utf-8') as stream:
            writer = csv.DictWriter(stream, fieldnames=list(row))
            writer.writeheader()
            writer.writerows(self.rows)
        self.write_manifest()

    def write_manifest(self):
        outputs = [{'path': name, 'sha256': sha256(self.bundle / name)}
                   for name in ('commodity_directory.csv', 'price_observations.csv.gz')]
        (self.bundle / 'manifest.json').write_text(json.dumps({'outputs': outputs}), encoding='utf-8')

    def test_preserves_unknown_fields_and_price_strings_without_filling_gaps(self):
        report = prepare(self.bundle, self.output, ['fixture-crop'])
        with (self.output / 'observations.csv').open(newline='', encoding='utf-8') as stream:
            self.assertEqual(list(csv.DictReader(stream)), self.rows)
        with (self.output / 'series.csv').open(newline='', encoding='utf-8') as stream:
            summary = next(csv.DictReader(stream))
        self.assertEqual(summary['observed_calendar_months'], '2')
        self.assertEqual(summary['missing_grade_rows'], '2')
        self.assertEqual(summary['price_checks_passed_rows'], '0')
        self.assertEqual(report['forecast_status'], 'not_trained; full paper methodology required')
        self.assertEqual(report['output_hashes']['observations.csv'], sha256(self.output / 'observations.csv'))

    def test_rejects_corrupted_input_before_creating_output(self):
        with (self.bundle / 'commodity_directory.csv').open('a', encoding='utf-8') as stream:
            stream.write('changed')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            prepare(self.bundle, self.output, ['fixture-crop'])
        self.assertFalse(self.output.exists())

    def test_unknown_selection_does_not_create_output(self):
        with self.assertRaisesRegex(ValueError, 'not found'):
            prepare(self.bundle, self.output, ['missing-crop'])
        self.assertFalse(self.output.exists())

    def test_existing_artifact_is_not_overwritten(self):
        prepare(self.bundle, self.output, ['fixture-crop'])
        fingerprint = sha256(self.output / 'report.json')
        with self.assertRaises(FileExistsError):
            prepare(self.bundle, self.output, ['fixture-crop'])
        self.assertEqual(sha256(self.output / 'report.json'), fingerprint)

    def test_failed_count_check_has_no_completion_report(self):
        path = self.bundle / 'commodity_directory.csv'
        path.write_text('id,rows\nfixture-crop,3\n', encoding='utf-8')
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, 'count mismatch'):
            prepare(self.bundle, self.output, ['fixture-crop'])
        self.assertFalse((self.output / 'report.json').exists())


if __name__ == '__main__':
    unittest.main()
