"""Read-only retrieval audit. Run from Backend with the configured environment."""
import json
from pathlib import Path
import sqlite3
import sys
import argparse
from time import perf_counter
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from app.db import engine
from app import market_queries as q

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'audits' / 'performance'
OUT.mkdir(parents=True, exist_ok=True)
result = {'generated_at': datetime.now(timezone.utc).isoformat(),
          'method': 'Sequential direct Python route calls; includes SQL, ORM hydration and source verification; excludes HTTP/JSON encoding/network. One sample per case, cache uncontrolled; not p95 or load testing.',
          'databases': {}}
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--resume', action='store_true')
parser.add_argument('--database', choices=['configured', 'archive', 'both'], default='both')
args = parser.parse_args()
if args.resume and (OUT / 'retrieval-audit.json').exists():
    result = json.loads((OUT / 'retrieval-audit.json').read_text(encoding='utf-8'))


def audit(label, target):
    info = result['databases'].get(label, {'dialect': target.dialect.name, 'cases': []})
    result['databases'][label] = info
    with target.connect() as c:
        if target.dialect.name == 'postgresql':
            c.execute(text('SET TRANSACTION READ ONLY'))
            c.execute(text("SET LOCAL statement_timeout = '60s'"))
            info['server_version'] = c.scalar(text('SHOW server_version'))
            info['migration'] = c.scalar(text('SELECT version_num FROM alembic_version'))
            info['indexes'] = [dict(r) for r in c.execute(text(
                'SELECT tablename,indexname,indexdef FROM pg_indexes WHERE schemaname=current_schema() ORDER BY tablename,indexname')).mappings()]
            info['planner_statistics'] = [dict(r) for r in c.execute(text(
                "SELECT relname,reltuples,relpages FROM pg_class WHERE relname IN ('price_observations','market_import_rows','market_import_runs','markets')")).mappings()]
        tables = ['price_observations', 'market_import_rows', 'market_import_runs', 'markets',
                  'commodities', 'varieties', 'forecast_runs', 'forecast_evaluations', 'forecast_points', 'farms', 'harvests']
        info['counts'] = {t: c.scalar(text('SELECT count(*) FROM ' + t)) for t in tables}
        sample = c.execute(text('SELECT market_id, commodity_id, variety_id FROM price_observations LIMIT 1')).first()
        c.rollback()
    cases = [('markets_page_1', lambda db: q.markets(limit=100, offset=0, latitude=None, longitude=None, radius_km=None, db=db)),
             ('markets_page_5', lambda db: q.markets(limit=100, offset=400, latitude=None, longitude=None, radius_km=None, db=db)),
             ('nearby_markets', lambda db: q.markets(limit=100, offset=0, latitude=12.97, longitude=77.59, radius_km=50, db=db))]
    if sample:
        market, crop, variety = sample
        cases += [('crops_market', lambda db: q.crops(market_id=market, limit=100, offset=0, db=db)),
                  ('varieties_crop', lambda db: q.varieties(crop_id=crop, market_id=None, limit=100, offset=0, db=db)),
                  ('history_market_page_1', lambda db: q.prices(db, q.current_records(market_id=market), 100, 0, 7)),
                  ('history_market_page_11', lambda db: q.prices(db, q.current_records(market_id=market), 100, 1000, 7)),
                  ('latest_market', lambda db: q.prices(db, q.latest_series(q.current_records(market_id=market)), 100, 0, 7))]
    for name, call in cases:
        if args.resume and any(case['name'] == name for case in info['cases']):
            continue
        statements = []
        def capture(conn, cursor, statement, params, context, many):
            if statement.lstrip().upper().startswith('SELECT'):
                statements.append((statement, params))
        event.listen(target, 'before_cursor_execute', capture)
        with Session(target) as db:
            if target.dialect.name == 'postgresql':
                db.execute(text('SET TRANSACTION READ ONLY'))
                db.execute(text("SET LOCAL statement_timeout = '60s'"))
            start = perf_counter()
            try:
                response = call(db)
                case = dict(name=name, elapsed_ms=round((perf_counter()-start)*1000, 2),
                            returned=len(response['items']), has_more=response['has_more'], select_count=len(statements))
            except Exception as exc:
                case = dict(name=name, elapsed_ms=round((perf_counter()-start)*1000, 2), error=type(exc).__name__,
                            sqlstate=getattr(getattr(exc, 'orig', None), 'sqlstate', None))
            finally:
                event.remove(target, 'before_cursor_execute', capture)
                db.rollback()
        if statements:
            with target.connect() as c:
                if target.dialect.name == 'postgresql':
                    c.execute(text('SET TRANSACTION READ ONLY'))
                    c.execute(text("SET LOCAL statement_timeout = '20s'"))
                prefix = 'EXPLAIN ' if target.dialect.name == 'postgresql' else 'EXPLAIN QUERY PLAN '
                try:
                    case['first_select_plan'] = [list(r) for r in c.exec_driver_sql(prefix + statements[0][0], statements[0][1])]
                except Exception as exc:
                    case['plan_error'] = type(exc).__name__
        info['cases'].append(case)
        print(label, name, {k:v for k,v in case.items() if k != 'first_select_plan'}, flush=True)
        save()


def save():
    (OUT / 'retrieval-audit.json').write_text(json.dumps(result, indent=2), encoding='utf-8')


if __name__ == '__main__':
    if args.database in {'configured', 'both'}:
        audit('configured_application', engine)
    archive = ROOT / 'processed' / 'operations' / 'karnataka-history-v1.sqlite'
    if args.database in {'archive', 'both'} and archive.exists():
        def connect_archive():
            connection = sqlite3.connect(archive.as_uri() + '?mode=ro', uri=True)
            connection.execute('PRAGMA query_only=ON')
            # Bound each statement to roughly 60 seconds, including EXPLAIN.
            deadline = [None]
            def progress():
                if deadline[0] is None:
                    deadline[0] = perf_counter() + 60
                return int(perf_counter() > deadline[0])
            connection.set_progress_handler(progress, 10000)
            return connection
        archive_engine = create_engine('sqlite://', creator=connect_archive, poolclass=__import__('sqlalchemy').pool.NullPool)
        audit('isolated_historical_sqlite', archive_engine)
    save()
