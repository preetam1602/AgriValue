"""Independently reconcile completed coverage exports and their checksums."""
from collections import Counter
import csv
import gzip
import json
from pathlib import Path
import sys

from prepare_forecast_research import SERIES_FIELDS, sha256
from verify_karnataka import require


def read(path):
    with path.open(encoding='utf-8',newline='') as stream:
        return list(csv.DictReader(stream))


def verify_coverage(root):
    report=json.loads((root/'report.json').read_text(encoding='utf-8'))
    require(report['completed'] is True,'Incomplete run')
    for name,digest in report['output_hashes'].items():
        require(sha256(root/name)==digest,'Output hash mismatch: '+name)
    matrix=read(root/'coverage_matrix.csv')
    require(len(matrix)==report['series'],'Series count mismatch')
    lookup={r['series_id']:r for r in matrix}
    require(len(lookup)==len(matrix),'Duplicate series IDs')
    require(len({tuple(r[f] for f in SERIES_FIELDS) for r in matrix})==len(matrix),
            'Duplicate matrix dimensions')
    sources=Counter()
    usable=Counter()
    for r in matrix:
        sources[r['source_id']]+=int(r['rows'])
        require(int(r['rows'])>=int(r['distinct_dates']),'Impossible distinct date count')
        usable[r['series_id']]=int(r['usable_months'])
    require(dict(sources)==report['rows_by_source'],'Matrix source totals mismatch')
    require(sum(sources.values())==report['total_rows'],'Total observation mismatch')
    monthly=read(root/'monthly_candidates.csv')
    require(len(monthly)==report['usable_monthly_candidates'],'Monthly count mismatch')
    targets={(r['series_id'],r['month']):r for r in monthly}
    require(len(targets)==len(monthly),'Duplicate monthly targets')
    require(Counter(r['series_id'] for r in monthly)==+usable,'Monthly/series coverage mismatch')
    for r in monthly:
        require(all(r[f]==lookup[r['series_id']][f] for f in SERIES_FIELDS),
                'Monthly dimensions differ from matrix')
        require(r['series_eligible']==lookup[r['series_id']]['eligible_under_existing_history_policy'],
                'Eligibility differs from matrix')
        require(int(r['reporting_days'])>=report['policy']['min_days_per_month'],'Thin month exported')
    eligible=read(root/'eligible_research_series.csv')
    require(eligible==[r for r in monthly if r['series_eligible']=='True'],'Eligible export mismatch')
    require(len(eligible)==report['eligible_monthly_rows'],'Eligible count mismatch')
    members=Counter()
    seen=set()
    with gzip.open(root/'monthly_lineage.csv.gz','rt',encoding='utf-8',newline='') as stream:
        for r in csv.DictReader(stream):
            pair=(r['series_id'],r['month'])
            require(pair in targets,'Lineage without monthly target')
            require(r['source_id']==lookup[r['series_id']]['source_id'],'Lineage source changed')
            require(r['observation_id'] not in seen,'Observation contributes more than once')
            require(r['raw_reference'] and len(r['source_file_sha256'])==64,'Missing raw lineage')
            seen.add(r['observation_id'])
            members[pair]+=1
    require(sum(members.values())==report['monthly_lineage_memberships'],'Lineage total mismatch')
    require(all(members[pair]==int(r['reporting_days']) for pair,r in targets.items()),
            'Monthly contributor count mismatch')
    return dict(verified=True,series=len(matrix),observations=sum(sources.values()),
                monthly_targets=len(monthly),eligible_monthly_rows=len(eligible),
                contributing_observations=len(seen),output_hashes=len(report['output_hashes']))


if __name__=='__main__':
    print(json.dumps(verify_coverage(Path(sys.argv[1])),indent=2))
