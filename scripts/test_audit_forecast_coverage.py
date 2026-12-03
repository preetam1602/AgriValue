"""Synthetic coverage fixtures only, not research observations."""
import csv
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from audit_forecast_coverage import assess, gaps, live_inputs, month_gaps
from prepare_forecast_research import sha256


def row(day, value='100', **changes):
    result=dict(source_id='fixture',market_id='m',commodity_id='c',variety_key='v',
                grade_key='g',origin_key='',price_unit='INR/quintal',date=day,
                modal_price=value,price_checks_passed='true',quality_flags='',observation_id=day)
    return dict(result,**changes)


class CoverageTests(unittest.TestCase):
    def test_median_lineage_thin_month_and_incomplete_month(self):
        rows=[row(f'2026-10-{d:02}',str(d*10)) for d in range(1,6)]
        rows += [row('2026-11-01'),row('2026-12-01')]
        months, policy, _, members=assess(rows,date(2026,12,3))
        self.assertEqual([str(v) for v in months.values()],['30'])
        self.assertEqual(sum(map(len,members.values())),5)
        self.assertEqual(policy['thin_months'],1)
        self.assertEqual(policy['excluded_records']['incomplete_or_future_month'],1)
        self.assertFalse(policy['eligible'])

    def test_unknown_grade_units_dates_and_provenance_never_fill(self):
        records=[row('2026-10-01',grade_key=''),row('2026-10-02',price_unit=''),
                 row('',observation_id='null-date'),row('2026-10-04',_source_verified=False)]
        months, policy, reasons, _=assess(records,date(2026,12,3))
        self.assertEqual(months,{})
        self.assertEqual(reasons['unknown_grade'],1)
        self.assertEqual(reasons['unknown_unit'],1)
        self.assertEqual(reasons['unverified_local_download_provenance'],1)
        self.assertEqual(policy['excluded_records']['missing_reporting_date'],1)
        self.assertEqual(records[0]['grade_key'],'')

    def test_conflicting_or_equal_daily_duplicates_are_not_averaged(self):
        records=[row(f'2026-10-{d:02}') for d in range(1,7)]
        records.append(row('2026-10-01','900',observation_id='correction-with-no-import-order'))
        months,policy,_,members=assess(records,date(2026,12,3))
        self.assertEqual(policy['excluded_records']['ambiguous_day'],2)
        self.assertEqual([str(v) for v in months.values()],['100'])
        self.assertTrue(all(r['date']!='2026-10-01' for group in members.values() for r in group))

    def test_history_gate_is_not_model_training(self):
        records=[]
        for year in (2023,2024,2025):
            for month in range(1,13):
                records += [row(date(year,month,day).isoformat()) for day in range(1,6)]
        months,policy,_,_=assess(records,date(2026,1,3))
        self.assertTrue(policy['eligible'])
        self.assertEqual(len(months),36)
        self.assertFalse(policy['stale'])

    def test_calendar_gaps_do_not_invent_trading_dates(self):
        result=gaps([date(2026,1,1),date(2026,1,4)])
        self.assertEqual(result['internal_missing_calendar_days'],2)
        self.assertEqual(month_gaps({2026*12,2026*12+2}),['2026-02'])

    def test_completed_download_lf_digest_and_incomplete_exclusion(self):
        # Use a root-relative temporary fixture because report pointers are rooted.
        from audit_forecast_coverage import ROOT, engine
        with tempfile.TemporaryDirectory(dir=ROOT/'tmp') as temp:
            folder=Path(temp)
            raw=dict(state='Karnataka',district='D',market='M',commodity='C',variety='V',
                     grade='G',arrival_date='25/11/2026',min_price=1,max_price=3,modal_price=2)
            canonical=json.dumps(raw,sort_keys=True,ensure_ascii=False,separators=(',',':'))+'\n'
            data=folder/'complete.jsonl'
            data.write_bytes(canonical.replace('\n','\r\n').encode())
            with data.with_suffix('.csv').open('w',newline='',encoding='utf-8-sig') as f:
                writer=csv.DictWriter(f,fieldnames=list(raw));writer.writeheader();writer.writerow(raw)
            summary=folder/'complete.summary.json'
            summary.write_text(json.dumps(dict(status='completed',rows=1,expected_total=1,
                sha256=engine.hashlib.sha256(canonical.encode()).hexdigest())),encoding='utf-8')
            incomplete=folder/'incomplete.jsonl';incomplete.write_text(canonical,encoding='utf-8')
            converted,inventory=live_inputs(folder,{p:sha256(p) for p in folder.iterdir()})
            self.assertEqual(len(converted),1)
            self.assertEqual(converted[0]['price_unit'],'')
            self.assertFalse(converted[0]['_source_verified'])
            self.assertEqual(inventory[1]['status'],'excluded_no_completion_marker')
            summary.write_text(summary.read_text().replace('"expected_total": 1','"expected_total": 2'))
            with self.assertRaisesRegex(ValueError,'count mismatch'):
                live_inputs(folder,{p:sha256(p) for p in folder.iterdir()})


if __name__=='__main__':
    unittest.main()
