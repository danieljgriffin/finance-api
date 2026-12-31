"""Guardrails for manual order cash in the synthetic test database."""
import pytest

from app.models import User, PlatformCash, TrackerEntry, PortfolioCashFlow
from app.routers.order_cash import KEY


IE = "InvestEngine ISA"
HL = "HL Stocks & Shares LISA"
PATH = "/holdings/order-cash"


def split(platform=IE, total=900, waiting=880, revision=0, expected_total=0):
    return dict(platform=platform, total=total, waiting=waiting, revision=revision,
                expected_total=expected_total)


def records(client, user_id=1):
    result = client.get(PATH, headers={"x-user-id": str(user_id)})
    assert result.status_code == 200
    return {item["platform"]: item for item in result.json()}


def test_absolute_values_user_scoping_and_retries(client, db, test_user_id):
    db.get(User, test_user_id).preferences = {"keep": "untouched"}
    db.add(User(id=2, email="second@example.invalid"))
    db.add(PlatformCash(user_id=1, platform=IE, cash_balance=20))
    db.commit()
    before = records(client)
    assert before == {IE: dict(platform=IE, total=20, waiting=0, revision=0),
                      HL: dict(platform=HL, total=0, waiting=0, revision=0)}
    assert db.get(User, test_user_id).preferences == {"keep": "untouched"}
    first = split(expected_total=20)
    response = client.put(PATH, json=first)
    assert response.status_code == 200
    assert response.json() == dict(platform=IE, total=900, waiting=880, revision=1)
    assert client.put(PATH, json=first).status_code == 409
    assert client.put(PATH, json=split(revision=1, expected_total=20)).status_code == 409
    assert client.put(PATH, json=split(revision=0, expected_total=900)).status_code == 409
    assert records(client)[IE] == response.json()
    assert client.put(PATH, json=split(HL, "0.31", "0.29")).status_code == 200
    assert records(client)[IE] == response.json()
    assert records(client)[HL]["waiting"] == .29
    assert all(row["total"] == row["waiting"] == 0 for row in records(client, 2).values())
    assert db.get(User, 1).preferences["keep"] == "untouched"
    assert db.get(User, 1).preferences[KEY][HL]["waiting_pence"] == 29
    assert db.query(PlatformCash).count() == 2
    assert db.query(TrackerEntry).count() == db.query(PortfolioCashFlow).count() == 0


@pytest.mark.parametrize("invalid", [
    {"platform": "Cash"}, {"platform": "Trading212 GIA"}, {"platform": "Trading212 ISA"},
    {"total": -1}, {"waiting": -1}, {"waiting": 900.01}, {"total": "900.001"},
    {"waiting": "0.009"}, {"waiting": "Infinity"}, {"total": "NaN"},
    {"expected_total": "0.001"}, {"revision": -1}, {"revision": False},
])
def test_reject_invalid_splits(client, db, test_user_id, invalid):
    response = client.put(PATH, json={**split(), **invalid})
    assert response.status_code == 422, response.text
    assert db.query(PlatformCash).count() == 0
    assert KEY not in db.get(User, 1).preferences


def test_protect_reservations_and_invalidate_stale_legacy_form(client, test_user_id):
    assert client.put(PATH, json=split()).status_code == 200
    legacy = f"/holdings/cash/{IE}"
    assert client.post(legacy, json={"cash_balance": 20}).status_code == 409
    assert client.post(legacy, params={"amount": 20}).status_code == 409
    for source, dest in ((IE, "New"), ("Old", IE)):
        result = client.post("/holdings/platform/rename", params={"old_name": source, "new_name": dest})
        assert result.status_code == 409
    assert client.delete(f"/holdings/platform/{IE}").status_code == 409
    assert client.post("/holdings/platform/color", params={"platform": IE, "color": "#123456"}).status_code == 200
    assert records(client)[IE] == dict(platform=IE, total=900, waiting=880, revision=1)
    assert client.put(PATH, json=split(IE, 20, 0, 1, 900)).status_code == 200
    assert client.post(legacy, json={"cash_balance": -1}).status_code == 422
    assert client.post(legacy, json={"cash_balance": 20}).status_code == 200
    assert client.put(PATH, json=split(revision=2, expected_total=20)).status_code == 409
    assert client.delete(f"/holdings/platform/{IE}").status_code == 200
    assert records(client)[IE] == dict(platform=IE, total=0, waiting=0, revision=4)
