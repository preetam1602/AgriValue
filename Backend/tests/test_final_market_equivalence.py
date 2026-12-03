"""Exact directory/nearby responses against the original history query."""
import pytest
from sqlalchemy import func, select

from app import market_queries as queries
from app.import_market_data import import_bundle
from test_market_import import bundle, rewrite, source_row
from test_market_queries import get


def test_exact_directory_and_nearby_responses_across_import_lifecycle(api,tmp_path,monkeypatch):
    client,factory=api
    def legacy(column,**filters):
        rows=queries.current_records(**filters).subquery()
        key=rows.c[column.key]
        return select(key.label('id'),func.min(rows.c.price_date).label('first_date'),
                      func.max(rows.c.price_date).label('last_date')).group_by(key).subquery()
    def compare():
        for params in [{},{'source_id':'old'},{'source_id':'old','district':'D'},
            {'source_id':'old','district':'Changed'},
            {'source_id':'old','latitude':12,'longitude':77,'radius_km':5,'limit':1},
            {'source_id':'old','latitude':12,'longitude':77,'radius_km':5,'limit':1,'offset':1}]:
            actual=get(client,'/markets',**params)
            with monkeypatch.context() as patch:
                patch.setattr(queries,'directory_availability',legacy)
                original=get(client,'/markets',**params)
            assert actual==original
    rows=[source_row('old',market_code='001',report_date='2026-11-19'),
          source_row('old',market_code='001',id='2'),
          source_row('old',market_code='002',market_center='Tie',latitude='12',longitude='77',id='3'),
          source_row('old',market_code='003',market_center='Unknown',latitude='',longitude='',report_date='',id='4')]
    initial=bundle(tmp_path/'initial',rows)
    import_bundle(factory,initial);compare()
    import_bundle(factory,bundle(tmp_path/'correction',[source_row('old',district_name='Changed',modal_price='22')]));compare()
    import_bundle(factory,bundle(tmp_path/'conflicts',[
        source_row('old',district_name='D',modal_price='23'),
        source_row('old',district_name='Changed',modal_price='24',id='2')]));compare()
    assert import_bundle(factory,initial)['status']=='skipped';compare()
    invalid=bundle(tmp_path/'failed',[source_row('old',modal_price='25')])
    rewrite(invalid,'price_observations.csv.gz',lambda values:values[0].update(price_unit='INR/bag'))
    with pytest.raises(ValueError):import_bundle(factory,invalid)
    compare()
    import_bundle(factory,bundle(tmp_path/'revert',[source_row('old',id='99')]));compare()
