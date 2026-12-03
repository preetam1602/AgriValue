"""Small final archive verification: TEMP availability only, all writes rolled back."""
from datetime import datetime,timezone
import json
from pathlib import Path
import statistics
import sys
from time import perf_counter

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from sqlalchemy import Column,Index,MetaData,Table,func,insert,select,text
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex,CreateTable
from app.db import engine
from app import market_queries as q
from app.market_models import Market,MarketAvailability,PriceObservation as P,ImportRunObservation as L


def main():
    result={'generated_at':datetime.now(timezone.utc).isoformat()}
    with engine.connect() as c:
        transaction=c.begin()
        try:
            c.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            c.exec_driver_sql("SET LOCAL statement_timeout='120s'")
            c.exec_driver_sql("SET LOCAL lock_timeout='2s'")
            completed=list(c.scalars(text("SELECT id FROM public.market_import_runs WHERE status='completed'")))
            # Exact shortcut for this archive only; multiple-completion behavior
            # is separately tested through real imports in the correctness replay.
            if len(completed)!=1:raise ValueError('Archive measurement requires exactly one completed import')
            metadata=MetaData();source=MarketAvailability.__table__
            table=Table(source.name,metadata,*(Column(x.name,x.type,primary_key=x.primary_key,nullable=x.nullable)
                for x in source.c),prefixes=['TEMPORARY'])
            c.execute(CreateTable(table))
            if c.scalar(text("SELECT relpersistence FROM pg_class WHERE oid=to_regclass('pg_temp.market_availability')"))!='t':
                raise RuntimeError('TEMP isolation check failed')
            members=select(L.observation_id).where(L.run_id==completed[0])
            candidates=select(P.source_id,P.market_id,P.commodity_id,P.variety_id,P.price_date,
                func.lower(func.trim(P.standardized_record['state_original'].as_string())).label('state_key'),
                func.lower(func.trim(P.standardized_record['district_original'].as_string())).label('district_key')
                ).where(P.id.in_(members)).cte('candidates').prefix_with('MATERIALIZED')
            names=['source_id','market_id','commodity_id','variety_id','state_key','district_key']
            dims=[candidates.c[x] for x in names]
            grouped=select(*dims,func.min(candidates.c.price_date),func.max(candidates.c.price_date),func.count()).group_by(*dims)
            start=perf_counter()
            c.execute(insert(table).from_select(names+['first_date','last_date','observation_count'],grouped))
            result['temporary_summary_population_ms']=(perf_counter()-start)*1000
            for index in source.indexes:
                c.execute(CreateIndex(Index(index.name,*(table.c[x.name] for x in index.columns))))
            c.exec_driver_sql('ANALYZE pg_temp.market_availability')
            # Independent authoritative coverage: distinct successful members of
            # the only completed run, with state applied after membership selection.
            original=(select(P.market_id,func.min(P.price_date).label('first_date'),func.max(P.price_date).label('last_date'))
                .where(P.id.in_(members),func.lower(func.trim(P.standardized_record['state_original'].as_string()))=='karnataka')
                .group_by(P.market_id).subquery())
            baseline=list(c.execute(select(Market.id,original.c.first_date,original.c.last_date)
                .join(original,original.c.market_id==Market.id).order_by(Market.id)))
            av=q.directory_availability(P.market_id)
            actual=list(c.execute(select(Market.id,av.c.first_date,av.c.last_date).join(av,av.c.id==Market.id).order_by(Market.id)))
            assert actual==baseline
            by_id={row[0]:(row[1],row[2]) for row in baseline}
            with Session(bind=c,join_transaction_mode='create_savepoint') as db:
                legacy_rows=[(m,*by_id[m.id]) for m in db.scalars(select(Market).where(Market.id.in_(by_id)).order_by(Market.id))]
                class Replay:
                    def execute(self,_statement):return legacy_rows
                near=dict(latitude=12.97,longitude=77.59,radius_km=50,limit=100,offset=0)
                before=q.markets(db=Replay(),**near)
                after=q.markets(db=db,**near)
                assert before==after
                timings={}
                for name,params in [('markets',dict(latitude=None,longitude=None,radius_km=None,limit=100,offset=0)),('nearby',near)]:
                    samples=[]
                    for _ in range(3):
                        start=perf_counter();q.markets(db=db,**params);samples.append((perf_counter()-start)*1000)
                    timings[name]={'samples_ms':samples,'median_ms':statistics.median(samples)}
            result.update(status='passed',exact_market_ids_and_dates=True,markets=len(baseline),
                exact_nearby_response=True,nearby_coverage={k:after[k] for k in ('total_markets','markets_with_coordinates','markets_without_coordinates')},
                nearby_ids_in_order=[x['id'] for x in after['items']],timings=timings,
                limitations='TEMP availability, one-completed-import archive shortcut, warm sequential direct route calls; no HTTP/JSON encoding/concurrency benchmark. Historical slow/canceled baselines are reused, not rerun. Population is setup cost, not query latency.')
        finally:transaction.rollback()
    out=Path(__file__).resolve().parents[2]/'audits/performance/final-directory-verification.json'
    out.write_text(json.dumps(result,indent=2),encoding='utf-8')
    print(json.dumps(result),flush=True)


if __name__=='__main__':main()
