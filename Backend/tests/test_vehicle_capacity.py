from conftest import login
from test_harvest_record import record_body


def test_saved_capacity_update_is_atomic_and_authorized(api):
    client, _ = api
    headers, _ = login(client)
    first = client.post('/api/v1/harvest-records', headers=headers, json=record_body()).json()
    body = record_body()
    body.pop('farm')
    body.update(farm_id=first['farm']['id'], vehicle_capacity_qtl='6.65')
    bad = client.post('/api/v1/harvest-records', headers=headers, json=body | {'crop': 'invalid'})
    assert bad.status_code == 400
    farm_url = f"/api/v1/farms/{first['farm']['id']}"
    assert client.get(farm_url, headers=headers).json()['vehicle_capacity_qtl'] == first['farm']['vehicle_capacity_qtl']
    other, _ = login(client, '9876543211')
    assert client.post('/api/v1/harvest-records', headers=other, json=body).status_code == 403
    response = client.post('/api/v1/harvest-records', headers=headers, json=body)
    assert response.status_code == 201, response.text
    assert response.json()['farm']['vehicle_capacity_qtl'] == '6.650000'
    assert client.get(farm_url, headers=headers).json()['vehicle_capacity_qtl'] == '6.650000'


def test_unknown_capacity_and_invalid_capacity(api):
    client, _ = api
    headers, _ = login(client)
    body = record_body()
    body['farm']['vehicle_capacity_qtl'] = '0'
    body['vehicle_capacity_qtl'] = '0'
    response = client.post('/api/v1/harvest-records', headers=headers, json=body)
    assert response.status_code == 201, response.text
    assert response.json()['farm']['vehicle_capacity_qtl'] == '0.000000'
    for invalid in ['-1', '', 'NaN']:
        response = client.post('/api/v1/harvest-records', headers=headers,
                               json=body | {'vehicle_capacity_qtl': invalid})
        assert response.status_code == 400
