"""Current read-only WORTH Home Screen summaries.

The as-of clock is the latest valuation capture, never the HTTP request time.
Intraday quantities can include manual edits since the latest price refresh.
"""
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from math import fsum, isfinite

from sqlalchemy.orm import Session

from app.models import DailyNetWorthSnapshot, PlatformCash, PortfolioCashFlow, NetWorthSnapshot
from app.services.net_worth_service import NetWorthService
from app.services.portfolio_returns import (
    FORWARD_START, ONE_DAY, CashFlow, Valuation, _chain_observations,
    calculate_period_return, closing_portfolio_value, portfolio_value,
    reconciled_portfolio_value,
)
from app.utils.reporting import reporting_day, uk_time


class WidgetUnavailable(ValueError):
    """No reliable timestamp or balance for the widget."""


def _now():
    return datetime.now(timezone.utc)


def _summary(start, end, values, flows, warnings):
    """Use prior-day opening and deduplicated daily inputs for each cumulative point."""
    legacy = start < FORWARD_START
    calculate = _chain_observations if legacy else calculate_period_return

    def through(last):
        return calculate(start, last, values.get(start - ONE_DAY), values.values(), flows)

    result = through(end)
    reasons = []
    if legacy:
        reasons.append("legacy_daily")
    reasons.extend(result["reasons"])
    reasons.extend(warnings)
    # Do not present an unmatched contribution as a market loss. A genuine
    # daily gap can still leave the pound result independently knowable.
    if "unverified_flow" in warnings or "post_snapshot_activity" in warnings:
        result["amount"] = result["percent"] = None
    points = []
    point_dates = []
    if result["percent"] is not None:
        points.append(0.0)
        point_dates.append(start - ONE_DAY)
        cursor = start
        while cursor <= end:
            rate = result["percent"] if cursor == end else through(cursor)["percent"]
            if rate is not None:
                points.append(rate)
                point_dates.append(cursor)
            cursor += ONE_DAY
    return {
        "amount": result["amount"], "percent": result["percent"],
        "status": "unavailable" if result["percent"] is None else ("estimated" if reasons else "available"),
        "reasons": reasons, "points": points, "point_dates": point_dates,
    }


def _needs_reconciliation(events, end, previous, current, latest_cash):
    """Catch a common stale observation when Tracker precedes the account update.

    The quote change alone cannot prove a deposit or withdrawal settled.
    A balance check following the log entry is useful evidence even if market
    movements offset part of the cash flow. An earlier check is insufficient.
    """
    expected = defaultdict(float)
    logged = {}

    def record(broker, delta, stamp):
        expected[broker] += delta
        logged[broker] = max(logged.get(broker, stamp), stamp)

    for event in events:
        if event.effective_date != end or not isfinite(event.amount) or event.amount <= 0:
            continue
        if event.flow_type in ("contribution", "transfer"):
            record(event.destination_platform, event.amount, event.created_at)
        if event.flow_type in ("withdrawal", "transfer"):
            record(event.source_platform, -event.amount, event.created_at)
    for broker, net in expected.items():
        if abs(net) < .005:
            continue
        if previous is None or not broker or broker not in current:
            return True
        change = current[broker] - previous.get(broker, 0)
        if (net > 0 and change >= net - .005) or (net < 0 and change <= net + .005):
            continue
        cash = latest_cash.get(broker)
        recent = (cash and cash.last_updated and cash.last_updated >= logged[broker]
                  and uk_time(cash.last_updated).date() >= end)
        if recent and (change * net > 0 or (net > 0 and (cash.cash_balance or 0) >= net)):
            continue
        return True
    return False


def widget_summary(db: Session, user_id: int, scheduler: dict) -> dict:
    """Report UK day and Monday-to-date returns, retaining older rolling windows."""
    snapshot = db.query(NetWorthSnapshot).filter_by(user_id=user_id).order_by(
        NetWorthSnapshot.timestamp.desc(), NetWorthSnapshot.id.desc(),
    ).first()
    if snapshot is None:
        raise WidgetUnavailable("Waiting for the first account valuation.")
    captured = snapshot.timestamp.replace(tzinfo=timezone.utc)
    end = uk_time(captured).date()
    today = reporting_day()
    now = _now()
    if end > today or captured > now + timedelta(seconds=30):
        raise WidgetUnavailable("The latest valuation is dated in the future.")
    # A manual snapshot cannot claim to have refreshed the market feeds.
    try:
        last_refresh = datetime.fromisoformat(scheduler["last_run"]).replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        last_refresh = None
    partial_refresh = bool(scheduler.get("last_error"))
    stale = (partial_refresh or end != today or last_refresh is None
             or now - min(captured, last_refresh) > timedelta(minutes=15))
    # Use the London date of the valuation, even when the first reading after
    # midnight has not arrived yet. _summary uses Sunday's close as the opening.
    monday = end - end.weekday() * ONE_DAY
    first = end - 7 * ONE_DAY
    # After midnight do not label new holdings or bank changes as yesterday's.
    if end != today:
        totals = snapshot.assets_breakdown
        if reconciled_portfolio_value(snapshot.total_amount, totals) is None:
            raise WidgetUnavailable("The last saved valuation does not reconcile.")
    else:
        totals = NetWorthService(db, user_id).calculate_platform_totals()
    current = portfolio_value(totals)
    if current is None:
        raise WidgetUnavailable("There is no complete valuation.")
    net_worth = fsum(totals.values())
    if not isfinite(net_worth):
        raise WidgetUnavailable("Invalid account totals.")

    values = {end: Valuation(end, current)}
    previous = None
    for row in db.query(DailyNetWorthSnapshot).filter(
        DailyNetWorthSnapshot.user_id == user_id,
        DailyNetWorthSnapshot.snapshot_date.between(first - ONE_DAY, end - ONE_DAY),
    ):
        day = row.snapshot_date
        # Legacy observations are usable as labelled estimates only. The
        # opening for 2027 and all later closes require full validation.
        if day < FORWARD_START - ONE_DAY:
            value = reconciled_portfolio_value(row.total_amount, row.assets_breakdown)
        else:
            value = closing_portfolio_value(day, row.created_at, row.total_amount, row.assets_breakdown)
        values[day] = Valuation(day, value)
        if day == end - ONE_DAY and value is not None:
            previous = row.assets_breakdown

    events = db.query(PortfolioCashFlow).filter(
        PortfolioCashFlow.user_id == user_id,
        PortfolioCashFlow.effective_date >= first,
        PortfolioCashFlow.flow_type.in_(("contribution", "withdrawal", "transfer")),
    ).all()
    flows = [CashFlow(row.effective_date, row.amount, row.flow_type) for row in events]
    warnings = []
    if stale:
        warnings.append("stale_valuation")
    if partial_refresh:
        warnings.append("partial_refresh")
    if any(row.effective_date > end for row in events):
        warnings.append("post_snapshot_activity")
    if any(row.effective_date == end for row in events):
        cash = {c.platform: c for c in db.query(PlatformCash).filter_by(user_id=user_id)}
        if _needs_reconciliation(events, end, previous, totals, cash):
            warnings.append("unverified_flow")
    day = _summary(end, end, values, flows, warnings)
    rolling = _summary(first + ONE_DAY, end, values, flows, warnings)
    if monday == end:
        week_to_date = day
    elif monday == first + ONE_DAY:  # Sunday, the two windows coincide.
        week_to_date = rolling
    else:
        week_to_date = _summary(monday, end, values, flows, warnings)
    return {
        "as_of": captured.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "stale": stale,
        "frozen": False,
        "net_worth": round(net_worth, 2),
        "portfolio": round(current, 2),
        "day": day,
        "week_to_date": week_to_date,
        # Clients through 2.5 label these as seven-day windows. Do not silently
        # change their meaning during an in-place iPhone update or rollback.
        "week": rolling,
        "previous_week": _summary(first, end - ONE_DAY, values, flows, []),
        "previous_week_end": end - ONE_DAY,
    }
