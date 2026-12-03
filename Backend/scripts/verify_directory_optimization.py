"""Read-only measurements of the implemented directory routes. Run from Backend."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import event, text
from sqlalchemy.orm import Session
from app.db import engine
from app import market_queries as queries

OUT = Path(__file__).resolve().parents[2] / 'audits/performance/directory-optimization.json'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', action='append')
    args = parser.parse_args()
    result = json.loads(OUT.read_text(encoding='utf-8')) if OUT.exists() else {
        'created_at': datetime.now(timezone.utc).isoformat(), 'cases': [],
        'method': 'Direct implemented route calls, read-only PostgreSQL, sequential samples, uncontrolled caches. HTTP/response encoding excluded. Each SQL statement bounded at 60 seconds.'}

    def save():
        OUT.write_text(json.dumps(result, indent=2, default=str), encoding='utf-8')

    cases = {
        'all_first': {}, 'all_first_repeat': {}, 'all_offset400': {'offset': 400},
        'nearby_all': {'latitude': 12.97, 'longitude': 77.59, 'radius_km': 50},
        'snapshot': {'source_id': 'snapshot'}, 'snapshot_repeat': {'source_id': 'snapshot'},
        'new': {'source_id': 'new'}, 'new_repeat': {'source_id': 'new'},
        'all_idle_first': {}, 'all_idle_repeat': {},
        'nearby_snapshot': {'source_id': 'snapshot', 'latitude': 12.97, 'longitude': 77.59, 'radius_km': 50},
        'nearby_new': {'source_id': 'new', 'latitude': 12.97, 'longitude': 77.59, 'radius_km': 50},
    }
    for name in args.case or cases:
        if any(c['name'] == name for c in result['cases']):
            continue
        params = dict(latitude=None, longitude=None, radius_km=None, limit=100, offset=0)
        params.update(cases[name])
        executed = []
        def before(conn, cursor, statement, parameters, context, many):
            context._directory_start = perf_counter()
        def after(conn, cursor, statement, parameters, context, many):
            if statement.lstrip().upper().startswith(('SELECT', 'WITH')):
                executed.append((statement, parameters, (perf_counter()-context._directory_start)*1000))
        entry = dict(name=name, params=params, started_at=datetime.now(timezone.utc).isoformat())
        with engine.connect() as c:
            c.execute(text('SET TRANSACTION READ ONLY'))
            c.execute(text("SET LOCAL statement_timeout='60s'"))
            c.execute(text("SET LOCAL lock_timeout='2s'"))
            event.listen(c, 'before_cursor_execute', before)
            event.listen(c, 'after_cursor_execute', after)
            with Session(bind=c) as db:
                start = perf_counter()
                try:
                    response = queries.markets(db=db, **params)
                    entry.update(status='completed', items=len(response['items']), has_more=response['has_more'],
                                 ids=[item['id'] for item in response['items']],
                                 coverage={k:response[k] for k in ('total_markets','markets_with_coordinates','markets_without_coordinates') if k in response})
                except Exception as exc:
                    code = getattr(getattr(exc, 'orig', None), 'sqlstate', None)
                    entry.update(status='canceled' if code == '57014' else 'error', sqlstate=code, error_type=type(exc).__name__)
                entry['total_ms'] = (perf_counter()-start)*1000
                entry['execute_ms'] = [item[2] for item in executed]
            event.remove(c, 'before_cursor_execute', before)
            event.remove(c, 'after_cursor_execute', after)
            c.rollback()
            if executed and name in {'all_first', 'snapshot', 'all_idle_first'}:
                c.execute(text('SET TRANSACTION READ ONLY'))
                c.execute(text("SET LOCAL statement_timeout='60s'"))
                c.execute(text("SET LOCAL lock_timeout='2s'"))
                statement, parameters, _ = executed[0]
                try:
                    entry['explain'] = c.exec_driver_sql('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + statement, parameters).scalar_one()[0]
                except Exception as exc:
                    code = getattr(getattr(exc, 'orig', None), 'sqlstate', None)
                    entry['explain_status'] = 'canceled' if code == '57014' else 'error'
                    entry['explain_sqlstate'] = code
                c.rollback()
        result['cases'].append(entry)
        save()
        print(name, entry['status'], round(entry['total_ms'], 2), flush=True)
    with engine.connect() as c:
        c.execute(text('SET TRANSACTION READ ONLY'))
        c.execute(text("SET LOCAL statement_timeout='10s'"))
        result['verification_counts'] = {table: c.scalar(text('SELECT count(*) FROM ' + table))
            for table in ('price_observations', 'market_import_rows', 'market_import_runs')}
        c.rollback()
    save()


if __name__ == '__main__':
    main()
