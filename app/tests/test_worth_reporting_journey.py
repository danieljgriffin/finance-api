"""Synthetic UK reporting journeys. Only the nightly close bypasses the HTTP API."""

from datetime import date, datetime, time

import pytest

from app.services.analytics_service import AnalyticsService


ISA = "InvestEngine ISA"
SECOND_BROKER = "Trading212 ISA"


def request(client, method, path, payload=None):
    response = client.request(method, path, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def balance(client, platform, amount):
    request(client, "POST", f"/holdings/cash/{platform}", {"cash_balance": amount})


def dashboard(client):
    return request(client, "GET", "/net-worth/dashboard-summary")


@pytest.fixture
def position(client, db, test_user_id, monkeypatch):
    """Start with ten £100 shares and £1,200 in the bank at the last UK close."""
    day = date(2026, 12, 31)
    for module in ("app.services.net_worth_service", "app.routers.net_worth",
                   "app.routers.cashflow", "app.routers.banks"):
        monkeypatch.setattr(module + ".reporting_day", lambda: day)
    service = AnalyticsService(db, test_user_id)

    def close_and_advance(next_day):
        nonlocal day
        # All dates here are in winter, so UK local time is UTC.
        service.capture_snapshot(scheduled=True, timestamp=datetime.combine(day, time(23, 55)))
        day = next_day

    balance(client, "Cash", 1200)
    holding = request(client, "POST", "/holdings/", {
        "platform": ISA, "name": "Example", "symbol": "EXM.L",
        "holdings": 10, "average_buy_price": 100, "current_price": 100, "amount_spent": 1000,
    })
    close_and_advance(date(2027, 1, 1))
    return f"/holdings/{holding['id']}", close_and_advance


def test_payday_purchase_sale_transfer_and_withdrawal(client, position):
    holding, close_and_advance = position
    request(client, "POST", "/cashflow/payday", [
        {"entry_key": "pay", "income_amount": 2000, "income_date": "2027-01-01"},
        {"entry_key": "fund", "investment_amount": 100, "investment_date": "2027-01-01",
         "source_platform": "Barclays", "destination_platform": ISA},
    ])
    # The tracker explains movements. Bank observations and broker balances value them.
    assert dashboard(client)["total_networth"] == 2200
    balance(client, "Cash", 3100)
    balance(client, ISA, 100)
    funded = dashboard(client)
    assert funded["total_networth"] == 4200
    assert funded["mom_change"] == funded["ytd_change"] == 2000
    broker = next(row for row in funded["platforms"] if row["platform"] == ISA)
    assert broker["month_change_amount"] == 100
    assert broker["month_change_percent"] == 10
    for period in ("month", "year"):
        result = funded["portfolio_performance"][period]
        assert result["start_value"] == 1000 and result["current_value"] == 1100
        assert result["contributions"] == 100
        assert result["amount"] == result["percent"] == 0

    # Buy with the cash already inside the ISA. No additional funding entry.
    request(client, "PUT", holding, {"holdings": 11, "amount_spent": 1100})
    balance(client, ISA, 0)
    assert dashboard(client)["portfolio_performance"] == funded["portfolio_performance"]
    close_and_advance(date(2027, 1, 2))
    request(client, "PUT", holding, {"current_price": 110})
    gained = dashboard(client)
    assert gained["total_networth"] == 4310
    assert request(client, "GET", "/holdings/portfolio")["total_pl"] == 110

    # Realise the gain but leave the proceeds in the ISA. Open P/L disappears,
    # while the gain remains part of this month's and this year's performance.
    request(client, "DELETE", holding)
    balance(client, ISA, 1210)
    assert request(client, "GET", "/holdings/portfolio")["total_pl"] == 0
    assert dashboard(client)["portfolio_performance"] == gained["portfolio_performance"]

    request(client, "POST", "/cashflow/movements", {
        "event_key": "transfer", "effective_date": "2027-01-02", "amount": 200,
        "flow_type": "transfer", "source_platform": ISA, "destination_platform": SECOND_BROKER,
    })
    balance(client, ISA, 1010)
    balance(client, SECOND_BROKER, 200)
    assert dashboard(client)["portfolio_performance"] == gained["portfolio_performance"]

    request(client, "POST", "/cashflow/movements", {
        "event_key": "withdraw", "effective_date": "2027-01-02", "amount": 200,
        "flow_type": "withdrawal", "source_platform": SECOND_BROKER,
        "destination_platform": "Barclays",
    })
    balance(client, SECOND_BROKER, 0)
    balance(client, "Cash", 3300)
    final = dashboard(client)
    assert final["total_networth"] == 4310
    assert final["mom_change"] == final["ytd_change"] == 2110
    for period in ("month", "year"):
        result = final["portfolio_performance"][period]
        assert result["current_value"] == 1010
        assert result["contributions"] == 100 and result["withdrawals"] == 200
        assert result["amount"] == 110
        assert result["percent"] == pytest.approx(10)
        assert result["status"] == "estimated"
    year = next(row for row in request(client, "GET", "/cashflow/income") if row["year"] == "2027")
    assert (year["income"], year["investment"]) == (2000, 100)


def test_february_resets_month_and_links_year_across_mid_period_funding(client, position):
    holding, close_and_advance = position
    request(client, "PUT", holding, {"current_price": 110})
    close_and_advance(date(2027, 1, 2))
    # Double the position after the 10% gain. February's 10% loss now costs £220.
    request(client, "POST", "/cashflow/tracker-entries", {
        "entry_key": "jan-funding", "investment_amount": 1100, "investment_date": "2027-01-02",
        "source_platform": "Barclays", "destination_platform": ISA,
    })
    balance(client, "Cash", 100)
    request(client, "PUT", holding, {"holdings": 20, "amount_spent": 2100, "average_buy_price": 105})
    for day in range(3, 32):
        close_and_advance(date(2027, 1, day))
    close_and_advance(date(2027, 2, 1))
    request(client, "PUT", holding, {"current_price": 99})
    summary = dashboard(client)
    assert summary["total_networth"] == 2080
    assert summary["mom_change"] == -220
    assert summary["mom_change_percent"] == pytest.approx(-220 / 2300 * 100)
    assert summary["ytd_change"] == -120
    assert summary["ytd_change_percent"] == pytest.approx(-120 / 2200 * 100)
    month = summary["portfolio_performance"]["month"]
    assert month["start_value"] == 2200 and month["contributions"] == 0
    assert month["amount"] == -220 and month["percent"] == pytest.approx(-10)
    year = summary["portfolio_performance"]["year"]
    assert year["start_value"] == 1000 and year["contributions"] == 1100
    assert year["amount"] == -120
    assert year["percent"] == pytest.approx(-1)  # 1.10 × 0.90 − 1


def test_backdated_funding_missing_its_close_keeps_pounds_and_withholds_percent(client, position):
    holding, close_and_advance = position
    close_and_advance(date(2027, 1, 3))  # The scheduled close on 2 January was missed.
    request(client, "POST", "/cashflow/tracker-entries", {
        "entry_key": "late-funding", "investment_amount": 100, "investment_date": "2027-01-02",
        "source_platform": "Barclays", "destination_platform": ISA,
    })
    balance(client, "Cash", 1100)
    balance(client, ISA, 100)
    request(client, "PUT", holding, {"current_price": 105})
    summary = dashboard(client)
    assert summary["mom_change"] == summary["ytd_change"] == 50
    for period in ("month", "year"):
        result = summary["portfolio_performance"][period]
        assert result["amount"] == 50
        assert result["percent"] is None
        assert result["status"] == "unavailable"
        assert "missing_flow_close" in result["reasons"]
