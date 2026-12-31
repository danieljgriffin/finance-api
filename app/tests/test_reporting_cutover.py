import asyncio
from datetime import date, datetime

import pytest

from app.models import (
    DailyNetWorthSnapshot, IncomeData, MonthlyFinancialRecord, NetWorthSnapshot, PlatformCash,
    PlannedPurchaseReceipt, PortfolioCashFlow,
)
from app.services.analytics_service import AnalyticsService
from app.services.net_worth_service import NetWorthService


def set_day(monkeypatch, day):
    for module in ("app.services.net_worth_service", "app.routers.net_worth", "app.routers.cashflow"):
        monkeypatch.setattr(module + ".reporting_day", lambda: day)


def test_year_boundary_does_not_move_with_first_visit(client, db, monkeypatch, test_user_id):
    set_day(monkeypatch, date(2027, 1, 1))
    year = client.get("/cashflow/income").json()[0]
    assert year["year"] == "2027" and year["income"] == year["investment"] == 0
    assert db.query(IncomeData).count() == 0
    cash = PlatformCash(user_id=test_user_id, platform="Cash", cash_balance=3000)
    broker = PlatformCash(user_id=test_user_id, platform="InvestEngine ISA", cash_balance=10000)
    old = MonthlyFinancialRecord(user_id=test_user_id, period_date=date(2026, 12, 1),
                                 net_worth=12345, details={"Cash": 12345})
    db.add_all([cash, broker, old])
    db.commit()
    service = AnalyticsService(db, test_user_id)
    service.capture_snapshot(scheduled=True, timestamp=datetime(2026, 12, 31, 23, 55))
    # Record pay, then move existing bank money into the portfolio before first read.
    cash.cash_balance = 3500
    broker.cash_balance = 10500
    db.commit()
    activity = {
        "entry_key": "new-year", "income_amount": 1000, "income_date": "2027-01-01",
        "investment_amount": 500, "investment_date": "2027-01-01",
        "destination_platform": broker.platform,
    }
    for _ in range(2):
        assert client.post("/cashflow/tracker-entries", json=activity).status_code == 200
    assert db.query(PortfolioCashFlow).count() == 1
    summary = client.get("/net-worth/dashboard-summary").json()
    assert summary["month_change_available"] and summary["year_change_available"]
    assert summary["mom_change"] == summary["ytd_change"] == 1000
    for result in summary["portfolio_performance"].values():
        assert result["contributions"] == 500
        assert result["start_value"] == 10000
        assert result["amount"] == result["percent"] == 0
        assert result["status"] == "estimated"
    assert client.get("/net-worth/monthly-tracker").json()[0]["total_networth"] == 13000
    assert db.query(MonthlyFinancialRecord).count() == 1  # GETs don't write.
    for minute in (0, 5):
        service.capture_snapshot(scheduled=True, timestamp=datetime(2027, 1, 1, 0, minute))
    assert db.query(MonthlyFinancialRecord).count() == 2
    assert db.query(MonthlyFinancialRecord).filter_by(period_date=date(2027, 1, 1)).one().net_worth == 13000
    assert client.post("/net-worth/snapshot?year=2026&month=Dec").status_code == 409
    assert old.net_worth == 12345 and old.details == {"Cash": 12345}
    assert client.get("/net-worth/graph-data?period=YTD").json()[0]["value"] == 14000


def test_bst_incomplete_run_cannot_replace_good_close(db, test_user_id, client, monkeypatch):
    set_day(monkeypatch, date(2027, 7, 1))
    broker = PlatformCash(user_id=test_user_id, platform="InvestEngine ISA", cash_balance=1000)
    db.add(broker)
    db.commit()
    service = AnalyticsService(db, test_user_id)
    service.capture_snapshot(scheduled=True, timestamp=datetime(2027, 6, 30, 22, 20))
    assert db.query(DailyNetWorthSnapshot).count() == 0
    service.capture_snapshot(scheduled=True, timestamp=datetime(2027, 6, 30, 22, 50))
    broker.cash_balance = 1200
    db.commit()
    service.capture_snapshot(scheduled=True, complete=False, timestamp=datetime(2027, 6, 30, 22, 55))
    service.capture_snapshot(scheduled=True, timestamp=datetime(2027, 6, 30, 23, 5))
    close = db.query(DailyNetWorthSnapshot).one()
    assert close.total_amount == 1000
    assert close.snapshot_date == date(2027, 6, 30)
    assert close.created_at == datetime(2027, 6, 30, 22, 50)
    opening = db.query(MonthlyFinancialRecord).one()
    assert opening.period_date == date(2027, 7, 1)
    assert opening.net_worth == 1000
    summary = client.get("/net-worth/dashboard-summary").json()
    assert summary["portfolio_performance"]["month"]["percent"] == pytest.approx(20)
    assert summary["portfolio_performance"]["year"]["percent"] is None
    assert summary["year_change_available"] is False


def test_no_last_close_means_no_made_up_baseline(client, db, monkeypatch, test_user_id):
    set_day(monkeypatch, date(2027, 1, 4))
    db.add(PlatformCash(user_id=test_user_id, platform="Broker", cash_balance=10500))
    db.commit()
    AnalyticsService(db, test_user_id).capture_snapshot(
        scheduled=True, timestamp=datetime(2027, 1, 4, 9, 5)
    )
    assert client.get("/net-worth/monthly-tracker").json() == []
    data = client.get("/net-worth/dashboard-summary").json()
    assert data["total_networth"] == 10500
    assert not data["month_change_available"]
    assert data["portfolio_performance"]["month"]["status"] == "unavailable"
    assert data["portfolio_performance"]["year"]["amount"] is None
    assert db.query(MonthlyFinancialRecord).count() == 0


@pytest.mark.parametrize("observed", [None, datetime(2026, 12, 31, 11, 37)])
def test_legacy_opening_cannot_substitute_for_missing_or_daytime_close(
    observed, client, db, monkeypatch, test_user_id,
):
    day = date(2027, 1, 1)
    set_day(monkeypatch, day)
    db.add(MonthlyFinancialRecord(user_id=test_user_id, period_date=day,
                                  net_worth=499, details={"ISA": 499}))
    db.add(PlatformCash(user_id=test_user_id, platform="ISA", cash_balance=110))
    if observed:
        db.add(DailyNetWorthSnapshot(
            user_id=test_user_id, snapshot_date=observed.date(), created_at=observed,
            total_amount=100, assets_breakdown={"ISA": 100},
        ))
    db.commit()
    data = client.get("/net-worth/dashboard-summary").json()
    assert not data["month_change_available"] and not data["year_change_available"]
    for period in data["portfolio_performance"].values():
        assert period["amount"] is period["percent"] is None
        assert "missing_opening" in period["reasons"]
    assert client.get("/net-worth/monthly-tracker").json() == []
    assert client.get("/net-worth/history/2027").json() == []
    assert client.get("/net-worth/graph-data?period=MAX").json() == []
    assert client.post("/net-worth/snapshot?year=2027&month=Jan").status_code == 409
    assert NetWorthService(db, test_user_id).last_daily_close(day) is None
    assert db.query(MonthlyFinancialRecord).one().net_worth == 499


def test_prior_close_beats_conflicting_legacy_cache_across_all_views(
    client, db, monkeypatch, test_user_id,
):
    day = date(2027, 1, 1)
    set_day(monkeypatch, day)
    db.add(MonthlyFinancialRecord(user_id=test_user_id, period_date=day,
                                  net_worth=999, details={"ISA": 999}))
    db.add_all([
        PlatformCash(user_id=test_user_id, platform="ISA", cash_balance=110),
        PlatformCash(user_id=test_user_id, platform="Cash", cash_balance=60),
        DailyNetWorthSnapshot(
            user_id=test_user_id, snapshot_date=date(2026, 12, 31),
            created_at=datetime(2026, 12, 31, 23, 55), total_amount=150,
            assets_breakdown={"ISA": 100, "Cash": 50},
        ),
    ])
    db.commit()
    # An automated refresh can read through a legacy row without duplicating it.
    AnalyticsService(db, test_user_id).capture_snapshot(
        scheduled=True, timestamp=datetime(2027, 1, 1, 0, 5),
    )
    data = client.get("/net-worth/dashboard-summary").json()
    assert data["mom_change"] == data["ytd_change"] == 20
    for period in data["portfolio_performance"].values():
        assert period["start_value"] == 100
        assert period["amount"] == 10
        assert period["percent"] == pytest.approx(10)
    expected = [{"date": "2027-01-01", "value": 150, "platform_breakdown": {"ISA": 100, "Cash": 50}}]
    assert client.get("/net-worth/history/2027").json() == expected
    assert client.get("/net-worth/history/all").json() == expected
    assert client.get("/net-worth/graph-data?period=MAX").json() == expected
    assert client.get("/net-worth/monthly-tracker").json()[0]["total_networth"] == 150
    assert db.query(MonthlyFinancialRecord).one().net_worth == 999


def test_daytime_row_on_deposit_day_cannot_be_used_for_compounding(client, db, monkeypatch, test_user_id):
    day = date(2027, 1, 2)
    set_day(monkeypatch, day)
    db.add(PlatformCash(user_id=test_user_id, platform="ISA", cash_balance=160))
    for observed, value in [(datetime(2026, 12, 31, 23, 55), 100), (datetime(2027, 1, 1, 12), 110)]:
        db.add(DailyNetWorthSnapshot(
            user_id=test_user_id, snapshot_date=observed.date(), created_at=observed,
            total_amount=value, assets_breakdown={"ISA": value},
        ))
    db.add(PortfolioCashFlow(user_id=test_user_id, effective_date=date(2027, 1, 1),
                             amount=50, flow_type="contribution"))
    db.commit()
    period = client.get("/net-worth/dashboard-summary").json()["portfolio_performance"]["year"]
    assert period["amount"] == 10
    assert period["percent"] is None and "missing_flow_close" in period["reasons"]
    assert client.get("/net-worth/graph-data?period=YTD").json() == []
    assert NetWorthService(db, test_user_id).last_daily_close(day) == date(2026, 12, 31)


def test_purchase_retry_is_atomic_and_does_not_imply_a_deposit(client, db, test_user_id):
    plan = {"allocations": [{"platform": "InvestEngine ISA", "amount_pence": 10000,
                            "funds": [{"name": "Demo", "amount_pence": 10000,
                                       "instrument": {"symbol": "DEMO.L"}}]}]}
    assert client.put("/finance-plan", json=plan).status_code == 200
    purchase = {"entry_key": "order-1", "platform": "InvestEngine ISA",
                "symbol": "DEMO.L", "holdings": 10, "amount_spent": 100}
    first = client.post("/finance-plan/purchase", json=purchase)
    assert first.status_code == 200
    assert client.post("/finance-plan/purchase", json=purchase).json() == first.json()
    changed = dict(purchase, amount_spent=110)
    assert client.post("/finance-plan/purchase", json=changed).status_code == 409
    assert client.post("/finance-plan/purchase", json=dict(changed, entry_key="order-2")).status_code == 200
    assert client.post("/finance-plan/purchase", json=purchase).json() == first.json()
    assert db.query(PlannedPurchaseReceipt).count() == 2
    position, = client.get("/holdings/").json()["InvestEngine ISA"]
    assert position["holdings"] == 20 and position["amount_spent"] == 210
    assert db.query(PortfolioCashFlow).count() == 0


def test_manual_capture_reports_stored_value_without_creating_close(client, db, test_user_id):
    db.add(PlatformCash(user_id=test_user_id, platform="Cash", cash_balance=200))
    db.commit()
    assert client.post("/analytics/capture").json()["net_worth"] == 200
    assert client.post("/net-worth/snapshot/intraday").json()["value"] == 200
    assert db.query(NetWorthSnapshot).count() == 2
    assert db.query(DailyNetWorthSnapshot).count() == 0


def test_partial_sync_warns_until_recovery_and_still_refreshes_other_accounts(
    client, db, monkeypatch, test_user_id
):
    from app.main import app, refresh_and_capture
    from app.services.holdings_service import HoldingsService

    scheduled = []
    status = {}
    monkeypatch.setattr(app.state, "scheduler_status", status)
    monkeypatch.setattr(AnalyticsService, "capture_snapshot",
                        lambda self, **kwargs: scheduled.append(kwargs))
    monkeypatch.setattr(AnalyticsService, "cleanup_history", lambda self: None)
    connections = [
        dict(platform="Trading212 " + t.upper(), account_type=t, api_key_id="test", api_secret_key="test")
        for t in ("isa", "gia")
    ]
    monkeypatch.setattr(HoldingsService, "get_trading212_connections", lambda self: connections)
    attempts = []

    async def sync(self, *args, account_type):
        attempts.append(account_type)
        if len(attempts) == 1:
            raise ValueError("sensitive upstream response")

    async def prices(self):
        return {"updated_count": 1}

    monkeypatch.setattr(HoldingsService, "sync_trading212_investments", sync)
    monkeypatch.setattr(HoldingsService, "update_all_prices_async", prices)
    asyncio.run(refresh_and_capture(db, status))
    assert attempts == ["isa", "gia"]
    assert scheduled == [dict(scheduled=True, complete=False)]
    assert status["last_status"] == "partial"
    warning = client.get("/net-worth/dashboard-summary").json()["sync_warning"]
    assert "Trading212 ISA" in warning and "sensitive" not in warning
    asyncio.run(refresh_and_capture(db, status))
    assert scheduled[-1]["complete"] is True
    assert status["last_status"] == "completed"
    assert client.get("/net-worth/dashboard-summary").json()["sync_warning"] is None


def test_zero_opening_is_known_but_has_no_balance_growth_percentage(client, db, monkeypatch, test_user_id):
    set_day(monkeypatch, date(2027, 1, 1))
    bank = PlatformCash(user_id=test_user_id, platform="Cash", cash_balance=0)
    db.add(bank)
    db.commit()
    AnalyticsService(db, test_user_id).capture_snapshot(
        scheduled=True, timestamp=datetime(2026, 12, 31, 23, 55)
    )
    bank.cash_balance = 150
    db.commit()
    summary = client.get("/net-worth/dashboard-summary").json()
    assert summary["month_change_available"] and summary["year_change_available"]
    assert summary["mom_change"] == summary["ytd_change"] == 150
    assert summary["mom_change_percent"] is summary["ytd_change_percent"] is None
    assert summary["platforms"][0]["month_change_percent"] is None
    service = AnalyticsService(db, test_user_id)
    service.capture_snapshot(scheduled=True, timestamp=datetime(2027, 1, 31, 23, 55))
    set_day(monkeypatch, date(2027, 2, 1))
    february, january = client.get("/net-worth/monthly-tracker").json()
    assert january["mom_change_amount"] is january["mom_change_percent"] is None
    assert february["mom_change_amount"] == 150
    assert february["mom_change_percent"] is None
