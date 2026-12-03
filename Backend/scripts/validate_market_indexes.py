"""A/B planner statistics and index measurements on session-local TEMP copies.

Run from Backend. Public data, schema, indexes, statistics and server settings
are not changed. All TEMP DDL/data/statistics are rolled back at the end.
"""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import statistics
import sys
from time import perf_counter

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from sqlalchemy import Column,Index,MetaData,Table,func,insert,literal,select,text
from sqlalchemy.schema import CreateIndex,CreateTable
from app.db import engine
from app import market_read_model as rm
from app.market_models import (Commodity,ImportRunObservation,Market,MarketAvailability,
    MarketCurrentObservation,MarketImportRun,MarketReadModelState,PriceObservation,Variety)
from app.market_queries import directory_availability
from app.market_read_model_v1 import CURRENT_COLUMNS,BACKFILL_AVAILABILITY_SQL

OUT=Path(__file__).resolve().parents[2]/'audits/performance/market-index-validation.json'


def flatten(node):
    values=[{k:node[k] for k in ('Node Type','Relation Name','Index Name','Plan Rows','Actual Rows',
        'Actual Loops','Actual Total Time','Shared Hit Blocks','Shared Read Blocks','Local Hit Blocks',
        'Local Read Blocks','Heap Fetches','Rows Removed by Filter') if k in node}]
    for child in node.get('Plans',[]): values.extend(flatten(child))
    return values


def main():
    if engine.dialect.name!='postgresql': raise ValueError('PostgreSQL is required')
    result={'generated_at':datetime.now(timezone.utc).isoformat(),'phases':[],
        'scope':'Repeatable-read history snapshot; TEMP copies and indexes only. Five warm sequential EXPLAIN ANALYZE samples per directory case. No public ANALYZE, index DDL, partitioning or global settings changes.'}
    def save(): OUT.write_text(json.dumps(result,indent=2,default=str),encoding='utf-8')
    with engine.connect() as c:
        transaction=c.begin()
        try:
            c.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            c.exec_driver_sql("SET LOCAL statement_timeout='180s'")
            c.exec_driver_sql("SET LOCAL lock_timeout='2s'")
            result['public_migration']=c.scalar(text('SELECT version_num FROM public.alembic_version'))
            result['settings']={name:c.scalar(text('SELECT current_setting(:name)'),{'name':name})
                for name in ('work_mem','shared_buffers','random_page_cost','effective_cache_size','max_parallel_workers_per_gather')}
            result['public_planner_statistics']=[dict(r) for r in c.execute(text("SELECT relname,reltuples,relpages FROM pg_class WHERE oid IN ('public.price_observations'::regclass,'public.market_import_rows'::regclass,'public.market_import_runs'::regclass)")).mappings()]
            completed=list(c.scalars(text("SELECT id FROM public.market_import_runs WHERE status='completed'")))
            metadata=MetaData()
            copies={}
            for model in (MarketCurrentObservation,MarketAvailability,MarketReadModelState):
                source=model.__table__
                copy=Table(source.name,metadata,*(Column(col.name,col.type,primary_key=col.primary_key,nullable=col.nullable)
                    for col in source.c),prefixes=['TEMPORARY'])
                c.execute(CreateTable(copy))
                copies[source.name]=copy
            c.exec_driver_sql('SET LOCAL search_path TO pg_temp, public')
            if c.scalar(text("SELECT count(*) FROM pg_class WHERE relnamespace=pg_my_temp_schema() AND relname IN ('market_current_observations','market_availability','market_read_model_state') AND relpersistence='t'"))!=3:
                raise RuntimeError('Temporary-table isolation verification failed')
            start=perf_counter()
            if len(completed)==1:
                # With exactly one completed import, every distinct member version
                # is a tied winner. No shortcut is used for multi-import histories.
                p,l=PriceObservation.__table__,ImportRunObservation.__table__
                values=select(p.c.id,p.c.record_key,literal(completed[0]),p.c.source_id,p.c.market_id,
                    p.c.commodity_id,p.c.variety_id,p.c.price_date,
                    func.lower(func.trim(p.c.standardized_record['state_original'].as_string())),
                    func.lower(func.trim(p.c.standardized_record['district_original'].as_string()))).where(
                        p.c.id.in_(select(l.c.observation_id).where(l.c.run_id==completed[0])))
                c.execute(insert(copies['market_current_observations']).from_select(CURRENT_COLUMNS,values))
                c.execute(text(BACKFILL_AVAILABILITY_SQL))
                result['population_method']='Exact single-completed-import membership projection; duplicate memberships removed by semijoin'
            else:
                # Keep the public import-run table's statistics untouched and
                # leave TEMP column statistics absent for the baseline phase.
                rm.rebuild_on_connection(c,refresh_statistics=False)
                result['population_method']='General full-history version-1 rebuild'
            result['population_ms']=(perf_counter()-start)*1000
            for model in (MarketCurrentObservation,MarketAvailability):
                for index in model.__table__.indexes:
                    c.execute(CreateIndex(Index(index.name,*(copies[model.__tablename__].c[col.name] for col in index.columns))))
            result['counts']={table:c.scalar(text('SELECT count(*) FROM '+table)) for table in copies}
            result['existing_index_bytes']=[dict(r) for r in c.execute(text("SELECT relname,pg_relation_size(oid) bytes FROM pg_class WHERE relnamespace=pg_my_temp_schema() AND relkind='i' ORDER BY relname")).mappings()]
            print('Temporary projection and existing indexes populated',result['counts'],flush=True)
            save()
            a=MarketAvailability
            popular=c.execute(select(a.commodity_id,func.sum(a.observation_count).label('n')).group_by(a.commodity_id).order_by(text('n DESC'),a.commodity_id)).first()[0]
            rare=c.execute(select(a.commodity_id,func.sum(a.observation_count).label('n')).group_by(a.commodity_id).order_by(text('n'),a.commodity_id)).first()[0]
            common_district=c.execute(select(a.district_key,func.sum(a.observation_count).label('n')).where(a.district_key.is_not(None)).group_by(a.district_key).order_by(text('n DESC'))).first()[0]
            sample=c.execute(select(a.market_id,a.commodity_id,a.source_id,a.district_key).order_by(a.observation_count.desc(),a.id)).first()
            mid,crop,source,district=sample
            def directory(model,column,filters,offset=0,limit=101):
                av=directory_availability(column,**filters)
                query=select(model.id,av.c.first_date,av.c.last_date).join(av,av.c.id==model.id).order_by(model.id)
                return query if limit is None else query.offset(offset).limit(limit)
            cases={
                'markets_all':directory(Market,PriceObservation.market_id,{}),
                'markets_offset400':directory(Market,PriceObservation.market_id,{},offset=400),
                'nearby_candidates':directory(Market,PriceObservation.market_id,{},limit=None),
                'source_snapshot':directory(Market,PriceObservation.market_id,{'source_id':'snapshot'}),
                'source_new':directory(Market,PriceObservation.market_id,{'source_id':'new'}),
                'source_old':directory(Market,PriceObservation.market_id,{'source_id':'old'}),
                'popular_crop':directory(Market,PriceObservation.market_id,{'crop_id':popular}),
                'rare_crop':directory(Market,PriceObservation.market_id,{'crop_id':rare}),
                'common_district':directory(Market,PriceObservation.market_id,{'district':common_district}),
                'correlated_filters':directory(Market,PriceObservation.market_id,{'crop_id':crop,'source_id':source,'district':district}),
                'crops_for_market':directory(Commodity,PriceObservation.commodity_id,{'market_id':mid}),
                'varieties_for_crop':directory(Variety,PriceObservation.variety_id,{'crop_id':popular}),
                'varieties_market_crop':directory(Variety,PriceObservation.variety_id,{'market_id':mid,'crop_id':crop}),
                'current_record_lookup':select(MarketCurrentObservation.observation_id,MarketCurrentObservation.run_id).where(
                    MarketCurrentObservation.record_key==c.scalar(select(MarketCurrentObservation.record_key).limit(1))),
                'affected_market_rows':select(MarketCurrentObservation.observation_id).where(MarketCurrentObservation.market_id==mid),
            }
            sqls={name:str(query.compile(engine,compile_kwargs={'literal_binds':True})) for name,query in cases.items()}
            def digest(sql):
                return hashlib.sha256(repr(sorted(list(c.execute(text(sql))),key=repr)).encode()).hexdigest()
            expected={name:digest(sql) for name,sql in sqls.items()}
            def phase(name):
                c.exec_driver_sql("SET LOCAL statement_timeout='15s'")
                entries=[]
                for case,sql in sqls.items():
                    plans=[]
                    for _ in range(5):
                        plans.append(c.execute(text('EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) '+sql)).scalar_one()[0])
                    assert digest(sql)==expected[case]
                    entries.append(dict(name=case,sql=sql,median_execution_ms=statistics.median(p['Execution Time'] for p in plans),
                        executions_ms=[p['Execution Time'] for p in plans],plan=plans[-1],nodes=flatten(plans[-1]['Plan'])))
                stats=[dict(r) for r in c.execute(text("SELECT tablename,attname,n_distinct FROM pg_stats WHERE schemaname LIKE 'pg_temp_%' AND tablename IN ('market_availability','market_current_observations') ORDER BY tablename,attname")).mappings()]
                result['phases'].append(dict(name=name,cases=entries,column_statistics=stats))
                save()
                print(name,'completed',flush=True)
            phase('existing_indexes_without_column_statistics')
            c.exec_driver_sql('ANALYZE pg_temp.market_current_observations')
            c.exec_driver_sql('ANALYZE pg_temp.market_availability')
            phase('existing_indexes_after_targeted_analyze')
            start=perf_counter()
            c.exec_driver_sql('CREATE INDEX ix_candidate_availability_covering ON market_availability (state_key,source_id,commodity_id,market_id) INCLUDE (variety_id,district_key,first_date,last_date)')
            result['covering_candidate']=dict(build_ms=(perf_counter()-start)*1000,
                bytes=c.scalar(text("SELECT pg_relation_size('pg_temp.ix_candidate_availability_covering')")))
            phase('after_analyze_with_covering_candidate')
            c.exec_driver_sql('DROP INDEX pg_temp.ix_candidate_availability_covering')
            # Reverse-order repeat helps distinguish cache drift from an index win.
            phase('existing_indexes_after_candidate_removed')
            # Correlation statistics are also an experimental schema object, not
            # installed in public or recommended without measured benefit.
            c.exec_driver_sql('CREATE STATISTICS pg_temp.st_candidate_availability_dependencies (dependencies,ndistinct,mcv) ON source_id,commodity_id,market_id,district_key FROM market_availability')
            c.exec_driver_sql('ANALYZE pg_temp.market_availability')
            phase('existing_indexes_with_extended_statistics_candidate')
            result['settings_unchanged']=all(c.scalar(text('SELECT current_setting(:name)'),{'name':name})==value for name,value in result['settings'].items())
            result['status']='passed'
            save()
        finally:
            transaction.rollback()
    print('All temporary tables, indexes and statistics rolled back',flush=True)


if __name__=='__main__': main()
