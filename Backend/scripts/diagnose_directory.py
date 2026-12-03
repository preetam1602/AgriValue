"""Bounded SELECT/EXPLAIN-only diagnostics; never executes DDL or maintenance.

Run from Backend: .venv/Scripts/python.exe scripts/diagnose_directory.py --case metadata
Use --case NAME repeatedly, or --case all. Completed cases are retained unless
--repeat is supplied. Session-local timeout/lock guards disappear on rollback.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import func, select, text, event
from sqlalchemy.orm import Session
from app import market_queries as queries
from app.db import engine
from app.market_models import Market, PriceObservation as P, ImportRunObservation, MarketImportRun
from app.market_queries import current_records
from app.import_market_data import latest_observations

OUT = Path(__file__).resolve().parents[2] / 'audits/performance/directory-diagnostics.json'
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--case', action='append', default=[])
parser.add_argument('--repeat', action='store_true')
args = parser.parse_args()
data = json.loads(OUT.read_text(encoding='utf-8')) if OUT.exists() else {'created_at': datetime.now(timezone.utc).isoformat(), 'cases': []}


def save():
    OUT.write_text(json.dumps(data, indent=2, default=str), encoding='utf-8')


def run(name, sql, budget=30, analyze=True, params=None):
    if not args.repeat and any(c['name'] == name for c in data['cases']):
        return
    entry = dict(name=name, started_at=datetime.now(timezone.utc).isoformat(), timeout_seconds=budget)
    with engine.connect() as c:
        c.execute(text('SET TRANSACTION READ ONLY'))
        c.execute(text("SELECT set_config('statement_timeout', :timeout, true)"), {'timeout': f'{budget}s'})
        c.execute(text("SET LOCAL lock_timeout = '2s'"))
        c.execute(text("SET LOCAL idle_in_transaction_session_timeout = '15s'"))
        start = perf_counter()
        entry['sql'] = sql
        try:
            if analyze:
                entry['explain'] = c.execute(text('EXPLAIN (ANALYZE, BUFFERS, VERBOSE, SETTINGS, FORMAT JSON) ' + sql), params or {}).scalar_one()[0]
            else:
                entry['rows'] = [dict(r) for r in c.execute(text(sql), params or {}).mappings()]
            entry['status'] = 'completed'
        except Exception as exc:
            code = getattr(getattr(exc, 'orig', None), 'sqlstate', None)
            entry.update(status='canceled' if code == '57014' else 'error', sqlstate=code, error_type=type(exc).__name__)
        finally:
            entry['client_elapsed_ms'] = round((perf_counter()-start)*1000, 3)
            c.rollback()
    data['cases'].append(entry)
    save()
    print(name, entry['status'], entry['client_elapsed_ms'], flush=True)


def sql(statement):
    return str(statement.compile(engine, compile_kwargs={'literal_binds': True}))


def directory(source=None, offset=0, limit=101):
    records = current_records(source_id=source).subquery()
    availability = select(records.c.market_id, func.min(records.c.price_date).label('first_date'),
                          func.max(records.c.price_date).label('last_date')).group_by(records.c.market_id).subquery()
    statement = select(Market, availability.c.first_date, availability.c.last_date).join(
        availability, availability.c.market_id == Market.id).order_by(Market.id)
    return statement if limit is None else statement.offset(offset).limit(limit)


def diagnostic_directory_for_completed_ids(ids):
    # Snapshot-only comparison: retains the status check and ranking, but also
    # supplies observed completed IDs. Not a general replacement for the route.
    records = latest_observations(ImportRunObservation.run_id.in_(ids)).where(
        func.lower(func.trim(P.standardized_record['state_original'].as_string())) == 'karnataka').subquery()
    availability = select(records.c.market_id, func.min(records.c.price_date).label('first_date'),
                          func.max(records.c.price_date).label('last_date')).group_by(records.c.market_id).subquery()
    return select(Market, availability.c.first_date, availability.c.last_date).join(
        availability, availability.c.market_id == Market.id).order_by(Market.id).limit(101)


def single_pass_directory(source=None, materialize_candidates=False):
    # Read-only prototype for a MIN/MAX availability aggregate only. Duplicate
    # memberships cannot alter MIN/MAX; dense_rank still preserves tied versions.
    candidates=select(P.id,P.record_key,P.market_id,P.price_date,
        P.standardized_record['state_original'].as_string().label('state'))
    if source is not None:
        candidates=candidates.where(P.source_id==source,P.market_id.in_(select(Market.id).where(Market.source_id==source)))
    if materialize_candidates:
        candidates=candidates.cte('candidate_prices').prefix_with('MATERIALIZED')
    else:
        candidates=candidates.subquery()
    ranked = select(candidates.c.market_id,candidates.c.price_date,candidates.c.state,
        func.dense_rank().over(partition_by=candidates.c.record_key,
            order_by=(MarketImportRun.finished_at.desc(),MarketImportRun.id.desc())).label('position')
        ).join(ImportRunObservation,ImportRunObservation.observation_id==candidates.c.id).join(
            MarketImportRun,MarketImportRun.id==ImportRunObservation.run_id).where(MarketImportRun.status=='completed')
    ranked=ranked.subquery()
    available=select(ranked.c.market_id,func.min(ranked.c.price_date).label('first_date'),
        func.max(ranked.c.price_date).label('last_date')).where(ranked.c.position==1,
            func.lower(func.trim(ranked.c.state))=='karnataka').group_by(ranked.c.market_id).subquery()
    return select(Market,available.c.first_date,available.c.last_date).join(
        available,available.c.market_id==Market.id).order_by(Market.id)


def profile():
    class Replay:
        def __init__(self, rows):
            self.rows = rows
        def execute(self, _statement):
            return self.rows
    with engine.connect() as c:
        c.execute(text('SET TRANSACTION READ ONLY'))
        c.execute(text("SET LOCAL statement_timeout='10s'"))
        with Session(bind=c) as db:
            start = perf_counter()
            markets = list(db.scalars(select(Market).order_by(Market.id)))
            fetch_ms = (perf_counter()-start)*1000
            replay = Replay([(m,None,None) for m in markets])
            measurements = []
            for i in range(5):
                start = perf_counter()
                result = queries.markets(latitude=12.97,longitude=77.59,radius_km=50,limit=100,offset=0,db=replay)
                measurements.append({'elapsed_ms':(perf_counter()-start)*1000,'items':len(result['items']),
                                     'total_markets':result['total_markets'], 'with_coordinates':result['markets_with_coordinates']})
        c.rollback()
    data['cases'].append(dict(name='python_nearby_replay',status='completed',market_fetch_orm_ms=fetch_ms,
                             note='Actual 519 market metadata objects, placeholder dates, five local replays of the unchanged route after candidate retrieval. Excludes history reconstruction and HTTP/JSON encoding.', measurements=measurements))
    save()
    for source in ['snapshot','new']:
        for repetition in range(2):
            timings = []
            def before(conn,cursor,statement,params,context,many):
                context._directory_started = perf_counter()
            def after(conn,cursor,statement,params,context,many):
                if statement.lstrip().upper().startswith('SELECT'):
                    timings.append((perf_counter()-context._directory_started)*1000)
            entry = dict(name=f'route_{source}_{repetition+1}',source=source,repetition=repetition+1)
            with engine.connect() as c:
                c.execute(text('SET TRANSACTION READ ONLY'))
                c.execute(text("SET LOCAL statement_timeout='45s'"))
                c.execute(text("SET LOCAL lock_timeout='2s'"))
                event.listen(c,'before_cursor_execute',before)
                event.listen(c,'after_cursor_execute',after)
                with Session(bind=c) as db:
                    start=perf_counter()
                    try:
                        response=queries.markets(source_id=source,latitude=12.97,longitude=77.59,radius_km=50,limit=100,offset=0,db=db)
                        entry.update(status='completed',items=len(response['items']),total_markets=response['total_markets'])
                    except Exception as exc:
                        code=getattr(getattr(exc,'orig',None),'sqlstate',None)
                        entry.update(status='canceled' if code=='57014' else 'error',sqlstate=code)
                    entry['total_ms']=(perf_counter()-start)*1000
                    entry['successful_select_execute_ms']=timings
                c.rollback()
            data['cases'].append(entry)
            save()
            print(entry,flush=True)


jobs = {
 'metadata': ("SELECT current_setting('server_version') server_version, current_setting('work_mem') work_mem, current_setting('shared_buffers') shared_buffers, current_setting('effective_cache_size') effective_cache_size, current_setting('track_io_timing') track_io_timing, current_setting('max_parallel_workers_per_gather') parallel_workers, current_setting('jit') jit, current_setting('random_page_cost') random_page_cost", 10, False),
 'runs': ('SELECT id,status,finished_at,rows_seen,inserted_versions,reused_versions FROM market_import_runs ORDER BY id', 10, False),
 'sizes_stats': ("SELECT c.relname,c.reltuples,c.relpages,pg_relation_size(c.oid) heap_bytes,pg_indexes_size(c.oid) index_bytes,pg_total_relation_size(c.oid) total_bytes,s.n_live_tup,s.last_analyze,s.last_autoanalyze FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace LEFT JOIN pg_stat_user_tables s ON s.relid=c.oid WHERE n.nspname=current_schema() AND c.relname IN ('price_observations','market_import_rows','market_import_runs','markets')", 10, False),
 'indexes': ("SELECT t.relname table_name,i.relname index_name,ix.indisvalid,pg_relation_size(i.oid) bytes,pg_get_indexdef(i.oid) definition FROM pg_index ix JOIN pg_class i ON i.oid=ix.indexrelid JOIN pg_class t ON t.oid=ix.indrelid WHERE t.relname IN ('price_observations','market_import_rows','market_import_runs','markets') ORDER BY t.relname,i.relname", 10, False),
 'column_stats': ("SELECT tablename,attname,null_frac,n_distinct,most_common_freqs FROM pg_stats WHERE schemaname=current_schema() AND ((tablename='market_import_runs') OR (tablename='price_observations' AND attname IN ('id','record_key','market_id','source_id')) OR (tablename='market_import_rows' AND attname IN ('run_id','observation_id')))", 10, False),
 'expression_stats': ("SELECT s.stxname,pg_get_statisticsobjdef(s.oid) definition FROM pg_statistic_ext s JOIN pg_class c ON c.oid=s.stxrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=current_schema() AND c.relname IN ('price_observations','market_import_runs')", 10, False),
 'distribution': ('SELECT market_id,count(*) observations FROM price_observations GROUP BY market_id ORDER BY observations DESC,market_id', 30, False),
 'source_distribution': ('SELECT source_id,count(*) markets FROM markets GROUP BY source_id ORDER BY source_id', 10, False),
 'activity': ("SELECT state,wait_event_type,wait_event,count(*) sessions FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() GROUP BY state,wait_event_type,wait_event", 10, False),
 'lineage_completed_join': ("SELECT count(*) FROM market_import_rows l JOIN market_import_runs r ON r.id=l.run_id WHERE r.status='completed'", 30, True),
 'identity_join': ("SELECT count(p.record_key) FROM price_observations p JOIN market_import_rows l ON l.observation_id=p.id JOIN market_import_runs r ON r.id=l.run_id WHERE r.status='completed'", 45, True),
 'ranking_only': ("SELECT count(*) FROM (SELECT l.observation_id,dense_rank() OVER (PARTITION BY p.record_key ORDER BY r.finished_at DESC,r.id DESC) position FROM price_observations p JOIN market_import_rows l ON l.observation_id=p.id JOIN market_import_runs r ON r.id=l.run_id WHERE r.status='completed') ranked WHERE position=1", 60, True),
 'indexed_market_date_baseline': ('SELECT market_id,min(price_date),max(price_date) FROM price_observations GROUP BY market_id ORDER BY market_id LIMIT 101', 30, True),
 'no_ranking_state_aggregation': ("SELECT market_id,min(price_date),max(price_date) FROM price_observations WHERE lower(trim(standardized_record->>'state_original'))='karnataka' GROUP BY market_id ORDER BY market_id LIMIT 101", 45, True),
 'current_ids': (sql(select(func.count()).select_from(latest_observations().with_only_columns(P.id).subquery())), 60, True),
 'current_state_count': (sql(select(func.count()).select_from(current_records().with_only_columns(P.id).subquery())), 60, True),
 'directory_full': (sql(directory()), 90, True),
 'directory_offset400': (sql(directory(offset=400)), 60, True),
 'directory_nearby_candidates': (sql(directory(limit=None)), 60, True),
 'directory_snapshot': (sql(directory(source='snapshot')), 30, True),
 'directory_new': (sql(directory(source='new')), 45, True),
 'direct_market_fetch': ('SELECT id,source_id,names,details FROM markets ORDER BY id', 10, True),
 'directory_single_pass': (sql(single_pass_directory().limit(101)), 60, True),
 'directory_single_pass_all': (sql(single_pass_directory()), 60, True),
 'directory_single_pass_snapshot': (sql(single_pass_directory('snapshot').limit(101)), 30, True),
 'directory_single_pass_new': (sql(single_pass_directory('new').limit(101)), 45, True),
 'directory_materialized_all': (sql(single_pass_directory(materialize_candidates=True)), 60, True),
 'directory_materialized_snapshot': (sql(single_pass_directory('snapshot',True)), 30, True),
}
completed_ids = [r['id'] for case in data['cases'] if case['name'] == 'runs' for r in case.get('rows', []) if r['status'] == 'completed']
if completed_ids:
    ids_sql = ','.join(str(int(i)) for i in completed_ids)
    jobs['identity_join_known_runs'] = ("SELECT count(p.record_key) FROM price_observations p JOIN market_import_rows l ON l.observation_id=p.id JOIN market_import_runs r ON r.id=l.run_id WHERE r.status='completed' AND l.run_id IN (" + ids_sql + ')', 45, True)
    jobs['directory_known_runs'] = (sql(diagnostic_directory_for_completed_ids(completed_ids)), 90, True)
original_snapshot = sql(directory(source='snapshot',limit=None))
candidate_snapshot = sql(single_pass_directory('snapshot',True))
jobs['validate_snapshot'] = (f'''WITH original AS MATERIALIZED
    (SELECT id,first_date,last_date FROM ({original_snapshot}) q), candidate AS MATERIALIZED
    (SELECT id,first_date,last_date FROM ({candidate_snapshot}) q)
    SELECT (SELECT count(*) FROM original) original_markets,
    (SELECT count(*) FROM candidate) candidate_markets,
    (SELECT count(*) FROM ((SELECT * FROM original EXCEPT SELECT * FROM candidate)
    UNION ALL (SELECT * FROM candidate EXCEPT SELECT * FROM original)) differences) mismatches''', 60, False)

chosen = args.case or ['metadata','runs','sizes_stats','indexes','column_stats','distribution','source_distribution','activity']
if 'all' in chosen:
    chosen = list(jobs)
for name in chosen:
    if name == 'profile':
        profile()
        continue
    if name not in jobs:
        parser.error(f'Unknown case: {name}; choose from {list(jobs)}')
    run(name, *jobs[name])
