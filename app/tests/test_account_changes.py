"""Dashboard contract for per-account GBP balance changes, including flows."""
from datetime import date, datetime, time

import pytest
from sqlalchemy import event

from app.models import (
    DailyNetWorthSnapshot, IncomeData, Investment, MonthlyFinancialRecord,
    PlatformCash, PortfolioCashFlow, User,
)


def summary(client, monkeypatch, today):
    monkeypatch.setattr("app.services.net_worth_service.reporting_day", lambda: today)
    response = client.get("/net-worth/dashboard-summary")
    assert response.status_code == 200, response.text
    data = response.json()
    return data, {row["platform"]: row for row in data["platforms"]}


def close(db, day, details, *, observed=None, mismatch=0):
    db.add(DailyNetWorthSnapshot(
        user_id=1, snapshot_date=day, total_amount=sum(details.values()) + mismatch,
        created_at=observed or datetime.combine(day, time(23, 55)), assets_breakdown=details,
    ))


def saved(db, day, details):
    db.add(MonthlyFinancialRecord(
        user_id=1, period_date=day, net_worth=sum(details.values()), details=details,
    ))


def balance(db, name, value):
    db.add(PlatformCash(user_id=1, platform=name, cash_balance=value))


def test_independent_account_comparisons_include_broker_cash_and_deposits(client, db, monkeypatch, test_user_id):
    close(db, date(2026, 12, 31), {"ISA": 100, "Cash": 200, "Closed": 50})
    close(db, date(2027, 1, 31), {"ISA": 150, "Cash": 180, "Closed": 0})
    # An unrelated monthly cache cannot override the validated prior close.
    saved(db, date(2027, 1, 1), {"ISA": 9999})
    balance(db, "ISA", 20)
    balance(db, "Cash", 160)
    balance(db, "Closed", 0)
    balance(db, "New", 25)
    for price in (40, 60):
        db.add(Investment(user_id=1, platform="ISA", name="Test", current_price=price, holdings=1))
    db.add(PortfolioCashFlow(user_id=1, effective_date=date(2027, 2, 1), amount=25,
                             flow_type="contribution", destination_platform="New"))
    db.commit()
    data, rows = summary(client, monkeypatch, date(2027, 2, 1))
    assert data["total_networth"] == 305
    assert rows["ISA"] == dict(platform="ISA", value=120, year_change_amount=20, year_change_percent=20,
                               month_change_amount=-30, month_change_percent=-20)
    assert rows["Cash"]["year_change_amount"] == -40 and rows["Cash"]["year_change_percent"] == -20
    assert rows["Closed"]["year_change_percent"] == -100
    assert rows["Closed"]["month_change_amount"] == 0 and rows["Closed"]["month_change_percent"] is None
    assert rows["New"]["year_change_amount"] == 25 and rows["New"]["year_change_percent"] is None
    assert rows["New"]["month_change_amount"] == 25 and rows["New"]["month_change_percent"] is None
    assert sum(row["year_change_amount"] for row in rows.values()) == data["ytd_change"] == -45
    assert data["portfolio_performance"]["year"]["amount"] == -30
    assert db.query(MonthlyFinancialRecord).one().details == {"ISA": 9999}


@pytest.mark.parametrize("problem", ["missing", "too_early", "unbalanced"])
def test_missing_or_invalid_year_still_allows_month(client, db, monkeypatch, test_user_id, problem):
    if problem != "missing":
        close(db, date(2026, 12, 31), {"ISA": 100},
              observed=datetime(2026, 12, 31, 17) if problem == "too_early" else None,
              mismatch=1 if problem == "unbalanced" else 0)
    close(db, date(2027, 1, 31), {"ISA": 200})
    balance(db, "ISA", 220)
    db.commit()
    data, rows = summary(client, monkeypatch, date(2027, 2, 1))
    assert not data["year_change_available"] and data["month_change_available"]
    assert rows["ISA"]["year_change_amount"] is rows["ISA"]["year_change_percent"] is None
    assert rows["ISA"]["month_change_amount"] == 20 and rows["ISA"]["month_change_percent"] == 10


def test_uk_summer_close_and_known_zero_year_opening(client, db, monkeypatch, test_user_id):
    close(db, date(2026, 12, 31), {"ISA": 0})
    close(db, date(2027, 6, 30), {"ISA": 40}, observed=datetime(2027, 6, 30, 22, 30))
    balance(db, "ISA", 50)
    db.commit()
    _, rows = summary(client, monkeypatch, date(2027, 7, 1))
    assert rows["ISA"]["year_change_amount"] == 50 and rows["ISA"]["year_change_percent"] is None
    assert rows["ISA"]["month_change_amount"] == 10 and rows["ISA"]["month_change_percent"] == 25


def test_legacy_months_and_annual_rollup_still_independent(client, db, monkeypatch, test_user_id):
    saved(db, date(2026, 1, 1), {"Broker": 200, "Cash": 300})
    saved(db, date(2026, 12, 1), {"Broker": 300, "Cash": 300})
    balance(db, "Broker", 330)
    balance(db, "Cash", 300)
    balance(db, "New", 40)
    db.add(IncomeData(user_id=1, year="2026", investment=50))
    db.commit()
    data, rows = summary(client, monkeypatch, date(2026, 12, 31))
    assert rows["Broker"]["month_change_percent"] == 10
    assert rows["Broker"]["year_change_amount"] == 130 and rows["Broker"]["year_change_percent"] == 65
    assert rows["Cash"]["year_change_percent"] == 0
    assert rows["New"]["year_change_percent"] is None and rows["New"]["year_change_amount"] == 40
    assert data["portfolio_performance"]["year"]["amount"] == 120


@pytest.mark.parametrize("day, budget", [
    (date(2026, 12, 31), 4), (date(2027, 1, 2), 3), (date(2027, 2, 1), 3),
])
def test_account_count_does_not_multiply_queries(client, db, monkeypatch, test_user_id, day, budget):
    details = {f"Broker{i}": 100 for i in range(20)}
    for platform in details:
        balance(db, platform, 200)
    saved(db, date(2026, 1, 1), details)
    saved(db, date(2026, 12, 1), details)
    close(db, date(2026, 12, 31), details)
    close(db, date(2027, 1, 31), details)
    db.add(User(id=2, email="other@example.invalid"))
    db.add(PlatformCash(user_id=2, platform="Broker0", cash_balance=2000))
    db.add(Investment(user_id=2, platform="Broker1", name="Other", holdings=5, current_price=200))
    db.commit()
    statements = []
    connection = db.connection()

    def record(conn, cursor, stmt, params, context, many):
        statements.append(stmt)

    event.listen(connection, "before_cursor_execute", record)
    try:
        data, rows = summary(client, monkeypatch, day)
    finally:
        event.remove(connection, "before_cursor_execute", record)
    assert len(rows) == 20 and data["total_networth"] == 4000
    assert all(row["year_change_percent"] == 100 for row in rows.values())
    assert 0 < len(statements) <= budget
    assert all(sql.lstrip().startswith("SELECT") for sql in statements)
