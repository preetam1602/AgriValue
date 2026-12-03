"""PostgreSQL cursor replay in a private schema, rolled back in full."""
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tests'))
from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.orm import sessionmaker
from app.config import settings
from app.db import engine
from app.import_market_data import import_bundle
from app.market_models import PriceObservation
from app.market_queries import current_records,prices
from test_market_import import bundle,source_row


def main():
    if engine.dialect.name!='postgresql' or settings().environment!='development':
        raise ValueError('Development PostgreSQL is required')
    result={'generated_at':datetime.now(timezone.utc).isoformat()}
    with engine.connect() as connection:
        transaction=connection.begin()
        try:
            schema='agrivalue_pagination_check_'+uuid4().hex
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
            connection.exec_driver_sql("SET LOCAL statement_timeout='60s'")
            connection.exec_driver_sql("SET LOCAL lock_timeout='5s'")
            config=Config('alembic.ini');config.cmd_opts=SimpleNamespace(x=['skip_postgis=true'])
            config.attributes['connection']=connection
            command.upgrade(config,'head')
            factory=sessionmaker(bind=connection,expire_on_commit=False,join_transaction_mode='create_savepoint')
            with tempfile.TemporaryDirectory(prefix='agrivalue-pagination-') as temporary:
                root=Path(temporary)
                rows=[source_row('old',grade='FAQ',report_date=(date(2026,1,1)+timedelta(days=i)).isoformat(),id=str(i+1)) for i in range(150)]
                rows += [source_row('old',grade='FAQ',report_date='',origin=origin,id=str(200+i)) for i,origin in enumerate(['A','B','C'])]
                import_bundle(factory,bundle(root/'initial',rows))
                statements=[]
                def capture(conn,cursor,statement,parameters,context,many):
                    if statement.lstrip().upper().startswith(('SELECT','WITH')):statements.append(statement)
                event.listen(connection,'before_cursor_execute',capture)
                cursor=None;actual=[];first=None;pages=0
                while True:
                    with factory() as db:
                        page=prices(db,current_records(source_id='old',maintained=True),7,0,7,
                                    pagination='cursor',cursor=cursor,scope={'route':'pg-verification','source_id':'old'})
                    if first is None:first=page
                    actual += [row['observation_id'] for row in page['items']]
                    assert all(row['source_verified'] for row in page['items'])
                    pages+=1
                    if not page['has_more']:break
                    cursor=page['next_cursor']
                event.remove(connection,'before_cursor_execute',capture)
                with factory() as db:
                    expected=list(db.scalars(current_records(source_id='old').order_by(
                        PriceObservation.price_date.desc().nullslast(),PriceObservation.market_id,PriceObservation.id).with_only_columns(PriceObservation.id)))
                    replay=prices(db,current_records(source_id='old',maintained=True),7,0,7,
                                  pagination='cursor',cursor=first['page_cursor'],scope={'route':'pg-verification','source_id':'old'})
                assert actual==expected and len(actual)==153 and len(set(actual))==153
                assert replay['items']==first['items'] and replay['as_of']==first['as_of']
                price_selects=[s for s in statements if 'market_current_observations' in s and 'price_observations' in s]
                assert price_selects and all('dense_rank' not in s.lower() and 'offset' not in s.lower() for s in price_selects)
                import_bundle(factory,bundle(root/'correction',[source_row('old',grade='FAQ',modal_price='22')]))
                with factory() as db:
                    try:
                        prices(db,current_records(source_id='old',maintained=True),7,0,7,
                               pagination='cursor',cursor=first['next_cursor'],scope={'route':'pg-verification','source_id':'old'})
                        raise AssertionError('Expected import invalidation')
                    except HTTPException as error:
                        assert error.status_code==409 and error.detail['code']=='CURSOR_STALE'
                result.update(status='passed',rows=153,pages=pages,null_date_rows=3,duplicate_ids=0,
                    matches_legacy_order=True,source_verification=True,first_page_replay_stable=True,
                    cursor_history_has_no_offset_or_import_window=True,completed_import_invalidates=True,
                    cleanup='Private schema, synthetic history and migration version rolled back; no public writes')
        finally:transaction.rollback()
    out=Path(__file__).resolve().parents[2]/'audits/performance/price-pagination-verification.json'
    out.write_text(json.dumps(result,indent=2),encoding='utf-8')
    print(json.dumps(result),flush=True)


if __name__=='__main__':main()
