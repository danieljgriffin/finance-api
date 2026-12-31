"""The split, adjustments and transfers must never duplicate a pound of cash."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import User, PlatformCash, PortfolioCashFlow, IncomeData
from app.services.net_worth_service import NetWorthService
from app.services.holdings_service import HoldingsService
from app.utils.reporting import reporting_day


@pytest.fixture()
def banks():
    # Each request needs its own transaction for the stale-write guard.
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)

    def local_db():
        with sessions() as db:
            yield db

    with sessions() as db:
        db.add(User(id=1, email="user@example.invalid", preferences={"test": 42}))
        db.add(PlatformCash(user_id=1, platform="Cash", cash_balance=1300.01))
        db.add(PlatformCash(user_id=1, platform="Trading212 ISA", cash_balance=250))
        db.commit()

    app.dependency_overrides[get_db] = local_db
    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {settings.API_TOKEN}"})
        yield client, sessions
    finally:
        del app.dependency_overrides[get_db]
        engine.dispose()


def write(c, kind, expected=200, **payload):
    previous = c.get("/banks").json()
    result = c.post("/banks", json={
        "kind": kind, "revision": previous["revision"], "expected_total": previous["total"], **payload,
    })
    assert result.status_code == expected, result.text
    current = c.get("/banks").json()
    assert current == (result.json() if expected == 200 else previous)
    return current


def split(c):
    return write(c, "balances", balances={"barclays": "1000.01", "chase": 300})


def transfer(c, amount=300, expected=200, **params):
    fields = {"source": "barclays", "destination": "chase", "amount": amount,
              "effective_date": reporting_day().isoformat(), **params}
    return write(c, "transfer", expected, **fields)


def test_no_assumed_split_and_no_silent_change(banks):
    c, sessions = banks
    first = c.get("/banks").json()
    assert not first["ready"] and first["total"] == 1300.01
    assert all(a["balance"] is None for a in first["accounts"])
    with sessions() as db:
        assert db.get(User, 1).preferences == {"test": 42}
    transfer(c, expected=400)
    write(c, "balances", 400, balances={"barclays": "1300.01"})
    write(c, "balances", 400, balances={"barclays": 1000, "chase": 300})
    write(c, "balances", 422, balances={"barclays": "1000.009", "chase": 300})
    write(c, "balances", 422, balances={"barclays": -100, "chase": 300})
    assert split(c)["ready"]


def test_transfer_and_switch_keep_net_worth_and_funding_unchanged(banks):
    c, sessions = banks
    split(c)
    result = transfer(c)
    assert [a["balance"] for a in result["accounts"]] == [700.01, 600]
    transfer(c, expected=409, revision=1)
    transfer(c, expected=400, amount=701)
    transfer(c, expected=400, destination="barclays")
    transfer(c, expected=400, effective_date=(reporting_day() + timedelta(days=1)).isoformat())
    write(c, "edit", account_id="chase", name="Chase", rate=6.5, monthly=300, ends="2030-01-01")
    switched = write(c, "add", name="New savings", switch_from="chase", rate=4.32)
    assert switched["accounts"][1]["archived"] and switched["accounts"][1]["balance"] == 0
    assert switched["accounts"][2]["balance"] == 600
    assert switched["history"][1]["accounts"][1]["balance"] == 600
    assert switched["history"][1]["accounts"][1]["rate"] == 6.5
    with sessions() as db:
        assert NetWorthService(db, 1).calculate_current_net_worth() == 1550.01
        assert HoldingsService(db, 1).get_portfolio_summary()["total_value"] == 1550.01
        assert db.get(User, 1).preferences["test"] == 42
        assert db.query(PlatformCash).count() == 2
        assert db.query(PortfolioCashFlow).count() == db.query(IncomeData).count() == 0


def test_archive_only_empty_and_apply_credited_interest_once(banks):
    c, _ = banks
    split(c)
    added = write(c, "add", name="Extra")
    write(c, "archive", 400, account_id="chase")
    write(c, "archive", account_id=added["accounts"][-1]["id"])
    for _ in range(2):
        result = write(c, "balances", balances={"barclays": 1000.01, "chase": 310}, accept_difference=True)
        assert result["total"] == 1310.01


def test_portfolio_adjustment_requires_reconciliation(banks):
    c, sessions = banks
    split(c)
    with sessions() as db:
        HoldingsService(db, 1).update_platform_cash("Cash", 1400.01)
    stale = transfer(c, expected=409, expected_total=1300.01)
    assert stale["mismatch"] and not stale["ready"]
    transfer(c, expected=400)
    fixed = write(c, "balances", balances={"barclays": 1100.01, "chase": 300})
    assert fixed["ready"] and not fixed["mismatch"]
