import pytest

from conftest import login
from test_harvest_record import record_body
from test_step1 import farm_body, harvest_body


@pytest.mark.parametrize('unit,value', [('qtl', 25), ('kg', 2500), ('tonne', 2.5), ('bags', 50)])
def test_storage_warning_after_unit_conversion_on_new_and_saved_farms(api, unit, value):
    client, _ = api
    headers, _ = login(client)
    body = record_body()
    body['farm']['storage_capacity_qtl'] = 20
    body.update(entered_unit=unit, entered_value=value)
    response = client.post('/api/v1/harvest-records', headers=headers, json=body)
    assert response.status_code == 201, response.text
    result = response.json()
    assert result['harvest']['warnings'] == ['QUANTITY_EXCEEDS_STORAGE']
    harvest_id = result['harvest']['id']
    farm_id = result['farm']['id']
    assert client.get('/api/v1/harvests', headers=headers).json()[0]['warnings'] == ['QUANTITY_EXCEEDS_STORAGE']
    assert client.get(f'/api/v1/harvests/{harvest_id}', headers=headers).json()['warnings'] == ['QUANTITY_EXCEEDS_STORAGE']
    details = harvest_body(farm_id) | {'entered_unit': unit, 'entered_value': value}
    response = client.post('/api/v1/harvest-records', headers=headers, json=details)
    assert response.status_code == 201
    assert response.json()['harvest']['warnings'] == ['QUANTITY_EXCEEDS_STORAGE']
    # Rechecking a saved record uses the farm's current capacity.
    client.put(f'/api/v1/farms/{farm_id}', headers=headers, json=farm_body() | {'storage_capacity_qtl': 25})
    assert client.get(f'/api/v1/harvests/{harvest_id}', headers=headers).json()['warnings'] == []
    response = client.put(f'/api/v1/harvests/{harvest_id}', headers=headers, json=details | {'entered_value': value * 2})
    assert response.status_code == 200
    assert response.json()['warnings'] == ['QUANTITY_EXCEEDS_STORAGE']


@pytest.mark.parametrize('capacity,expected', [(0, True), (19, True), (20, False), (21, False)])
def test_storage_threshold_and_zero_storage(api, capacity, expected):
    client, _ = api
    headers, _ = login(client)
    body = record_body()
    body['farm']['storage_capacity_qtl'] = capacity
    response = client.post('/api/v1/harvest-records', headers=headers, json=body)
    assert response.status_code == 201, response.text
    assert ('QUANTITY_EXCEEDS_STORAGE' in response.json()['harvest']['warnings']) == expected
