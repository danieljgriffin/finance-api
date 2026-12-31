"""Use synthetic holdings, bank balances and UK closes in isolated SQLite."""

from datetime import date, datetime, time, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import User
from app.services.analytics_service import AnalyticsService


ENGINE = "InvestEngine ISA"
TRADING = "Trading212 ISA"


@pytest.fixture
def sessions():
    """The order confirmation guard requires its own SQLite transaction per request."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    try:
        with factory() as db:
            db.add(User(id=1, email="example@example.invalid"))
            db.commit()
        yield factory
    finally:
        engine.dispose()


@pytest.fixture
def client(sessions):
    def isolated_db():
        with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = isolated_db
    try:
        yield TestClient(app, headers={"Authorization": f"Bearer {settings.API_TOKEN}"})
    finally:
        del app.dependency_overrides[get_db]


def request(client, method, path, **data):
    response = client.request(method, path, json=data or None)
    assert response.status_code == 200, response.text
    return response.json()


def cash(client, account, balance):
    request(client, "POST", f"/holdings/cash/{account}", cash_balance=balance)


def bank_balance(client, barclays):
    """Barclays is the funding bank. Chase stays untouched throughout."""
    state = request(client, "GET", "/banks")
    updated = request(client, "POST", "/banks", kind="balances", revision=state["revision"],
                      expected_total=state["total"], accept_difference=True,
                      balances={"barclays": barclays, "chase": 300})
    assert updated["ready"] and updated["total"] == barclays + 300


def order_cash(client, broker, *, total, waiting):
    """Confirm absolute cash and verify the order portion is included exactly once."""
    def read():
        rows = request(client, "GET", "/holdings/order-cash")
        return next(row for row in rows if row["platform"] == broker)

    prior = read()
    request(client, "PUT", "/holdings/order-cash", platform=broker, total=total,
            waiting=waiting, revision=prior["revision"], expected_total=prior["total"])
    saved = read()
    assert saved["total"] == total
    assert saved["waiting"] == waiting
    assert request(client, "GET", f"/holdings/cash/{broker}")["cash_balance"] == total


def fund(client, broker, units):
    return request(client, "POST", "/holdings/", platform=broker, name="Example fund",
                   symbol="EXM.L", holdings=units, current_price=10, average_buy_price=10,
                   amount_spent=10 * units)


@pytest.fixture
def next_day(sessions, monkeypatch):
    """Use the real close writer at 23:55 GMT without enabling background jobs."""
    day = date(2026, 12, 31)
    for module in ("app.routers.cashflow", "app.routers.net_worth", "app.routers.banks",
                   "app.services.net_worth_service"):
        monkeypatch.setattr(module + ".reporting_day", lambda: day)

    def advance():
        nonlocal day
        with sessions() as db:
            AnalyticsService(db, 1).capture_snapshot(
                scheduled=True, timestamp=datetime.combine(day, time(23, 55))
            )
        day += timedelta(days=1)

    return advance


def check_january(client, *, opening, bank, withdrawal=0, gain=0):
    summary = request(client, "GET", "/net-worth/dashboard-summary")
    assert summary["total_networth"] == bank + opening + gain
    assert summary["platform_breakdown"]["Cash"] == bank + withdrawal
    assert summary["mom_change"] == summary["ytd_change"] == gain
    for period in ("month", "year"):
        result = summary["portfolio_performance"][period]
        assert result["start_value"] == opening
        assert result["current_value"] == opening + gain - withdrawal
        assert result["contributions"] == 0
        assert result["withdrawals"] == withdrawal
        assert result["amount"] == gain
        assert result["percent"] == pytest.approx(100 * gain / opening)
    return summary


@pytest.mark.parametrize("broker", [ENGINE, "HL Stocks & Shares LISA"])
def test_december_credit_waits_for_january_execution_without_a_second_deposit(client, next_day, broker):
    bank_balance(client, barclays=1600)
    cash(client, broker, 20)
    holding = fund(client, broker, 100)
    request(client, "POST", "/cashflow/tracker-entries", entry_key="december-credit",
            source_platform="Barclays", destination_platform=broker,
            investment_amount=880, investment_date="2026-12-31")
    bank_balance(client, barclays=720)
    order_cash(client, broker, total=900, waiting=880)  # Includes the original £20.
    for _ in range(3):
        next_day()
        waiting = check_january(client, opening=1900, bank=1020)
        assert waiting["platform_breakdown"][broker] == 1900
        assert request(client, "GET", "/holdings/portfolio")["total_pl"] == 0

    # On 3 January only £500 executes. The other £380 stays with the broker.
    path = f"/holdings/{holding['id']}"
    request(client, "PUT", path, holdings=150, amount_spent=1500)
    order_cash(client, broker, total=400, waiting=380)
    check_january(client, opening=1900, bank=1020)
    next_day()
    request(client, "PUT", path, holdings=188, amount_spent=1880)
    order_cash(client, broker, total=20, waiting=0)
    check_january(client, opening=1900, bank=1020)
    order_cash(client, broker, total=18.75, waiting=0)  # A £1.25 fee is a real cost.
    check_january(client, opening=1900, bank=1020, gain=-1.25)
    years = request(client, "GET", "/cashflow/income")
    assert {row["year"]: row["investment"] for row in years} == {"2026": 880, "2027": 0}
    activity = request(client, "GET", "/cashflow/activity")
    assert [(item["kind"], item["day"], item["amount"]) for item in activity] == [
        ("contribution", "2026-12-31", 880)]


def test_direct_isa_transfer_waits_in_destination_cash_then_becomes_shares(client, next_day):
    bank_balance(client, barclays=700)
    cash(client, TRADING, 700)
    cash(client, ENGINE, 20)
    next_day()
    request(client, "POST", "/cashflow/movements", event_key="direct-isa-transfer",
            flow_type="transfer", source_platform=TRADING, destination_platform=ENGINE,
            amount=500, effective_date="2027-01-01")
    cash(client, TRADING, 200)
    order_cash(client, ENGINE, total=520, waiting=500)
    pending = check_january(client, opening=720, bank=1000)
    changes = {item["platform"]: item["month_change_amount"] for item in pending["platforms"]}
    assert changes[TRADING] == -500 and changes[ENGINE] == 500
    next_day()
    fund(client, ENGINE, 50)
    order_cash(client, ENGINE, total=20, waiting=0)
    check_january(client, opening=720, bank=1000)
    assert request(client, "GET", "/cashflow/income")[0]["investment"] == 0
    assert [item["kind"] for item in request(client, "GET", "/cashflow/activity")] == ["transfer"]


def test_sale_proceeds_wait_at_broker_until_actual_withdrawal(client, next_day):
    bank_balance(client, barclays=700)
    cash(client, ENGINE, 20)
    holding = fund(client, ENGINE, 50)
    next_day()
    request(client, "DELETE", f"/holdings/{holding['id']}")
    order_cash(client, ENGINE, total=520, waiting=0)
    check_january(client, opening=520, bank=1000)
    assert request(client, "GET", "/cashflow/activity") == []
    next_day()
    request(client, "POST", "/cashflow/movements", event_key="broker-withdrawal",
            flow_type="withdrawal", source_platform=ENGINE, destination_platform="Barclays",
            amount=500, effective_date="2027-01-02")
    order_cash(client, ENGINE, total=20, waiting=0)
    bank_balance(client, barclays=1200)
    check_january(client, opening=520, bank=1000, withdrawal=500)
    assert [item["kind"] for item in request(client, "GET", "/cashflow/activity")] == ["withdrawal"]
