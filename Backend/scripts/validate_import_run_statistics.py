"""Compare missing/refreshed run statistics using a rolled-back TEMP run copy.

History tables are read, never written or analyzed. Only the session-local copy
of market_import_runs is analyzed; no settings or public catalog changes persist.
"""
from datetime import datetime,timezone
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from sqlalchemy import text
from app.db import engine

OUT=Path(__file__).resolve().parents[2]/'audits/performance/import-run-statistics-validation.json'


def main():
    result={'generated_at':datetime.now(timezone.utc).isoformat(),'phases':[],
        'scope':'TEMP copy of import runs; real history read-only; two sequential EXPLAIN ANALYZE samples per phase; all changes rolled back'}
    sql="""SELECT count(p.record_key) FROM public.price_observations p
        JOIN public.market_import_rows l ON l.observation_id=p.id
        JOIN pg_temp.market_import_runs r ON r.id=l.run_id WHERE r.status='completed'"""
    with engine.connect() as c:
        transaction=c.begin()
        try:
            c.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            c.exec_driver_sql("SET LOCAL statement_timeout='45s'")
            c.exec_driver_sql("SET LOCAL lock_timeout='2s'")
            c.exec_driver_sql('CREATE TEMP TABLE market_import_runs (LIKE public.market_import_runs INCLUDING ALL) ON COMMIT DROP')
            c.exec_driver_sql('INSERT INTO pg_temp.market_import_runs SELECT * FROM public.market_import_runs')
            for name in ('before_analyze','after_analyze'):
                if name=='after_analyze':c.exec_driver_sql('ANALYZE pg_temp.market_import_runs')
                entries=[]
                for _ in range(2):
                    with c.begin_nested() as savepoint:
                        try:
                            plan=c.execute(text('EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) '+sql)).scalar_one()[0]
                            entries.append(dict(status='completed',execution_ms=plan['Execution Time'],plan=plan))
                        except Exception as exc:
                            code=getattr(getattr(exc,'orig',None),'sqlstate',None)
                            savepoint.rollback()
                            entries.append(dict(status='canceled' if code=='57014' else 'error',sqlstate=code))
                times=[e['execution_ms'] for e in entries if e['status']=='completed']
                result['phases'].append(dict(name=name,samples=entries,median_ms=statistics.median(times) if times else None))
                OUT.write_text(json.dumps(result,indent=2),encoding='utf-8')
                print(name,[e.get('execution_ms',e['status']) for e in entries],flush=True)
        finally:
            transaction.rollback()


if __name__=='__main__':main()
