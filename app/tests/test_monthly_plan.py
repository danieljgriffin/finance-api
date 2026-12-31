from datetime import date


def test_forward_plan_and_month_override_are_independent(client, test_user_id):
    plan = {
        "expected_pay_pence": 423300,
        "existing_cash_pence": 5633,
        "bills": [{"name": "House payment", "amount_pence": 15000}],
        "allocations": [{
            "platform": "HL Stocks & Shares LISA", "amount_pence": 33333,
            "funds": [{"name": "Index fund", "amount_pence": 11100}],
        }],
    }
    november = "/monthly-plan/2026-11-01"
    december = "/monthly-plan/2026-12-01"
    january = "/monthly-plan/2027-01-01"
    response = client.put(november, json={"scope": "forward", "plan": plan})
    assert response.status_code == 200
    assert response.json()["plan"] == plan

    future = client.get(december).json()
    assert future["source_month"] == "2026-11-01"
    assert future["source_scope"] == "forward"
    assert future["plan"] == {**plan, "existing_cash_pence": 0}

    december_only = {**plan, "existing_cash_pence": 0, "expected_pay_pence": 400000}
    assert client.put(december, json={"scope": "month", "plan": december_only}).status_code == 200
    assert client.get(december).json()["plan"] == december_only
    assert client.get(january).json()["plan"] == future["plan"]
    assert client.get(november).json()["plan"] == plan
    assert client.get("/monthly-plan/2026-10-01").json()["source_month"] is None

    new_default = {**december_only, "expected_pay_pence": 410000}
    assert client.put(december, json={"scope": "forward", "plan": new_default}).status_code == 200
    assert client.get(december).json()["plan"] == new_default
    assert client.get(january).json()["plan"] == new_default
    assert client.get(november).json()["plan"] == plan


def test_plan_reads_recorded_activity_without_creating_it(client, test_user_id):
    today = date.today()
    month = today.replace(day=1).isoformat()
    path = f"/monthly-plan/{month}"
    plan = {
        "expected_pay_pence": 423300,
        "allocations": [{"platform": "Trading212 ISA", "amount_pence": 45300}],
    }
    saved = client.put(path, json={"scope": "month", "plan": plan})
    assert saved.status_code == 200
    assert saved.json()["recorded_pay_pence"] is None
    assert saved.json()["recorded_deposits"] == []
    assert client.get("/cashflow/movements").json() == []

    entry = {
        "entry_key": "monthly-plan-payday",
        "income_amount": 4200,
        "income_date": today.isoformat(),
        "investment_amount": 200.75,
        "investment_date": today.isoformat(),
        "destination_platform": "Trading212 ISA",
    }
    for _ in range(2):
        assert client.post("/cashflow/tracker-entries", json=entry).status_code == 200

    updated = client.get(path).json()
    assert updated["plan"] == saved.json()["plan"]
    assert updated["recorded_pay_pence"] == 420000
    assert updated["recorded_deposits"] == [{"platform": "Trading212 ISA", "amount_pence": 20075}]
