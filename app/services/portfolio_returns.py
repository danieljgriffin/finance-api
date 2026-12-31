"""Read-only daily portfolio returns. Calendar dates are inclusive UK dates."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from math import fsum, isclose, isfinite
from typing import Iterable, Mapping, NamedTuple, Optional

from app.utils.portfolio import is_standalone_cash_platform
from app.utils.reporting import is_close_window


FORWARD_START = date(2027, 1, 1)
ONE_DAY = timedelta(days=1)
MAX_BRIDGED_DAYS = 3


class Valuation(NamedTuple):
    day: date
    value: Optional[float]


class CashFlow(NamedTuple):
    day: date
    amount: float
    flow_type: str


def _finite(value) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _checked_sum(amounts: Iterable[float]) -> Optional[float]:
    try:
        return _finite(fsum(amounts))
    except OverflowError:
        return None


def portfolio_value(breakdown: Optional[Mapping]) -> Optional[float]:
    """Use only complete GBP breakdowns. Broker cash remains invested capital."""
    if not isinstance(breakdown, Mapping) or not breakdown:
        return None
    values = []
    for name, raw in breakdown.items():
        amount = _finite(raw)
        if not isinstance(name, str) or not name.strip() or amount is None:
            return None
        if not is_standalone_cash_platform(name):
            values.append(amount)
    return _checked_sum(values)


def closing_portfolio_value(
    day: date, observed: Optional[datetime], total: float, breakdown: Optional[Mapping]
) -> Optional[float]:
    """Check the same boundary on writes and reads, including imported rows.

    Older schedulers wrote throughout the day. A matching snapshot_date alone
    does not establish a close. Also require the numeric account balances to
    reconcile to the recorded net worth to within half a penny.
    """
    if not is_close_window(day, observed):
        return None
    return reconciled_portfolio_value(total, breakdown)


def reconciled_portfolio_value(total: float, breakdown: Optional[Mapping]) -> Optional[float]:
    """Check amounts only. A forward close must also pass the UK time check above."""
    if not isinstance(total, (int, float)) or _finite(total) is None:
        return None
    if not isinstance(breakdown, Mapping) or any(not isinstance(n, (int, float)) for n in breakdown.values()):
        return None
    value = portfolio_value(breakdown)
    if value is None:
        return None
    combined = _checked_sum(breakdown.values())
    if combined is None or not isclose(combined, total, rel_tol=0.0, abs_tol=0.005):
        return None
    return value


def calculate_period_return(
    start: date,
    end: date,
    opening: Optional[Valuation],
    closes: Iterable[Valuation],
    flows: Iterable[CashFlow],
) -> dict:
    """Chain daily growth factors, with deposits at open and withdrawals at close.

    A dated flow has no execution time, so its percentage is an estimate.
    Supply the prior day's close as opening and today's live value last.
    A missing intermediate close can invalidate the percentage independently
    of the gain in pounds, which only needs both endpoints and the flows.
    """
    if start < FORWARD_START or end < start:
        raise ValueError("Expected a forward period starting on or after 1 January 2027")
    return _chain_observations(start, end, opening, closes, flows)


def _chain_observations(
    start: date,
    end: date,
    opening: Optional[Valuation],
    closes: Iterable[Valuation],
    flows: Iterable[CashFlow],
) -> dict:
    """Shared arithmetic. Only widget estimates can use pre-cutover daily observations."""

    initial = _finite(opening.value) if opening and opening.day == start - ONE_DAY else None
    prices = {v.day: _finite(v.value) for v in closes if start <= v.day <= end}
    final = prices.get(end)
    deposits, withdrawals = defaultdict(float), defaultdict(float)
    invalid_flow = False
    for flow in flows:
        if not start <= flow.day <= end or flow.flow_type not in ("contribution", "withdrawal"):
            continue
        amount = _finite(flow.amount)
        if amount is None or amount <= 0:
            invalid_flow = True
            continue
        target = deposits if flow.flow_type == "contribution" else withdrawals
        target[flow.day] += amount

    paid_in = None if invalid_flow else _checked_sum(deposits.values())
    paid_out = None if invalid_flow else _checked_sum(withdrawals.values())
    reasons = []
    if paid_in is None or paid_out is None:
        reasons.append("invalid_flow")
    if initial is None:
        reasons.append("missing_opening")
    if final is None:
        reasons.append("missing_current")

    amount = percent = None
    if not reasons:
        amount = _checked_sum((final, -initial, -paid_in, paid_out))
        if deposits or withdrawals:
            reasons.append("dated_flows")
        percent, reason = _linked_percent(start, end, initial, prices, deposits, withdrawals)
        if reason:
            reasons.append(reason)

    status = "estimated" if reasons else "available"
    return {
        "start_value": initial,
        "current_value": final,
        "contributions": paid_in,
        "withdrawals": paid_out,
        "amount": round(amount, 2) if amount is not None else None,
        "percent": percent,
        "status": "unavailable" if percent is None else status,
        "reasons": reasons,
    }


def _linked_percent(start, end, previous, prices, deposits, withdrawals):
    growth = 1.0
    invested = False
    gap = 0
    reason = None
    for offset in range((end - start).days + 1):
        day = start + offset * ONE_DAY
        close = prices.get(day)
        # Deposits require the previous close, and we never bridge over a flow.
        if gap and day in deposits:
            return None, "missing_flow_close"
        if close is None:
            if day in deposits or day in withdrawals:
                return None, "missing_flow_close"
            gap += 1
            reason = "daily_gap"
            if gap > MAX_BRIDGED_DAYS:
                return None, reason
            continue
        gap = 0
        if previous < 0 or close < 0:
            return None, "negative_valuation"

        capital = previous + deposits.get(day, 0.0)
        proceeds = close + withdrawals.get(day, 0.0)
        if not isfinite(capital) or not isfinite(proceeds):
            return None, "invalid_return"
        if capital > 0:
            invested = True
            growth *= proceeds / capital
        elif proceeds > 0:
            # A balance appeared with no opening capital or recorded funding.
            return None, "unexplained_balance"
        # Empty days after a full withdrawal have no return to compound.
        previous = close

    if not invested:
        return None, "no_invested_capital"
    percent = (growth - 1.0) * 100
    if not isfinite(percent):
        return None, "invalid_return"
    return percent, reason
