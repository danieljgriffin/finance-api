from sqlalchemy import literal, select
from sqlalchemy.orm import Session
from app.models import (
    MonthlyFinancialRecord,
    NetWorthSnapshot,
    DailyNetWorthSnapshot,
    PortfolioCashFlow,
    IncomeData,
    Investment,
    PlatformCash,
)
from app.utils.portfolio import is_standalone_cash_platform
from datetime import datetime, timedelta, date
from typing import Dict, Any, List, Optional
from app.services.portfolio_returns import (
    FORWARD_START, ONE_DAY, CashFlow, Valuation, calculate_period_return,
    closing_portfolio_value, portfolio_value,
)
from app.utils.reporting import reporting_day, utc_start


class NetWorthService:
    def __init__(self, db: Session, user_id: int):
        self.db = db
        self.user_id = user_id

    def calculate_platform_totals(self) -> Dict[str, float]:
        """Read holdings and cash from one statement-level database snapshot.

        UNION ALL avoids multiplying cash by the holding count and includes
        accounts with only cash. Keep the existing per-position GBP arithmetic.
        """
        rows = select(
            Investment.platform, literal(False), Investment.holdings, Investment.current_price,
        ).where(Investment.user_id == self.user_id).union_all(select(
            PlatformCash.platform, literal(True), PlatformCash.cash_balance, literal(1.0),
        ).where(PlatformCash.user_id == self.user_id))
        totals = {}
        cash = {}
        for name, is_cash, quantity, price in self.db.execute(rows):
            if name.endswith('_cash'):
                continue
            totals.setdefault(name, 0.0)
            if is_cash:
                cash[name] = quantity or 0.0
            elif name != 'Cash':
                totals[name] += (quantity or 0.0) * (price or 0.0)
        return {name: value + cash.get(name, 0.0) for name, value in totals.items()}

    def calculate_current_net_worth(self) -> float:
        """Calculate current net worth by summing all platform totals"""
        platform_totals = self.calculate_platform_totals()
        return sum(platform_totals.values())

    @staticmethod
    def _portfolio_value_from_breakdown(
        breakdown: Optional[Dict[str, Any]],
        fallback_total: float = 0.0,
    ) -> float:
        if not isinstance(breakdown, dict) or not breakdown:
            return float(fallback_total or 0.0)

        total = 0.0
        for platform, value in breakdown.items():
            if is_standalone_cash_platform(str(platform)):
                continue
            try:
                total += float(value or 0.0)
            except (TypeError, ValueError):
                continue
        return total

    def _legacy_start_value(self, period_start: date, monthly_record: Optional[MonthlyFinancialRecord]) -> float:
        """Only legacy returns may fall back to a nearby snapshot."""
        if monthly_record:
            return self._portfolio_value_from_breakdown(
                monthly_record.details,
                monthly_record.net_worth,
            )

        daily_record = self.db.query(DailyNetWorthSnapshot).filter(
            DailyNetWorthSnapshot.user_id == self.user_id,
            DailyNetWorthSnapshot.snapshot_date <= period_start,
        ).order_by(DailyNetWorthSnapshot.snapshot_date.desc()).first()
        if daily_record:
            return self._portfolio_value_from_breakdown(
                daily_record.assets_breakdown,
                daily_record.total_amount,
            )
        return 0.0

    def _period_flows(self, start: date, end: date) -> List[CashFlow]:
        events = self.db.query(
            PortfolioCashFlow.effective_date, PortfolioCashFlow.amount, PortfolioCashFlow.flow_type,
        ).filter(
            PortfolioCashFlow.user_id == self.user_id,
            PortfolioCashFlow.effective_date.between(start, end),
            PortfolioCashFlow.flow_type.in_(("contribution", "withdrawal")),
        )
        return [CashFlow(*event) for event in events]

    @staticmethod
    def _performance_period(
        start_value: float,
        current_value: float,
        contributions: float,
        withdrawals: float,
    ) -> Dict[str, float]:
        gain = current_value - start_value - contributions + withdrawals
        denominator = start_value + contributions - withdrawals
        percent = (gain / denominator * 100) if denominator > 0 else 0.0
        return {
            "amount": gain,
            "percent": percent,
            "contributions": contributions,
            "withdrawals": withdrawals,
            "start_value": start_value,
            "current_value": current_value,
        }

    def get_portfolio_performance(
        self,
        platform_totals: Optional[Dict[str, float]] = None,
        today: Optional[date] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Use dated activity for both periods from the UK 2027 cutover."""
        totals = platform_totals if platform_totals is not None else self.calculate_platform_totals()
        _, performance = self._period_reports(today or reporting_day(), totals)
        return performance

    def _period_reports(self, today, totals):
        """Share the same opening rows for account changes and portfolio returns."""
        starts = {"month": today.replace(day=1), "year": today.replace(month=1, day=1)}
        flows = self._period_flows(starts["year"], today)
        if today >= FORWARD_START:
            return self._daily_performance(today, starts, totals, flows)

        # Legacy account openings are saved monthly records. Keep the old
        # annual investment rollup and the fallback only for investment return.
        rows = self.db.query(MonthlyFinancialRecord).filter(
            MonthlyFinancialRecord.user_id == self.user_id,
            MonthlyFinancialRecord.period_date.in_(tuple(starts.values())),
        )
        records = {row.period_date: row for row in rows}
        openings = {key: records.get(day) for key, day in starts.items()}
        annual_income = self.db.query(IncomeData).filter(
            IncomeData.user_id == self.user_id, IncomeData.year == str(today.year),
        ).first()
        current_value = self._portfolio_value_from_breakdown(totals)
        performance = {}
        for key, start in starts.items():
            if key == "year":
                contributions = float(annual_income.investment or 0.0) if annual_income else 0.0
            else:
                contributions = sum(
                    flow.amount for flow in flows if flow.flow_type == "contribution" and flow.day >= start
                )
            withdrawals = sum(
                flow.amount for flow in flows if flow.flow_type == "withdrawal" and flow.day >= start
            )
            result = self._performance_period(
                self._legacy_start_value(start, openings[key]), current_value, contributions, withdrawals,
            )
            result.update(status="estimated", reasons=["legacy_annual_totals"])
            performance[key] = result
        return openings, performance

    @staticmethod
    def _close_value(row: DailyNetWorthSnapshot) -> Optional[float]:
        return closing_portfolio_value(
            row.snapshot_date, row.created_at, row.total_amount, row.assets_breakdown,
        )

    def last_daily_close(self, today: date) -> Optional[date]:
        """Scheduler health must not report a rejected opening as a good close."""
        rows = self.db.query(DailyNetWorthSnapshot).filter(
            DailyNetWorthSnapshot.user_id == self.user_id,
            DailyNetWorthSnapshot.snapshot_date < today,
        ).order_by(DailyNetWorthSnapshot.snapshot_date.desc()).yield_per(31)
        for row in rows:
            if row.snapshot_date < FORWARD_START - ONE_DAY or self._close_value(row) is not None:
                return row.snapshot_date
        return None

    def _opening_from_close(self, row: DailyNetWorthSnapshot) -> MonthlyFinancialRecord:
        """Project an already validated daily close, without writing anything."""
        return MonthlyFinancialRecord(
            user_id=self.user_id, period_date=row.snapshot_date + ONE_DAY,
            net_worth=row.total_amount, details=row.assets_breakdown,
        )

    def _daily_performance(self, today, starts, totals, flows):
        rows = self.db.query(DailyNetWorthSnapshot).filter(
            DailyNetWorthSnapshot.user_id == self.user_id,
            DailyNetWorthSnapshot.snapshot_date >= starts["year"] - ONE_DAY,
            DailyNetWorthSnapshot.snapshot_date < today,
        )
        closes = {}
        by_date = {}
        for row in rows:
            day = row.snapshot_date
            value = self._close_value(row)
            closes[day] = Valuation(day, value)
            if value is not None and day + ONE_DAY in starts.values():
                by_date[day + ONE_DAY] = self._opening_from_close(row)
        openings = {key: by_date.get(day) for key, day in starts.items()}
        closes[today] = Valuation(today, portfolio_value(totals))
        performance = {
            key: calculate_period_return(
                start, today, closes.get(start - ONE_DAY), closes.values(), flows,
            )
            for key, start in starts.items()
        }
        return openings, performance

    def _monthly_records(
        self, start: date = date.min, end: Optional[date] = None,
    ) -> List[MonthlyFinancialRecord]:
        """Chronological openings, without side effects on a read.

        Through 2026 the tracker table is authoritative. From January 2027 a
        saved first-of-month row is just a cache. Project from the same prior
        UK close as Return, even before the scheduler runs or after importing
        a legacy first-visit row. Missing or invalid closes stay missing.
        """
        end = end or reporting_day()
        records = []
        if start < FORWARD_START:
            records = self.db.query(MonthlyFinancialRecord).filter(
                MonthlyFinancialRecord.user_id == self.user_id,
                MonthlyFinancialRecord.period_date.between(start, min(end, FORWARD_START - ONE_DAY)),
            ).order_by(MonthlyFinancialRecord.period_date.asc()).all()
        # Fetch just the relevant month-ends in one query, not all daily history.
        day = max(start, FORWARD_START).replace(day=1)
        month_ends = []
        while day <= end:
            if day >= start:
                month_ends.append(day - ONE_DAY)
            day = (day + timedelta(days=32)).replace(day=1)
        if month_ends:
            rows = self.db.query(DailyNetWorthSnapshot).filter(
                DailyNetWorthSnapshot.user_id == self.user_id,
                DailyNetWorthSnapshot.snapshot_date.in_(month_ends),
            ).order_by(DailyNetWorthSnapshot.snapshot_date.asc()).all()
            for row in rows:
                if self._close_value(row) is not None:
                    records.append(self._opening_from_close(row))
        return records

    def _monthly_history(self, start: date = date.min, end: Optional[date] = None) -> List[Dict[str, Any]]:
        return [{
            "date": row.period_date.isoformat(),
            "value": row.net_worth,
            "platform_breakdown": row.details,
        } for row in self._monthly_records(start, end)]

    def get_networth_history(self, year: Optional[int] = None, months: Optional[int] = None) -> List[Dict[str, Any]]:
        """Get networth data history."""
        if year:
            return self._monthly_history(date(year, 1, 1), min(date(year, 12, 31), reporting_day()))

        # If recent months requested (e.g. for chart daily view)
        if months:
            start_date = datetime.utcnow() - timedelta(days=months*30)
            snapshots = self.db.query(NetWorthSnapshot).filter(
                NetWorthSnapshot.user_id == self.user_id,
                NetWorthSnapshot.timestamp >= start_date
            ).order_by(NetWorthSnapshot.timestamp.asc()).all()
            
            # If no detailed snapshots, fallback to monthly records
            if not snapshots:
                return self._monthly_history(start_date.date())

            return [{
                "date": s.timestamp.isoformat(),
                "value": s.total_amount,
                "platform_breakdown": s.assets_breakdown
            } for s in snapshots]

        return self._monthly_history()

    def monthly_opening(self, start: date) -> Optional[MonthlyFinancialRecord]:
        records = self._monthly_records(start, start)
        return records[0] if records else None

    def save_monthly_opening(self, today: date) -> Optional[MonthlyFinancialRecord]:
        """Called by the scheduler. Existing and legacy records are immutable."""
        opening = self.monthly_opening(today.replace(day=1))
        if opening is not None and opening.id is None and not self.db.query(
            MonthlyFinancialRecord.id
        ).filter_by(user_id=self.user_id, period_date=opening.period_date).first():
            self.db.add(opening)
            self.db.flush()
        return opening

    @staticmethod
    def _account_change(opening, platform, current):
        if not opening or not isinstance(opening.details, dict) or not opening.details:
            return None, None
        details = opening.details
        if platform not in details and is_standalone_cash_platform(platform):
            # Some legacy rows recorded the standalone Cash label in a different case.
            prior = next((v for k, v in details.items() if is_standalone_cash_platform(k)), 0.0)
        else:
            prior = details.get(platform, 0.0)
        if not isinstance(prior, (int, float)) or isinstance(prior, bool):
            return None, None
        amount = current - prior
        return amount, (amount / prior * 100 if prior > 0 else None)

    def get_dashboard_summary(self) -> Dict[str, Any]:
        """
        Get summary for the home page:
        - Total Net Worth
        - This Month Change (vs start of month)
        - This Year Change (vs start of year)
        - Platform breakdown with monthly and annual balance changes
        """
        current_date = reporting_day()
        
        # Current net worth and platform totals
        platform_totals = self.calculate_platform_totals()
        total_networth = sum(platform_totals.values())
        
        openings, performance = self._period_reports(current_date, platform_totals)
        month_start_record = openings["month"]
        year_start_record = openings["year"]

        # Month change
        month_change_amount = 0.0
        # A known zero opening supports a pound change but has no growth rate.
        month_change_percent = None if current_date >= FORWARD_START else 0.0
        
        if month_start_record:
            month_start_total = month_start_record.net_worth
            month_change_amount = total_networth - month_start_total
            if month_start_total > 0:
                month_change_percent = (month_change_amount / month_start_total) * 100
        
        # Year change
        year_change_amount = 0.0
        year_change_percent = None if current_date >= FORWARD_START else 0.0
        
        if year_start_record:
            year_start_total = year_start_record.net_worth
            year_change_amount = total_networth - year_start_total
            if year_start_total > 0:
                year_change_percent = (year_change_amount / year_start_total) * 100
                
        # Account balance changes include cash flows. A newly opened account
        # has a pound change but cannot have a rate against a zero baseline.
        platforms_summary = []
        for platform, value in platform_totals.items():
            account = {"platform": platform, "value": value}
            for key, opening in openings.items():
                amount, rate = self._account_change(opening, platform, value)
                if key == "month":  # Preserve the existing monthly API defaults.
                    if amount is None:
                        amount = 0.0
                    if rate is None and current_date < FORWARD_START:
                        rate = 0.0
                account[f"{key}_change_amount"] = amount
                account[f"{key}_change_percent"] = rate
            platforms_summary.append(account)

        platforms_summary.sort(key=lambda item: (
            is_standalone_cash_platform(item["platform"]),
            -item["value"],
            item["platform"].casefold(),
        ))
            
        return {
            "total_networth": total_networth,
            "month_change": {
                "amount": month_change_amount,
                "percent": month_change_percent
            },
            "year_change": {
                "amount": year_change_amount,
                "percent": year_change_percent
            },
            "platform_breakdown": platform_totals,
            "platforms": platforms_summary,
            "month_change_available": month_start_record is not None,
            "year_change_available": year_start_record is not None,
            "portfolio_performance": performance,
        }

    def get_monthly_tracker_data(self) -> List[Dict[str, Any]]:
        """
        Get data for the Month/Year tracker page.
        Returns list of monthly snapshots with MoM differences.
        Legacy records are never created or rewritten by a read.
        """
        records = self._monthly_records()
        records.reverse()

        result = []
        for i, record in enumerate(records):
            # Calculate difference from previous month (next item in list since desc sort)
            prev_record = records[i+1] if i + 1 < len(records) else None
            
            # A missing comparison is different from a genuine flat month.
            forward = record.period_date >= FORWARD_START
            diff_amount = None if forward else 0.0
            diff_percent = None if forward else 0.0
            
            if (prev_record and record.period_date >= FORWARD_START
                    and prev_record.period_date != (record.period_date - timedelta(days=1)).replace(day=1)):
                prev_record = None
            if prev_record and (forward or prev_record.net_worth > 0):
                diff_amount = record.net_worth - prev_record.net_worth
                if prev_record.net_worth > 0:
                    diff_percent = (diff_amount / prev_record.net_worth) * 100
            
            # Legacy format support for frontend: year, month string
            # We can convert date back to legacy format "Jan", "Feb" etc
            # Frontend matches "1st Jan", "1st Feb" etc.
            month_name = f"1st {record.period_date.strftime('%b')}"
            
            result.append({
                "year": record.period_date.year,
                "month": month_name,
                "total_networth": record.net_worth,
                "platform_breakdown": record.details,
                "mom_change_amount": diff_amount,
                "mom_change_percent": diff_percent
            })
            
        return result

    def save_intraday_snapshot(self):
        """Save a high-frequency snapshot of the current net worth"""
        platform_totals = self.calculate_platform_totals()
        total_networth = sum(platform_totals.values())
        
        snapshot = NetWorthSnapshot(
            user_id=self.user_id,
            timestamp=datetime.utcnow(),
            total_amount=total_networth,
            assets_breakdown=platform_totals
        )
        self.db.add(snapshot)
        self.db.commit()
        return snapshot

    def get_graph_data(self, period: str) -> List[Dict[str, Any]]:
        """
        Get graph data based on period.
        Tiered Strategy:
        - 24H, 1W: NetWorthSnapshot (High frequency)
        - 1M, 3M, YTD: NetWorthSnapshot (High frequency, sampled daily)
        - 6M, 1Y, MAX: MonthlyFinancialRecord (Low frequency)
        """
        period = period.upper() if period else '1Y'
        now = datetime.utcnow()
        
        # --- High Frequency / Intraday DB Source ---
        if period in ['24H', '1W', '1M', '3M']:
            hours_lookback = 24
            if period == '1W': hours_lookback = 168
            elif period == '1M': hours_lookback = 720
            elif period == '3M': hours_lookback = 2160
            start_time = now - timedelta(hours=hours_lookback)
            
            snapshots = self.db.query(NetWorthSnapshot).filter(
                NetWorthSnapshot.user_id == self.user_id,
                NetWorthSnapshot.timestamp >= start_time
            ).order_by(NetWorthSnapshot.timestamp.asc()).all()
            
            data = [{
                "date": s.timestamp.isoformat(),
                "value": s.total_amount,
                "platform_breakdown": s.assets_breakdown
            } for s in snapshots]
            
            # Sampling for longer periods to prevent sending too much data
            if period == '1W' and len(data) > 40:
                data = self._sample_data(data, timedelta(hours=6))
            elif period in ['1M', '3M'] and len(data) > 60:
                data = self._sample_data(data, timedelta(days=1))
                
            return data

        # --- YTD: Daily resolution from DailyNetWorthSnapshot ---
        if period == 'YTD':
            today = reporting_day()
            start_date = today.replace(month=1, day=1)
            
            daily_records = self.db.query(DailyNetWorthSnapshot).filter(
                DailyNetWorthSnapshot.user_id == self.user_id,
                DailyNetWorthSnapshot.snapshot_date.between(start_date, today),
            ).order_by(DailyNetWorthSnapshot.snapshot_date.asc()).all()
            
            points = [{
                "date": r.snapshot_date.isoformat(),
                "value": r.total_amount,
                "platform_breakdown": r.assets_breakdown
            } for r in daily_records if today < FORWARD_START or self._close_value(r) is not None]
            # Today's latest real observation stays visible before the close window.
            if not points or points[-1]["date"] != today.isoformat():
                latest = self.db.query(NetWorthSnapshot).filter(
                    NetWorthSnapshot.user_id == self.user_id,
                    NetWorthSnapshot.timestamp >= utc_start(today),
                    NetWorthSnapshot.timestamp < utc_start(today + timedelta(days=1)),
                ).order_by(NetWorthSnapshot.timestamp.desc()).first()
                if latest:
                    points.append({"date": today.isoformat(), "value": latest.total_amount,
                                   "platform_breakdown": latest.assets_breakdown})
            if points or today >= FORWARD_START:
                return points
        
        # --- Monthly Resolution for 6M, 1Y, MAX ---
        if period == '6M':
            start_date = (now - timedelta(days=180)).date()
        elif period == 'MAX':
            start_date = (now - timedelta(days=1200 * 30)).date()
        else:
            # Default 1Y (also fallback for YTD if no daily data)
            start_date = (now - timedelta(days=365)).date()
        
        return self._monthly_history(start_date)

    def _sample_data(self, data: List[Dict], interval: timedelta) -> List[Dict]:
        """Helper to sample time series data"""
        if not data: return []
        
        sampled = []
        last_time = None
        
        for point in data:
            pt_time = datetime.fromisoformat(point['date'])
            if last_time is None or (pt_time - last_time) >= interval:
                sampled.append(point)
                last_time = pt_time
                
        # Always include latest point
        if data[-1] not in sampled:
            sampled.append(data[-1])
            
        return sampled
