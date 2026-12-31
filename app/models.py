from sqlalchemy import Column, Integer, String, Float, DateTime, Date, Text, ForeignKey, UniqueConstraint, CheckConstraint, JSON, Boolean
from sqlalchemy.orm import relationship, backref

from datetime import datetime
import json
from app.database import Base

class User(Base):
    __tablename__ = 'users'

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    preferences = Column(JSON, default={})

    investments = relationship("Investment", back_populates="user")
    platform_cash = relationship("PlatformCash", back_populates="user")
    monthly_financial_records = relationship("MonthlyFinancialRecord", back_populates="user")
    income_data = relationship("IncomeData", back_populates="user")
    monthly_investments = relationship("MonthlyInvestment", back_populates="user")
    tracker_entries = relationship("TrackerEntry", back_populates="user")
    portfolio_cash_flows = relationship("PortfolioCashFlow", back_populates="user")
    goals = relationship("Goal", back_populates="user")
    net_worth_snapshots = relationship("NetWorthSnapshot", back_populates="user")
    daily_net_worth_snapshots = relationship("DailyNetWorthSnapshot", back_populates="user")

class Investment(Base):
    __tablename__ = 'investments'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    platform = Column(String(100), nullable=False)
    name = Column(String(200), nullable=False)
    symbol = Column(String(50))
    holdings = Column(Float, default=0.0)
    amount_spent = Column(Float, default=0.0)
    average_buy_price = Column(Float, default=0.0)
    current_price = Column(Float, default=0.0)
    last_updated = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", back_populates="investments")
    
    def to_dict(self):
        return {
            'id': self.id,
            'platform': self.platform,
            'name': self.name,
            'symbol': self.symbol,
            'holdings': self.holdings,
            'amount_spent': self.amount_spent,
            'average_buy_price': self.average_buy_price,
            'current_price': self.current_price,
            'last_updated': self.last_updated.isoformat() if self.last_updated else None,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }

class PlatformCash(Base):
    __tablename__ = 'platform_cash'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    platform = Column(String(100), nullable=False)
    cash_balance = Column(Float, default=0.0)
    last_updated = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", back_populates="platform_cash")
    
    __table_args__ = (UniqueConstraint('user_id', 'platform', name='unique_user_platform_cash'),)

    def to_dict(self):
        return {
            'platform': self.platform,
            'cash_balance': self.cash_balance,
            'last_updated': self.last_updated.isoformat() if self.last_updated else None
        }

class MonthlyFinancialRecord(Base):
    """
    Replaces "NetworthEntry". 
    Represents the closed books or summary for a specific month.
    """
    __tablename__ = 'monthly_financial_records'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    period_date = Column(Date, nullable=False) # First day of the month, e.g., 2024-01-01
    
    net_worth = Column(Float, default=0.0)
    total_income = Column(Float, default=0.0)
    total_expenses = Column(Float, default=0.0)
    total_invested = Column(Float, default=0.0)
    
    details = Column(JSON, default={}) # Flexible breakdown
    created_at = Column(DateTime, default=datetime.utcnow)
    
    user = relationship("User", back_populates="monthly_financial_records")

    # Unique constraint for period per user
    __table_args__ = (UniqueConstraint('user_id', 'period_date', name='unique_user_period_record'),)
    
    def to_dict(self):
        return {
            'id': self.id,
            'period_date': self.period_date.isoformat() if self.period_date else None,
            'net_worth': self.net_worth,
            'total_income': self.total_income,
            'total_expenses': self.total_expenses,
            'total_invested': self.total_invested,
            'details': self.details,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }

class IncomeData(Base):
    __tablename__ = 'income_data'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    year = Column(String(20), nullable=False)
    income = Column(Float, default=0.0)
    investment = Column(Float, default=0.0)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    user = relationship("User", back_populates="income_data")

    # Unique constraint for year per user
    __table_args__ = (UniqueConstraint('user_id', 'year', name='unique_user_year_income'),)
    
    def to_dict(self):
        return {
            'year': self.year,
            'income': self.income,
            'investment': self.investment,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }

class FinancePlan(Base):
    __tablename__ = "finance_plans"

    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    details = Column(JSON, nullable=False)


class PlannedPurchaseReceipt(Base):
    """Saved with the holding so a retry cannot record a second purchase."""
    __tablename__ = "planned_purchase_receipts"

    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    entry_key = Column(String(100), primary_key=True)
    purchase = Column(JSON, nullable=False)
    result = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class MonthlyPlan(Base):
    __tablename__ = "monthly_plans"

    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    month = Column(Date, primary_key=True)
    recurring = Column(Boolean, primary_key=True)
    details = Column(JSON, nullable=False)


class MonthlyInvestment(Base):
    __tablename__ = 'monthly_investments'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    year = Column(Integer, nullable=False)
    month = Column(Integer, nullable=False)  # 1-12
    month_name = Column(String(20), nullable=False)  # "January", "February", etc.
    income_received = Column(Float, default=0.0)
    amount_invested = Column(Float, default=0.0)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    user = relationship("User", back_populates="monthly_investments")

    # Unique constraint for year+month combination per user
    __table_args__ = (UniqueConstraint('user_id', 'year', 'month', name='unique_user_year_month_investment'),)
    
    def to_dict(self):
        return {
            'id': self.id,
            'year': self.year,
            'month': self.month,
            'month_name': self.month_name,
            'income_received': self.income_received,
            'amount_invested': self.amount_invested,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None
        }

class TrackerEntry(Base):
    """Dated income/investment entry used to build monthly and yearly totals."""
    __tablename__ = 'tracker_entries'

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False, index=True)
    entry_key = Column(String(100), nullable=False)
    income_amount = Column(Float, default=0.0, nullable=False)
    income_date = Column(Date, nullable=True, index=True)
    investment_amount = Column(Float, default=0.0, nullable=False)
    investment_date = Column(Date, nullable=True, index=True)
    destination_platform = Column(String(100), nullable=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    user = relationship("User", back_populates="tracker_entries")

    __table_args__ = (
        UniqueConstraint('user_id', 'entry_key', name='unique_user_tracker_entry_key'),
        CheckConstraint('income_amount >= 0', name='nonnegative_tracker_income_amount'),
        CheckConstraint('investment_amount >= 0', name='nonnegative_tracker_investment_amount'),
        CheckConstraint(
            'income_amount > 0 OR investment_amount > 0',
            name='tracker_entry_has_amount',
        ),
    )

    def to_dict(self):
        return {
            'id': self.id,
            'user_id': self.user_id,
            'entry_key': self.entry_key,
            'income_amount': self.income_amount,
            'income_date': self.income_date.isoformat() if self.income_date else None,
            'investment_amount': self.investment_amount,
            'investment_date': self.investment_date.isoformat() if self.investment_date else None,
            'destination_platform': self.destination_platform,
            'note': self.note,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }

class PortfolioCashFlow(Base):
    """External portfolio cash movements used for cash-flow-adjusted returns."""
    __tablename__ = 'portfolio_cash_flows'

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False, index=True)
    effective_date = Column(Date, nullable=False, index=True)
    amount = Column(Float, nullable=False)
    flow_type = Column(String(20), nullable=False, index=True)
    source_platform = Column(String(100), nullable=True)
    destination_platform = Column(String(100), nullable=True)
    previous_invested_total = Column(Float, nullable=True)
    new_invested_total = Column(Float, nullable=True)
    note = Column(Text, nullable=True)
    source = Column(String(100), nullable=True)
    event_key = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    user = relationship("User", back_populates="portfolio_cash_flows")

    __table_args__ = (
        UniqueConstraint('user_id', 'event_key', name='unique_user_portfolio_cash_flow_event'),
        CheckConstraint('amount > 0', name='positive_portfolio_cash_flow_amount'),
        CheckConstraint(
            "flow_type IN ('contribution', 'withdrawal', 'transfer', 'correction', 'baseline')",
            name='valid_portfolio_cash_flow_type',
        ),
    )

    def to_dict(self):
        return {
            'id': self.id,
            'user_id': self.user_id,
            'effective_date': self.effective_date.isoformat() if self.effective_date else None,
            'amount': self.amount,
            'flow_type': self.flow_type,
            'source_platform': self.source_platform,
            'destination_platform': self.destination_platform,
            'previous_invested_total': self.previous_invested_total,
            'new_invested_total': self.new_invested_total,
            'note': self.note,
            'source': self.source,
            'event_key': self.event_key,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }

class Goal(Base):
    __tablename__ = 'goals'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    title = Column(String(200), nullable=False)
    description = Column(Text)
    target_amount = Column(Float, nullable=False)
    target_date = Column(Date, nullable=False)
    status = Column(String(20), default='active')  # active, completed, paused
    is_primary = Column(Boolean, default=False)
    completed_date = Column(Date, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = relationship("User", back_populates="goals")
    
    def to_dict(self):
        return {
            'id': self.id,
            'title': self.title,
            'description': self.description,
            'target_amount': self.target_amount,
            'target_date': self.target_date.isoformat() if self.target_date else None,
            'status': self.status,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None
        }

class NetWorthSnapshot(Base):
    """
    Replaces "HistoricalNetWorth" and "DailyHistoricalNetWorth".
    Stores point-in-time snapshots of total net worth and asset breakdown.
    """
    __tablename__ = 'net_worth_snapshots'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    timestamp = Column(DateTime, nullable=False, index=True)
    total_amount = Column(Float, nullable=False)
    assets_breakdown = Column(JSON, nullable=False, default={}) # {"Vanguard": 1000, "Cash": 500}
    currency = Column(String(3), default='GBP')
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", back_populates="net_worth_snapshots")
    
    def to_dict(self):
        return {
            'id': self.id,
            'timestamp': self.timestamp.isoformat() if self.timestamp else None,
            'total_amount': self.total_amount,
            'assets_breakdown': self.assets_breakdown,
            'currency': self.currency,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }

class DailyNetWorthSnapshot(Base):
    """
    Stores one net worth record per day per user.
    Populated by the scheduler, used for YTD/6M/1Y/MAX charts.
    Provides daily-resolution data for detailed, squiggly chart lines.
    """
    __tablename__ = 'daily_net_worth_snapshots'
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    snapshot_date = Column(Date, nullable=False, index=True)
    total_amount = Column(Float, nullable=False)
    assets_breakdown = Column(JSON, nullable=False, default={})
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", back_populates="daily_net_worth_snapshots")
    
    __table_args__ = (UniqueConstraint('user_id', 'snapshot_date', name='unique_user_daily_snapshot'),)
    
    def to_dict(self):
        return {
            'id': self.id,
            'snapshot_date': self.snapshot_date.isoformat() if self.snapshot_date else None,
            'total_amount': self.total_amount,
            'assets_breakdown': self.assets_breakdown,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }

class CryptoWallet(Base):
    __tablename__ = 'crypto_wallets'
    
    id = Column(Integer, primary_key=True)
    investment_id = Column(Integer, ForeignKey('investments.id'), nullable=False)
    xpub = Column(String(500), nullable=False)
    address_type = Column(String(20), default='bech32') # bech32, legacy, p2sh
    status = Column(String(20), default='active') # active, syncing, error
    last_synced_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationship to Investment
    # Relationship to Investment
    investment = relationship("Investment", backref=backref("crypto_wallet", cascade="all, delete-orphan", uselist=True))
    
    def to_dict(self):
        return {
            'id': self.id,
            'investment_id': self.investment_id,
            'xpub': self.xpub,
            'address_type': self.address_type,
            'status': self.status,
            'last_synced_at': self.last_synced_at.isoformat() if self.last_synced_at else None,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }

class CryptoBalanceSnapshot(Base):
    __tablename__ = 'crypto_balance_snapshots'
    
    id = Column(Integer, primary_key=True)
    wallet_id = Column(Integer, ForeignKey('crypto_wallets.id'), nullable=False)
    timestamp = Column(DateTime, default=datetime.utcnow)
    balance = Column(Float, nullable=False) # In cryptocurrency units (e.g. BTC)
    currency = Column(String(10), default='BTC')
    
    wallet = relationship("CryptoWallet", backref=backref("snapshots", cascade="all, delete-orphan", uselist=True))

    def to_dict(self):
        return {
            'id': self.id,
            'wallet_id': self.wallet_id,
            'timestamp': self.timestamp.isoformat() if self.timestamp else None,
            'balance': self.balance,
            'currency': self.currency
        }
