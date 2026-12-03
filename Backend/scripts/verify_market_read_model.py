"""Verify migration/import/rebuild in an isolated PostgreSQL transaction.

--full-scale additionally builds session-local TEMP derived tables from the
configured history and times actual directory routes. All changes roll back;
the configured application's tables and migration version are never modified.
Run from Backend in development; no SMS or upstream market HTTP requests occur.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
from time import perf_counter
from types import SimpleNamespace
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
from alembic import command
from alembic.config import Config
from sqlalchemy import Column, MetaData, Table, func, select, text
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.orm import Session, sessionmaker
from app.config import settings
from app.db import engine
from app import market_read_model as rm
from app.import_market_data import import_bundle, latest_observations
from app.market_models import MarketAvailability, MarketCurrentObservation, MarketReadModelState, PriceObservation, ImportRunObservation
from app.market_queries import markets
from test_market_import import bundle, source_row

OUT = Path(__file__).resolve().parents[2] / 'audits/performance/maintained-directory-verification.json'


def snapshot(connection):
    current = list(connection.execute(select(MarketCurrentObservation.__table__).order_by(MarketCurrentObservation.observation_id)))
    a = MarketAvailability.__table__
    coverage = sorted([tuple(r) for r in connection.execute(select(*(c for c in a.c if c.name != 'id')))], key=repr)
    return current, coverage


def isolated_checks(result):
    if settings().environment != 'development':
        raise ValueError('Isolated migration check requires ENVIRONMENT=development')
    with engine.connect() as connection:
        outer = connection.begin()
        try:
            name = 'agrivalue_read_model_check_' + uuid4().hex
            connection.exec_driver_sql(f'CREATE SCHEMA "{name}"')
            # No public fallback: Alembic cannot discover or write the application's
            # migration-version table or resolve application tables from public.
            connection.exec_driver_sql(f'SET LOCAL search_path TO "{name}"')
            connection.exec_driver_sql("SET LOCAL statement_timeout='60s'")
            connection.exec_driver_sql("SET LOCAL lock_timeout='5s'")
            cfg = Config('alembic.ini')
            cfg.cmd_opts = SimpleNamespace(x=['skip_postgis=true'])
            cfg.attributes['connection'] = connection
            command.upgrade(cfg, 'head')
            factory = sessionmaker(bind=connection, expire_on_commit=False, join_transaction_mode='create_savepoint')
            with tempfile.TemporaryDirectory(prefix='agrivalue-read-model-') as temporary:
                root = Path(temporary)
                import_bundle(factory, bundle(root / 'first'))
                import_bundle(factory, bundle(root / 'conflicts', [
                    source_row('old', district_name='Left', modal_price='22'),
                    source_row('old', district_name='Right', modal_price='23', id='2')]))
                before = snapshot(connection)
                expected = set(connection.scalars(latest_observations().with_only_columns(PriceObservation.id)))
                assert set(connection.scalars(select(MarketCurrentObservation.observation_id))) == expected
                command.downgrade(cfg, '0004')
                command.upgrade(cfg, 'head')
                assert snapshot(connection) == before
                rm.rebuild(factory)
                assert snapshot(connection) == before
                # Real migrated tables in the private schema, not public tables.
                for table in ('market_import_runs','market_current_observations','market_availability'):
                    estimate=connection.scalar(text('SELECT reltuples FROM pg_class WHERE oid=to_regclass(:table)'),{'table':table})
                    actual=connection.scalar(text('SELECT count(*) FROM '+table))
                    assert estimate==actual, (table,estimate,actual)
                originals = {t.__tablename__:connection.scalar(select(func.count()).select_from(t))
                             for t in (PriceObservation, ImportRunObservation)}
                original_refresh = rm.refresh_completed_run
                def failing(connection, run_id):
                    original_refresh(connection, run_id)
                    raise RuntimeError('Injected PostgreSQL publication failure')
                rm.refresh_completed_run = failing
                try:
                    try:
                        import_bundle(factory, bundle(root / 'failed', [source_row('old', modal_price='24')]))
                        raise AssertionError('Expected publication failure')
                    except RuntimeError:
                        pass
                finally:
                    rm.refresh_completed_run = original_refresh
                assert snapshot(connection) == before
                assert originals == {t.__tablename__:connection.scalar(select(func.count()).select_from(t))
                                     for t in (PriceObservation, ImportRunObservation)}
            result['isolated_postgresql_checks'] = {
                'status':'passed', 'migration_backfill':True, 'rebuild_idempotent':True,
                'conflicting_winners_preserved':True, 'failed_import_publication_rolled_back':True,
                'targeted_statistics_initialized':True,
                'cleanup':'Entire schema, synthetic records and Alembic version rolled back in outer transaction'}
        finally:
            outer.rollback()


def full_scale(result):
    with engine.connect() as connection:
        outer = connection.begin()
        try:
            connection.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            connection.exec_driver_sql("SET LOCAL statement_timeout='180s'")
            connection.exec_driver_sql("SET LOCAL lock_timeout='2s'")
            metadata = MetaData()
            tables = []
            for model in (MarketCurrentObservation, MarketAvailability, MarketReadModelState):
                source = model.__table__
                table = Table(source.name, metadata, *(Column(c.name,c.type,primary_key=c.primary_key,nullable=c.nullable)
                               for c in source.c), prefixes=['TEMPORARY'])
                connection.execute(CreateTable(table))
                tables.append((source,table))
            temporary_count = connection.scalar(text("SELECT count(*) FROM pg_class WHERE relnamespace=pg_my_temp_schema() AND relname IN ('market_current_observations','market_availability','market_read_model_state') AND relpersistence='t'"))
            if temporary_count != 3:
                raise RuntimeError('Refusing to write outside verified temporary derived tables')
            # TEMP objects shadow public derived tables; history remains read-only.
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp, public')
            start = perf_counter()
            # Public import-run metadata is read-only in this TEMP benchmark.
            rm.rebuild_on_connection(connection,refresh_statistics=False)
            rebuild_ms = (perf_counter()-start)*1000
            for source, table in tables:
                for index in source.indexes:
                    from sqlalchemy import Index
                    connection.execute(CreateIndex(Index(index.name, *(table.c[c.name] for c in index.columns))))
            connection.exec_driver_sql('ANALYZE pg_temp.market_current_observations')
            connection.exec_driver_sql('ANALYZE pg_temp.market_availability')
            stats = rm.status(connection)
            connection.exec_driver_sql("SET LOCAL statement_timeout='10s'")
            timings = []
            for name, parameters in [
                ('all_first',{}), ('all_first_repeat',{}), ('offset400',{'offset':400}),
                ('nearby_all',{'latitude':12.97,'longitude':77.59,'radius_km':50}),
                ('nearby_all_repeat',{'latitude':12.97,'longitude':77.59,'radius_km':50}),
                ('snapshot',{'source_id':'snapshot'}), ('new',{'source_id':'new'}),
            ]:
                params = dict(latitude=None,longitude=None,radius_km=None,limit=100,offset=0)
                params.update(parameters)
                with Session(bind=connection,join_transaction_mode='create_savepoint') as db:
                    start=perf_counter()
                    response=markets(db=db,**params)
                    elapsed=(perf_counter()-start)*1000
                timings.append(dict(name=name,elapsed_ms=elapsed,items=len(response['items']),
                                    has_more=response['has_more'],total_markets=response.get('total_markets')))
                print(name,round(elapsed,3),flush=True)
            from app.market_models import Market
            from app.market_queries import directory_availability
            av=directory_availability(PriceObservation.market_id)
            statement=select(Market,av.c.first_date,av.c.last_date).join(av,av.c.id==Market.id).order_by(Market.id).limit(101)
            sql=str(statement.compile(engine,compile_kwargs={'literal_binds':True}))
            plan=connection.execute(text('EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) '+sql)).scalar_one()[0]
            result['full_scale_temporary_read_model'] = dict(
                status='passed',backfill_ms=rebuild_ms,read_model_status=stats,timings=timings,explain=plan,
                limitation='Session-local TEMP derived tables with matching indexes, populated from a repeatable-read snapshot of configured history. Not a deployed or concurrent production benchmark. All temporary objects and changes rolled back; no public data/schema/version written.')
        finally:
            outer.rollback()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--full-scale',action='store_true')
    parser.add_argument('--output',type=Path,default=OUT)
    args=parser.parse_args()
    if engine.dialect.name != 'postgresql':
        raise ValueError('This verification script requires PostgreSQL')
    result={'generated_at':datetime.now(timezone.utc).isoformat()}
    isolated_checks(result)
    args.output.write_text(json.dumps(result,indent=2,default=str),encoding='utf-8')
    print('Isolated PostgreSQL migration/import/rebuild checks passed',flush=True)
    if args.full_scale:
        full_scale(result)
        args.output.write_text(json.dumps(result,indent=2,default=str),encoding='utf-8')


if __name__ == '__main__':
    main()
