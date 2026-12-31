"""Only in-memory SQLite fixtures. No snapshot or live services."""
from datetime import date
import pytest
from app.models import TrackerEntry, PortfolioCashFlow


@pytest.fixture(autouse=True)
def uk_today(monkeypatch):
    monkeypatch.setattr('app.routers.cashflow.reporting_day', lambda: date(2027, 1, 3))


def payday():
    return [
        dict(entry_key="tesco", income_amount=2600.66, income_date="2026-12-31", note="Tesco → Barclays"),
        dict(entry_key="a", investment_amount=880, investment_date="2026-12-31", source_platform="Barclays", destination_platform="InvestEngine ISA"),
        dict(entry_key="b", investment_amount=453, investment_date="2026-12-31", source_platform="Barclays", destination_platform="Trading212 ISA"),
    ]


def annual(client):
    return {i['year']: (round(i['income'], 2), round(i['investment'], 2)) for i in client.get('/cashflow/income').json()}


def months(client):
    return {(i['year'], i['month']): (round(i['income_received'], 2), round(i['amount_invested'], 2))
            for i in client.get('/cashflow/monthly-activity').json()}


def test_payday_once_and_amend_day(client, test_user_id):
    group = payday()
    for _ in range(2):
        assert client.post('/cashflow/payday', json=group).status_code == 200
    feed = client.get('/cashflow/activity').json()
    assert sorted((row['kind'], row['amount']) for row in feed) == [
        ("contribution", 453), ("contribution", 880), ("pay", 2600.66)]
    assert annual(client) == {'2026': (2600.66, 1333), '2027': (0, 0)}
    assert months(client) == {(2026, 12): (2600.66, 1333)}
    deposit = next(row for row in feed if row['amount'] == 880)
    route = f"/cashflow/activity/contribution/{deposit['id']}"
    for _ in range(2):
        assert client.patch(route, json=dict(amount=890.55, day='2027-01-02')).status_code == 200
    assert annual(client) == {'2026': (2600.66, 453), '2027': (0, 890.55)}
    assert months(client) == {(2026, 12): (2600.66, 453), (2027, 1): (0, 890.55)}
    assert [e['amount'] for e in client.get('/cashflow/movements').json()] == [890.55, 453]
    assert client.patch(route, json=deposit).status_code == 200
    assert annual(client) == {'2026': (2600.66, 1333), '2027': (0, 0)}
    assert client.get('/net-worth/summary').json()['total_networth'] == 0


def test_legacy_paired_income_and_deposit(client, test_user_id):
    row = {**payday()[0], **payday()[1]}
    response = client.post('/cashflow/tracker-entries', json=row)
    pk = response.json()['id']
    assert len(client.get('/cashflow/activity').json()) == 2
    assert client.patch(f'/cashflow/activity/pay/{pk}', json=dict(amount=2391.87, day="2026-12-30")).status_code == 200
    assert annual(client)['2026'] == (2391.87, 880)
    assert months(client)[(2026, 12)] == (2391.87, 880)
    assert client.get('/cashflow/movements').json()[0]['effective_date'] == '2026-12-31'
    assert client.post('/cashflow/tracker-entries', json=row).status_code == 409


def test_payday_no_partial_writes(client, db, test_user_id):
    group = payday()
    group[-1]['investment_date'] = '2027-01-04'
    assert client.post('/cashflow/payday', json=group).status_code == 400
    db.rollback()  # as performed by the request-scoped session close
    assert db.query(TrackerEntry).count() == db.query(PortfolioCashFlow).count() == 0


def test_total_changes_create_no_phantom_funding(client, test_user_id):
    total = dict(year='2026', income=32000.35, investment=11992.02)
    assert client.put('/cashflow/legacy-totals', json=[total]).status_code == 200
    assert client.get('/cashflow/movements').json() == []
    assert annual(client)['2026'] == (32000.35, 11992.02)
    assert client.put('/cashflow/legacy-totals', json=[{**total, 'year':'2027'}]).status_code == 422


def test_openings_only_changed_cells(client, test_user_id):
    item = dict(month='2025-01-01', values={'Test': 25.90,'Fund': 500})
    for values in [item['values'], {'Fund': 150}, {'Fund': 150}]:
        assert client.put('/cashflow/openings', json=[{**item, 'values':values}]).status_code == 200
    opening = client.get('/net-worth/monthly-tracker').json()[0]
    assert opening['platform_breakdown'] == {'Test': 25.90,'Fund': 150}
    assert opening['total_networth'] == pytest.approx(175.90)
    assert client.put('/cashflow/openings', json=[{**item,'month':'2026-12-02'}]).status_code == 422


def test_no_annual_shortcut_into_forward_returns(client, test_user_id):
    params = dict(year='2027', income=1000, investment=300, effective_date='2027-01-02')
    assert client.post('/cashflow/income', params=params).status_code == 422
    assert annual(client) == {'2027': (0, 0)}
    assert client.get('/cashflow/movements').json() == []


def test_no_forward_opening_edits_even_in_mixed_request(client, test_user_id):
    payload = [dict(month=day, values={'Broker': 500}) for day in ['2026-12-01', '2027-01-01']]
    assert client.put('/cashflow/openings', json=payload).status_code == 422
    assert client.get('/net-worth/monthly-tracker').json() == []


@pytest.mark.parametrize('amount', [1.001, 'inf', 'nan'])
def test_withdrawal_requires_finite_pence(client, test_user_id, amount):
    payload = dict(effective_date='2027-01-01', flow_type='withdrawal', amount=amount, source_platform='Broker')
    assert client.post('/cashflow/movements', json=payload).status_code in (400, 422)
    assert client.get('/cashflow/movements').json() == []
