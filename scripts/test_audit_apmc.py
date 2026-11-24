"""Small independent fixtures for audit definitions. Run: python -m unittest discover -s scripts -p test_audit_apmc.py"""
import csv
from pathlib import Path
import sqlite3
import tempfile
import unittest

import audit_apmc as audit


class AuditTests(unittest.TestCase):
    def test_old_schema_id_exclusion_and_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            header = ['id', 'report_date', 'state_name', 'district_name', 'market_center',
                      'market_code', 'commodity', 'variety', 'origin', 'arrivals_tonnes',
                      'arrivals_unit', 'min_price', 'max_price', 'modal_price', 'price_unit']
            row = ['1', '2021-01-01', 'Karnataka', 'D', 'M', '100', 'Ragi', 'Local',
                   'NR', '0', 'Tonnes', '0', '30', '20', 'Rs/Quintal']
            path = out / 'old.csv'
            audit.export_csv(path, header, [row, ['2'] + row[1:]])
            db = sqlite3.connect(':memory:')
            db.execute('CREATE TABLE records(source,line,day,district,market,market_code,'
                       'commodity,variety,detail,logical_key,cross_key,full_hash,payload_hash,prices)')
            result = audit.scan(path, 'old', db, out)
            audit.analyze(db, out, [result])
            self.assertEqual(result['duplicates']['exact_including_id']['excess_rows'], 0)
            self.assertEqual(result['duplicates']['exact_excluding_id']['excess_rows'], 1)
            self.assertEqual(result['counts']['zero_arrivals'], 2)
            self.assertEqual(result['missing_by_column'], {})
            self.assertEqual(result['karnataka_date_range'], ['2021-01-01', '2021-01-01'])
            db.close()

    def test_dates_and_numbers(self):
        self.assertEqual(audit.parse_date('21/11/2026'), '2026-11-21')
        self.assertEqual(audit.parse_date('2025-02-29'), '')
        self.assertEqual(audit.numeric('0'), 0)
        self.assertIsNone(audit.numeric('NaN'))
        self.assertFalse(audit.missing('NR'))

    def test_duplicates_missing_and_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            # Every required snapshot field is present, but source state casing varies.
            header = ['State', 'District', 'Market', 'Commodity', 'Variety', 'Grade',
                      'Arrival_Date', 'Min_x0020_Price', 'Max_x0020_Price', 'Modal_x0020_Price']
            row = [' Karnataka ', 'D', 'M APMC', 'Ragi', 'Local', 'FAQ', '21/11/2026', '10', '30', '20']
            rows = [row, row, row[:5] + ['Other'] + row[6:],
                    row[:4] + ['NA'] + row[5:],
                    row[:6] + ['31/02/2026'] + row[7:],
                    ['Kerala'] + row[1:], row[:-1]]
            path = out / 'fixture.csv'
            audit.export_csv(path, header, rows)
            db = sqlite3.connect(':memory:')
            db.execute('CREATE TABLE records(source,line,day,district,market,market_code,'
                       'commodity,variety,detail,logical_key,cross_key,full_hash,payload_hash,prices)')
            result = audit.scan(path, 'snapshot', db, out)
            self.assertEqual(result['counts']['total_rows'], 7)
            self.assertEqual(result['counts']['karnataka_rows'], 5)
            self.assertEqual(result['counts']['malformed_rows'], 1)
            self.assertEqual(result['missing_by_column']['Variety'], 1)
            self.assertEqual(result['counts']['invalid_or_missing_dates_karnataka'], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM records WHERE cross_key IS NULL').fetchone()[0], 2)
            # A second source has identical candidate keys and numeric prices, but
            # a different grade: candidate overlap is broader than exact duplication.
            db.execute("INSERT INTO records SELECT 'new',line,day,district,market,market_code,"
                       "commodity,variety,'Different',logical_key,cross_key,full_hash,payload_hash,prices "
                       "FROM records WHERE line=2")
            second = dict(source='new')
            overlaps = audit.analyze(db, out, [result, second])
            self.assertEqual(result['duplicates']['exact_including_id']['excess_rows'], 1)
            self.assertEqual(result['duplicates']['logical_key']['excess_rows'], 1)
            self.assertEqual(overlaps[0]['candidate_keys'], 1)
            self.assertEqual(overlaps[0]['snapshot_rows_on_candidate_keys'], 3)
            self.assertEqual(overlaps[0]['matching_key_price_triplets'], 1)
            audit.dimension_overlaps(out, [result, second], overlaps)
            self.assertEqual(overlaps[0]['shared_normalized_dimensions_without_date'],
                             {'markets': 1, 'commodities': 1, 'commodity_varieties': 1})
            with (out / 'snapshot_markets_coverage.csv').open(newline='', encoding='utf-8') as f:
                coverage = list(csv.DictReader(f))
            self.assertEqual(coverage[0]['rows'], '5')
            self.assertEqual(coverage[0]['reporting_days'], '1')
            db.close()


if __name__ == '__main__':
    unittest.main()
