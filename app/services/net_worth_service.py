from sqlalchemy.orm import Session
from app.models import (
    MonthlyFinancialRecord,
    NetWorthSnapshot,
    DailyNetWorthSnapshot,
    PortfolioCashFlow,
    IncomeData,
    PlatformCash,
)
from app.services.holdings_service import HoldingsService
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
        self.holdings_service = HoldingsService(db, user_id)

    def calculate_platform_totals(self) -> Dict[str, float]:
        """Calculate total value for each platform - SINGLE SOURCE OF TRUTH"""
        investments_data = self.holdings_service.get_investments_by_platform()
        
        cash = dict(self.db.query(PlatformCash.platform, PlatformCash.cash_balance).filter(
            PlatformCash.user_id == self.user_id
        ).all())
        platform_totals = {}
        
        for platform, investments in investments_data.items():
            if platform.endswith('_cash'):
                continue  # Skip cash keys
                
            platform_total = 0.0
            
            # Calculate investment values (skip for Cash platform since it has no investments)
            if platform != 'Cash':
                platform_total = sum(
                    (inv.get('holdings', 0) or 0) * (inv.get('current_price', 0) or 0)
                    for inv in investments
                )
            
            # Add cash balance for this platform
            platform_total += cash.get(platform) or 0.0
            
            # A known zero after the last withdrawal is different from no data.
            if platform_total != 0 or platform in cash or investments:
                platform_totals[platform] = platform_total
        
        return platform_totals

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

    def _get_period_start_portfolio_value(self, period_start: date) -> float:
        """Resolve a deterministic period baseline from permanent records first."""
        monthly_record = self.db.query(MonthlyFinancialRecord).filter(
            MonthlyFinancialRecord.user_id == self.user_id,
            MonthlyFinancialRecord.period_date == period_start,
        ).first()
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

    def _sum_performance_flows(self, flow_type: str, start: date, end: date) -> float:
        events = self.db.query(PortfolioCashFlow).filter(
            PortfolioCashFlow.user_id == self.user_id,
            PortfolioCashFlow.flow_type == flow_type,
            PortfolioCashFlow.effective_date >= start,
            PortfolioCashFlow.effective_date <= end,
        ).all()
        return sum(float(event.amount or 0.0) for event in events)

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
        today = today or reporting_day()
        month_start = date(today.year, today.month, 1)
        year_start = date(today.year, 1, 1)
        totals = platform_totals if platform_totals is not None else self.calculate_platform_totals()
        if today >= FORWARD_START:
            return self._daily_performance(today, year_start, month_start, totals)

        # Preserve the pre-cutover calculation for legacy annual totals.
        current_value = self._portfolio_value_from_breakdown(totals)

        month_contributions = self._sum_performance_flows(
            'contribution', month_start, today
        )
        month_withdrawals = self._sum_performance_flows(
            'withdrawal', month_start, today
        )

        annual_income = self.db.query(IncomeData).filter(
            IncomeData.user_id == self.user_id,
            IncomeData.year == str(today.year),
        ).first()
        year_contributions = float(annual_income.investment or 0.0) if annual_income else 0.0
        year_withdrawals = self._sum_performance_flows(
            'withdrawal', year_start, today
        )

        legacy = {
            "month": self._performance_period(
                self._get_period_start_portfolio_value(month_start),
                current_value,
                month_contributions,
                month_withdrawals,
            ),
            "year": self._performance_period(
                self._get_period_start_portfolio_value(year_start),
                current_value,
                year_contributions,
                year_withdrawals,
            ),
        }

        for result in legacy.values():
            result.update(status="estimated", reasons=["legacy_annual_totals"])
        return legacy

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

    def _daily_performance(self, today, year_start, month_start, totals):
        rows = self.db.query(DailyNetWorthSnapshot).filter(
            DailyNetWorthSnapshot.user_id == self.user_id,
            DailyNetWorthSnapshot.snapshot_date >= year_start - ONE_DAY,
            DailyNetWorthSnapshot.snapshot_date < today,
        ).all()
        closes = {row.snapshot_date: Valuation(row.snapshot_date, self._close_value(row))
                  for row in rows}
        closes[today] = Valuation(today, portfolio_value(totals))
        events = self.db.query(
            PortfolioCashFlow.effective_date, PortfolioCashFlow.amount, PortfolioCashFlow.flow_type,
        ).filter(
            PortfolioCashFlow.user_id == self.user_id,
            PortfolioCashFlow.effective_date.between(year_start, today),
            PortfolioCashFlow.flow_type.in_(("contribution", "withdrawal")),
        ).all()
        flows = [CashFlow(*event) for event in events]

        return {
            key: calculate_period_return(
                start, today, closes.get(start - timedelta(days=1)), closes.values(), flows,
            )
            for key, start in (("month", month_start), ("year", year_start))
        }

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
                    records.append(MonthlyFinancialRecord(
                        user_id=self.user_id, period_date=row.snapshot_date + ONE_DAY,
                        net_worth=row.total_amount, details=row.assets_breakdown,
                    ))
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

    def get_dashboard_summary(self) -> Dict[str, Any]:
        """
        Get summary for the home page:
        - Total Net Worth
        - This Month Change (vs start of month)
        - This Year Change (vs start of year)
        - Platform Breakdown with Monthly Change
        """
        current_date = reporting_day()
        current_month_start = date(current_date.year, current_date.month, 1)
        current_year_start = date(current_date.year, 1, 1)
        
        # 1. Current Net Worth & Platform Totals
        platform_totals = self.calculate_platform_totals()
        total_networth = sum(platform_totals.values())
        
        month_start_record = self.monthly_opening(current_month_start)
        year_start_record = (month_start_record if current_year_start == current_month_start
                             else self.monthly_opening(current_year_start))

        # 3. Calculate Month Change
        month_change_amount = 0.0
        # A known zero opening supports a pound change but has no growth rate.
        month_change_percent = None if current_date >= FORWARD_START else 0.0
        month_start_platform_data = {}
        
        if month_start_record:
            month_start_total = month_start_record.net_worth
            month_start_platform_data = month_start_record.details or {}
            month_change_amount = total_networth - month_start_total
            if month_start_total > 0:
                month_change_percent = (month_change_amount / month_start_total) * 100
        
        # 4. Calculate Year Change
        year_change_amount = 0.0
        year_change_percent = None if current_date >= FORWARD_START else 0.0
        
        if year_start_record:
            year_start_total = year_start_record.net_worth
            year_change_amount = total_networth - year_start_total
            if year_start_total > 0:
                year_change_percent = (year_change_amount / year_start_total) * 100
                
        # 5. Calculate Platform Monthly Changes
        platforms_summary = []
        for platform, value in platform_totals.items():
            prev_value = month_start_platform_data.get(platform, 0.0)
            change = value - prev_value if month_start_record else 0.0
            percent = (change / prev_value * 100) if prev_value > 0 else (
                None if current_date >= FORWARD_START else 0.0
            )
            
            platforms_summary.append({
                "platform": platform,
                "value": value,
                "month_change_amount": change,
                "month_change_percent": percent
            })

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
            "portfolio_performance": self.get_portfolio_performance(platform_totals, current_date),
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
