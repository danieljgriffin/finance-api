from datetime import date, datetime, time, timedelta

import pytest

from app.models import DailyNetWorthSnapshot, IncomeData, PortfolioCashFlow, User
from app.services.net_worth_service import NetWorthService
from app.services.portfolio_returns import (
    CashFlow,
    Valuation,
    calculate_period_return,
    closing_portfolio_value,
    portfolio_value,
)


START = date(2027, 1, 1)
DAY = timedelta(days=1)


def period(initial, closes, *flows):
    return calculate_period_return(
        START,
        START + (len(closes) - 1) * DAY,
        Valuation(START - DAY, initial),
        [Valuation(START + i * DAY, amount) for i, amount in enumerate(closes) if amount is not None],
        flows,
    )


def test_linked_return_preserves_gains_before_large_deposit():
    result = period(10_000, [11_000, 21_000], CashFlow(START + DAY, 10_000, "contribution"))
    assert result["amount"] == 1_000
    assert result["percent"] == pytest.approx(10)
    assert result["status"] == "estimated"
    assert result["reasons"] == ["dated_flows"]


def test_multiple_flows_use_start_of_day_deposits_and_end_of_day_withdrawals():
    result = period(
        100, [170, 153],
        CashFlow(START, 50, "contribution"),
        CashFlow(START, 50, "contribution"),
        CashFlow(START, 50, "withdrawal"),
    )
    # £200 grew to £220 before withdrawal, then £170 fell to £153.
    assert result["contributions"] == 100
    assert result["withdrawals"] == 50
    assert result["amount"] == 3
    assert result["percent"] == pytest.approx(-1)


def test_transfers_and_non_period_flows_do_not_change_returns():
    result = period(
        100, [105],
        CashFlow(START - DAY, 40, "contribution"),
        CashFlow(START + DAY, 70, "withdrawal"),
        CashFlow(START, 50, "transfer"),
        CashFlow(START, 30, "correction"),
        CashFlow(START, 40, "baseline"),
    )
    assert result["contributions"] == result["withdrawals"] == 0
    assert result["amount"] == 5
    assert result["percent"] == pytest.approx(5)
    assert result["status"] == "available"
    assert result["reasons"] == []


def test_first_deposit_establishes_capital_and_full_withdrawal_preserves_gain():
    result = period(
        0, [0, 110, 0],
        CashFlow(START + DAY, 100, "contribution"),
        CashFlow(START + 2 * DAY, 110, "withdrawal"),
    )
    assert result["current_value"] == 0
    assert result["amount"] == 10
    assert result["percent"] == pytest.approx(10)


def test_returns_link_across_empty_days_after_full_withdrawal():
    result = period(
        100, [0, 0, 220],
        CashFlow(START, 110, "withdrawal"),
        CashFlow(START + 2 * DAY, 200, "contribution"),
    )
    assert result["amount"] == 30
    assert result["percent"] == pytest.approx(21)


def test_zero_capital_without_funding_does_not_produce_a_percentage():
    empty = period(0, [0])
    assert empty["amount"] == 0
    assert empty["percent"] is None
    assert empty["status"] == "unavailable"
    assert period(0, [100])["percent"] is None
    assert period(100, [0])["percent"] == -100


def test_negative_portfolio_still_has_a_gain_in_pounds():
    result = period(-10, [20])
    assert result["amount"] == 30
    assert result["percent"] is None
    assert result["reasons"] == ["negative_valuation"]


def test_fractional_pence_do_not_accumulate_across_daily_closes():
    result = period(10.005, [10.499, 10.501, 10.993])
    assert result["amount"] == 0.99
    assert result["percent"] == pytest.approx(100 * (10.993 / 10.005 - 1))


def test_live_close_replaces_provisional_close_and_standalone_cash_is_excluded():
    opening = portfolio_value({" Cash ": 3_000, "ISA": 100, "Broker cash": 20})
    final = portfolio_value({"cAsH": 1_000, "ISA": 112, "Broker cash": 20})
    result = calculate_period_return(
        START, START, Valuation(START - DAY, opening),
        [Valuation(START, 110), Valuation(START, final)], [],
    )
    assert result["start_value"] == 120
    assert result["current_value"] == 132
    assert result["amount"] == 12
    assert result["percent"] == pytest.approx(10)
    assert portfolio_value({"Cash": 300}) == 0


@pytest.mark.parametrize("timestamp, expected", [
    (None, None),
    (datetime(2026, 12, 30, 23, 55), None),
    (datetime(2026, 12, 31, 23, 29, 59), None),
    (datetime(2026, 12, 31, 23, 30), 0),
    (datetime(2026, 12, 31, 23, 59, 59), 0),
    (datetime(2027, 1, 1, 0, 0), None),
])
def test_forward_close_requires_timestamp_on_exact_uk_day(timestamp, expected):
    assert closing_portfolio_value(START - DAY, timestamp, 100, {"Cash": 100}) == expected


def test_close_reconciles_bank_cash_before_excluding_it_from_performance():
    observed = datetime(2027, 6, 30, 22, 55)  # BST
    day = observed.date()
    breakdown = {"Broker": 100, "Cash": 30}
    assert closing_portfolio_value(day, observed, 130, breakdown) == 100
    assert closing_portfolio_value(day, observed, 130.01, breakdown) is None
    assert closing_portfolio_value(day, observed, float("inf"), breakdown) is None
    assert closing_portfolio_value(day, observed, 130, {"Broker": None, "Cash": 130}) is None
    assert closing_portfolio_value(day, observed, 130, {"Broker": "130"}) is None


@pytest.mark.parametrize("breakdown", [
    None, {}, {"ISA": 500, "Broker": None}, {"ISA": "bad"}, {"ISA": float("nan")},
    {"ISA": float("inf")}, {"ISA": 1e308, "Pension": 1e308},
])
def test_missing_or_invalid_breakdown_does_not_fabricate_an_opening(breakdown):
    assert portfolio_value(breakdown) is None
    result = period(portfolio_value(breakdown), [10_000])
    assert result["start_value"] is result["amount"] is result["percent"] is None
    assert result["status"] == "unavailable"
    assert result["reasons"] == ["missing_opening"]


@pytest.mark.parametrize("opening", [None, Valuation(START, 100), Valuation(START - 2 * DAY, 100)])
def test_opening_must_be_the_previous_close(opening):
    result = calculate_period_return(START, START, opening, [Valuation(START, 120)], [])
    assert result["amount"] is result["percent"] is None
    assert result["reasons"] == ["missing_opening"]


def test_missing_current_value_does_not_reuse_prior_close():
    result = period(100, [110, None])
    assert result["current_value"] is result["amount"] is result["percent"] is None
    assert result["reasons"] == ["missing_current"]


def test_short_gap_without_flows_can_bridge_but_long_gap_cannot():
    short = period(100, [None, None, 110])
    assert short["percent"] == pytest.approx(10)
    assert short["status"] == "estimated"
    assert short["reasons"] == ["daily_gap"]
    long = period(100, [None, None, None, None, 110])
    assert long["amount"] == 10
    assert long["percent"] is None
    assert long["status"] == "unavailable"


@pytest.mark.parametrize("flow", [
    CashFlow(START, 20, "withdrawal"),
    CashFlow(START, 20, "contribution"),
    CashFlow(START + DAY, 20, "contribution"),
])
def test_missing_close_around_flow_preserves_pounds_but_not_percent(flow):
    result = period(100, [None, 130], flow)
    assert result["amount"] == (50 if flow.flow_type == "withdrawal" else 10)
    assert result["percent"] is None
    assert "missing_flow_close" in result["reasons"]


def test_invalid_flow_amount_does_not_appear_to_be_an_investment_gain():
    result = period(100, [110], CashFlow(START, float("nan"), "contribution"))
    assert result["amount"] is result["percent"] is None
    assert result["reasons"] == ["invalid_flow"]


def test_historical_periods_are_out_of_scope():
    with pytest.raises(ValueError):
        calculate_period_return(START - DAY, START, Valuation(START - 2 * DAY, 100), [], [])


def test_month_and_year_read_the_same_user_scoped_dated_flows(db, test_user_id):
    today = date(2027, 2, 1)
    for offset in range(-1, 31):
        value = 10_000 if offset < 0 else 11_000 if offset == 0 else 21_000
        db.add(DailyNetWorthSnapshot(
            user_id=test_user_id, snapshot_date=START + offset * DAY,
            created_at=datetime.combine(START + offset * DAY, time(23, 55)),
            assets_breakdown={"ISA": value, "Cash": 5_000}, total_amount=value + 5_000,
        ))
    # The old yearly rollup and another account's entries must have no effect.
    db.add(IncomeData(user_id=test_user_id, year="2027", investment=200_000))
    db.add(User(id=2, email="other@example.com"))
    db.add_all([
        PortfolioCashFlow(user_id=test_user_id, effective_date=START + DAY,
                          amount=10_000, flow_type="contribution"),
        PortfolioCashFlow(user_id=test_user_id, effective_date=today,
                          amount=1_000, flow_type="withdrawal"),
        PortfolioCashFlow(user_id=2, effective_date=today,
                          amount=200, flow_type="contribution"),
    ])
    db.flush()

    result = NetWorthService(db, test_user_id).get_portfolio_performance(
        {"ISA": 22_100, "Cash": 9_000}, today=today,
    )
    assert result["month"]["contributions"] == 0
    assert result["year"]["contributions"] == 10_000
    assert result["month"]["withdrawals"] == result["year"]["withdrawals"] == 1_000
    assert result["month"]["amount"] == 2_100
    assert result["year"]["amount"] == 3_100
    assert result["month"]["percent"] == pytest.approx(10)
    assert result["year"]["percent"] == pytest.approx(21)
    assert result["month"]["status"] == result["year"]["status"] == "estimated"
