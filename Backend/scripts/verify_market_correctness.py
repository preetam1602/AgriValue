"""PostgreSQL correctness replay in a private, rolled-back synthetic schema.

No public-schema tables, source history or migration version are written.
Run from Backend: .venv/Scripts/python.exe scripts/verify_market_correctness.py
"""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tests'))
from alembic import command
from alembic.config import Config
from sqlalchemy import select,text
from sqlalchemy.orm import sessionmaker
from app.config import settings
from app.db import engine
from app.import_market_data import import_bundle
from app.market_models import MarketCurrentObservation
from app.market_queries import current_records,serialize
from app.market_read_model import rebuild
from test_market_import import bundle,source_row
from test_market_read_model import assert_current,derived,history


def main():
    if engine.dialect.name!='postgresql' or settings().environment!='development':
        raise ValueError('Verification requires development PostgreSQL')
    result={'generated_at':datetime.now(timezone.utc).isoformat(),'checks':[]}
    with engine.connect() as connection:
        transaction=connection.begin()
        try:
            name='agrivalue_correctness_check_'+uuid4().hex
            connection.exec_driver_sql(f'CREATE SCHEMA "{name}"')
            connection.exec_driver_sql(f'SET LOCAL search_path TO "{name}"')
            connection.exec_driver_sql("SET LOCAL statement_timeout='60s'")
            connection.exec_driver_sql("SET LOCAL lock_timeout='5s'")
            cfg=Config('alembic.ini')
            cfg.cmd_opts=SimpleNamespace(x=['skip_postgis=true'])
            cfg.attributes['connection']=connection
            command.upgrade(cfg,'head')
            factory=sessionmaker(bind=connection,expire_on_commit=False,join_transaction_mode='create_savepoint')
            def verify(label):
                assert_current(factory)
                expected=set(connection.execute(text('''SELECT DISTINCT observation_id,run_id FROM (
                    SELECT l.observation_id,l.run_id,dense_rank() OVER (
                        PARTITION BY p.record_key ORDER BY r.finished_at DESC,r.id DESC) position
                    FROM price_observations p JOIN market_import_rows l ON l.observation_id=p.id
                    JOIN market_import_runs r ON r.id=l.run_id WHERE r.status='completed'
                ) ranked WHERE position=1''')))
                actual=set(connection.execute(select(MarketCurrentObservation.observation_id,MarketCurrentObservation.run_id)))
                assert actual==expected
                with factory() as db:
                    reports=serialize(db,list(db.scalars(current_records())),7)
                    assert all(i['source_verified'] for i in reports)
                    assert any(i['unit'] is None and i['reporting_date'] is None for i in reports)
                result['checks'].append(dict(scenario=label,current_versions=len(actual),source_verified=True))
                print(label,'passed',flush=True)
            with tempfile.TemporaryDirectory(prefix='agrivalue-correctness-') as temporary:
                root=Path(temporary)
                day=datetime(2027,1,1)
                with patch('app.import_market_data.utcnow',return_value=day):
                    initial=bundle(root/'initial',[
                        source_row('old',grade='FAQ'),
                        source_row('old',grade='FAQ',report_date='2026-11-19',id='2'),
                        source_row('old',report_date='',price_unit='',market_code='002',id='3')])
                    import_bundle(factory,initial)
                    verify('initial_and_unknown_unit_null_date')
                    import_bundle(factory,bundle(root/'correction',[source_row('old',grade='FAQ',district_name='Changed',modal_price='22')]))
                    verify('correction_and_absent_keys_retained')
                    import_bundle(factory,bundle(root/'conflict',[
                        source_row('old',grade='FAQ',district_name='Left',modal_price='23'),
                        source_row('old',grade='FAQ',district_name='Left',modal_price='23',id='2'),
                        source_row('old',grade='FAQ',district_name='Right',modal_price='24',id='3')]))
                    verify('all_tied_conflicts_at_equal_completion_timestamp')
                    before=derived(factory)
                    assert import_bundle(factory,initial)['status']=='skipped'
                    assert derived(factory)==before
                    verify('skipped_replay_does_not_publish')
                    import_bundle(factory,bundle(root/'revert',[source_row('old',grade='FAQ',id='99')]))
                    verify('genuine_revert')
                before=derived(factory)
                with patch('app.import_market_data.utcnow',return_value=datetime(2026,1,1)):
                    import_bundle(factory,bundle(root/'older',[source_row('old',grade='FAQ',modal_price='25')]))
                assert derived(factory)==before
                verify('higher_run_id_with_earlier_completion_does_not_replace')
                # Match PostgreSQL's native DESC NULLS FIRST ordering exactly,
                # including legacy completed rows with missing completion times.
                with patch('app.import_market_data.utcnow',return_value=None):
                    import_bundle(factory,bundle(root/'null_finish',[source_row('old',grade='FAQ',modal_price='26')]))
                verify('postgresql_null_completion_ordering')
                before=derived(factory)
                with patch('app.import_market_data.utcnow',return_value=datetime(2028,1,1)):
                    import_bundle(factory,bundle(root/'after_null',[source_row('old',grade='FAQ',modal_price='27')]))
                assert derived(factory)==before
                verify('nonnull_completion_cannot_override_pg_null_first_winner')
                originals=history(factory)
                rebuild(factory)
                assert derived(factory)==before and history(factory)==originals
                verify('rebuild_matches_incremental_winners_and_preserves_history')
            result['status']='passed'
            result['cleanup']='Private schema, synthetic history and migration version rolled back; no public writes'
        finally:
            transaction.rollback()
    out=Path(__file__).resolve().parents[2]/'audits/performance/market-correctness-verification.json'
    out.write_text(json.dumps(result,indent=2),encoding='utf-8')


if __name__=='__main__':
    main()
