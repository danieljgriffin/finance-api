from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified
from app.models import Investment, PlatformCash, User
from app.schemas import InvestmentCreate
from app.utils.portfolio import is_standalone_cash_platform
from datetime import datetime
from math import isfinite
from typing import List, Dict, Optional, Any
import asyncio

class HoldingsService:
    TRADING212_PLATFORMS = {
        'isa': 'Trading212 ISA',
        'gia': 'Trading212 GIA',
    }

    def __init__(self, db: Session, user_id: int):
        self.db = db
        self.user_id = user_id

    def get_investments_by_platform(self) -> Dict[str, List[Dict]]:
        """Get all investments organized by platform"""
        investments = self.db.query(Investment).filter(Investment.user_id == self.user_id).all()
        data = {}
        
        # Initialize with empty lists for all platforms (could be dynamic or config based)
        default_platforms = [
            'Degiro', 'Trading212 ISA', 'EQ (GSK shares)',
            'InvestEngine ISA', 'Crypto', 'HL Stocks & Shares LISA', 'Cash'
        ]
        
        # Add platforms that exist in PlatformCash (e.g. "Other") but have no investments yet
        cash_platforms = self.db.query(PlatformCash.platform).filter(
            PlatformCash.user_id == self.user_id
        ).distinct().all()
        
        # cash_platforms is list of tuples [('Other',), ('Degiro',)]
        dynamic_platforms = [p[0] for p in cash_platforms]
        
        # Merge all known platforms
        all_platforms = set(default_platforms) | set(dynamic_platforms)
        
        for platform in all_platforms:
            data[platform] = []
        
        # Group investments by platform
        for investment in investments:
            if investment.platform not in data:
                data[investment.platform] = []
            data[investment.platform].append(investment.to_dict())
        
        return data

    def get_portfolio_summary(self) -> Dict[str, Any]:
        """Get full portfolio summary with calculated totals"""
        # 1. Fetch Data
        investments_map = self.get_investments_by_platform()
        colors = self.get_platform_colors()
        
        # 2. Results Containers
        platform_summaries = []
        
        global_value = 0.0
        global_invested = 0.0 # Cost of investments only
        global_pl = 0.0
        
        # 3. Process Each Platform
        for platform_name, investments_data in investments_map.items():
            # Convert dicts back to objects or use as is? 
            # get_investments_by_platform returns list of dicts from .to_dict()
            # But schemas expects models or dicts. Let's use the dicts.
            
            # Fetch Cash
            cash = self.get_platform_cash(platform_name)
            
            # Investments Calcs
            plat_invested = 0.0
            plat_current_inv_val = 0.0
            
            for inv in investments_data:
                # Calculate P/L for investment if not present
                # Dict from SQLAlchemy defaults usually just has columns
                cost = inv.get('amount_spent', 0)
                # Fallback cost
                if cost == 0 and inv.get('holdings', 0) > 0:
                     cost = inv.get('holdings') * inv.get('average_buy_price')
                
                val = inv.get('holdings', 0) * inv.get('current_price', 0)
                
                plat_invested += cost
                plat_current_inv_val += val
                
            # Platform Totals
            plat_total_value = plat_current_inv_val + cash
            
            # Uninvested cash contributes to account value only.
            plat_pl = plat_current_inv_val - plat_invested
            
            plat_pl_percent = (plat_pl / plat_invested * 100) if plat_invested != 0 else 0
            
            # Sort investments by Value Descending (User Request)
            investments_data.sort(key=lambda x: (x.get('holdings', 0) * x.get('current_price', 0)), reverse=True)
            
            summary = {
                "name": platform_name,
                "total_value": plat_total_value,
                "total_invested": plat_invested,
                "total_pl": plat_pl,
                "total_pl_percent": plat_pl_percent,
                "cash_balance": cash,
                "investments": investments_data,
                "color": colors.get(platform_name, "#808080")
            }
            
            platform_summaries.append(summary)
            
            # Global Accumulation
            global_value += plat_total_value
            global_invested += plat_invested
            global_pl += plat_pl
            
        # 4. Global percentage uses the same cost basis as each platform.
        global_pl_percent = (global_pl / global_invested * 100) if global_invested != 0 else 0
        
        # 5. Sort by value descending, except standalone Cash is always last.
        platform_summaries.sort(key=lambda item: (
            is_standalone_cash_platform(item['name']),
            -item['total_value'],
            item['name'].casefold(),
        ))
        
        return {
            "total_value": global_value,
            "total_invested": global_invested,
            "total_pl": global_pl,
            "total_pl_percent": global_pl_percent,
            "platforms": platform_summaries
        }

    def get_platform_cash(self, platform: str) -> float:
        """Get cash balance for a platform"""
        cash_entry = self.db.query(PlatformCash).filter(
            PlatformCash.user_id == self.user_id,
            PlatformCash.platform == platform
        ).first()
        return cash_entry.cash_balance if cash_entry else 0.0

    def update_platform_cash(self, platform: str, amount: float):
        """Update cash balance for a platform"""
        cash_entry = self.db.query(PlatformCash).filter(
            PlatformCash.user_id == self.user_id,
            PlatformCash.platform == platform
        ).first()
        
        if cash_entry:
            cash_entry.cash_balance = amount
            cash_entry.last_updated = datetime.utcnow()
        else:
            cash_entry = PlatformCash(
                user_id=self.user_id,
                platform=platform, 
                cash_balance=amount
            )
            self.db.add(cash_entry)
        
        self.db.commit()
        return cash_entry

    def add_investment(
        self, platform: str, investment_data: InvestmentCreate, *,
        match_symbol: bool = False, commit: bool = True,
    ):
        """Add a new investment or aggregate with existing one"""
        # Check if this investment already exists in the platform
        investments = self.db.query(Investment).filter(
            Investment.user_id == self.user_id,
            Investment.platform == platform,
        )
        if match_symbol and investment_data.symbol:
            # Serialize purchases for this user even when creating the first holding.
            self.db.query(User.id).filter_by(id=self.user_id).with_for_update().one_or_none()
            existing_investment = investments.filter(
                func.upper(func.trim(Investment.symbol)) == investment_data.symbol.strip().upper()
            ).order_by(Investment.id).first()
        else:
            existing_investment = investments.filter(Investment.name == investment_data.name).first()
        
        if existing_investment:
            # Calculate new aggregated values
            old_holdings = existing_investment.holdings
            old_amount_spent = existing_investment.amount_spent
            if not old_amount_spent:
                old_amount_spent = old_holdings * existing_investment.average_buy_price
            
            # Add new holdings and amount spent
            new_holdings = old_holdings + investment_data.holdings
            new_amount_spent = old_amount_spent + investment_data.amount_spent
            
            # Calculate new average buy price
            new_average_buy_price = new_amount_spent / new_holdings if new_holdings > 0 else 0
            
            # Update existing investment
            existing_investment.holdings = new_holdings
            existing_investment.amount_spent = new_amount_spent
            existing_investment.average_buy_price = new_average_buy_price
            if not existing_investment.current_price and investment_data.current_price > 0:
                existing_investment.current_price = investment_data.current_price
            existing_investment.last_updated = datetime.utcnow()
            
            # Update symbol if provided and not already set
            if investment_data.symbol and not existing_investment.symbol:
                existing_investment.symbol = investment_data.symbol
            
            if commit:
                self.db.commit()
            else:
                self.db.flush()
            return existing_investment
        else:
            # Create new investment
            investment = Investment(
                user_id=self.user_id,
                platform=platform,
                name=investment_data.name,
                symbol=investment_data.symbol,
                holdings=investment_data.holdings,
                amount_spent=investment_data.amount_spent,
                average_buy_price=investment_data.average_buy_price,
                current_price=investment_data.current_price
            )
            
            self.db.add(investment)
            if commit:
                self.db.commit()
                self.db.refresh(investment)
            else:
                self.db.flush()
            return investment

    def update_investment(self, investment_id: int, updates: Dict):
        """Update an existing investment"""
        investment = self.db.query(Investment).filter(
            Investment.id == investment_id,
            Investment.user_id == self.user_id
        ).first()
        
        if not investment:
            raise ValueError(f"Investment with ID {investment_id} not found")
        
        for key, value in updates.items():
            if hasattr(investment, key):
                setattr(investment, key, value)
        
        investment.last_updated = datetime.utcnow()
        self.db.commit()
        self.db.refresh(investment)
        return investment

    def delete_investment(self, investment_id: int):
        """Delete an investment"""
        investment = self.db.query(Investment).filter(
            Investment.id == investment_id,
            Investment.user_id == self.user_id
        ).first()
        
        if not investment:
            raise ValueError(f"Investment with ID {investment_id} not found")
        
        self.db.delete(investment)
        self.db.commit()

    @staticmethod
    def _trading212_config(user: User, account_type: str) -> Dict[str, Any]:
        preferences = user.preferences or {}
        account = (preferences.get("trading212_accounts") or {}).get(account_type)
        if not account and account_type == "isa":
            account = preferences.get("trading212_sync")
        return account or {}

    def _guard_connected_platforms(self, *names: str) -> None:
        # Serialize with imports. A display name currently doubles as the sync key.
        affected = {name.strip().casefold() for name in names}
        for account_type, platform in self.TRADING212_PLATFORMS.items():
            if platform.casefold() not in affected:
                continue
            user = self.db.query(User).filter_by(id=self.user_id).populate_existing().with_for_update().one()
            if self._trading212_config(user, account_type).get("enabled"):
                raise ValueError(f"{platform} is connected to Trading 212 and cannot be renamed or deleted.")

    def rename_platform(self, old_name: str, new_name: str):
        """Rename a platform across investments, cash entries, and preferences"""
        self._guard_connected_platforms(old_name, new_name)
        # Updates investments
        self.db.query(Investment).filter(
            Investment.user_id == self.user_id,
            Investment.platform == old_name
        ).update({Investment.platform: new_name}, synchronize_session=False)

        # Update cash entries
        self.db.query(PlatformCash).filter(
            PlatformCash.user_id == self.user_id,
            PlatformCash.platform == old_name
        ).update({PlatformCash.platform: new_name}, synchronize_session=False)

        # Update preferences if color exists
        user = self.db.query(User).filter(User.id == self.user_id).first()
        if user:
            prefs = user.preferences
            if isinstance(prefs, str):
                try:
                    import json
                    prefs = json.loads(prefs)
                except:
                    prefs = {}
            elif not prefs:
                prefs = {}
            else:
                 # Ensure it's a dict copy if it's already a dict (SQLAlchemy MutableDict)
                 prefs = dict(prefs)

            colors = dict(prefs.get('platform_colors', {}))
            if old_name in colors:
                colors[new_name] = colors.pop(old_name)
                prefs['platform_colors'] = colors
                user.preferences = prefs

        self.db.commit()
        return {"status": "success", "old_name": old_name, "new_name": new_name}

    def update_platform_color(self, platform: str, color: str):
        """Update the custom color for a platform"""
        user = self.db.query(User).filter(User.id == self.user_id).first()
        if not user:
            raise ValueError("User not found")
        
        prefs = user.preferences
        if isinstance(prefs, str):
            try:
                import json
                prefs = json.loads(prefs)
            except:
                prefs = {}
        elif not prefs:
            prefs = {}
        else:
            prefs = dict(prefs)
            
        colors = dict(prefs.get('platform_colors', {}))
        colors[platform] = color
        prefs['platform_colors'] = colors
        
        user.preferences = prefs
        flag_modified(user, "preferences")
        self.db.commit()
        return {"status": "success", "platform": platform, "color": color}
    
    def delete_platform(self, platform_name: str):
        """Delete a platform, its cash balance, and all associated investments"""
        self._guard_connected_platforms(platform_name)
        # 1. Delete PlatformCash entry
        self.db.query(PlatformCash).filter(
            PlatformCash.user_id == self.user_id,
            PlatformCash.platform == platform_name
        ).delete()
        
        # 2. Delete all Investments for this platform
        # Must iterate to trigger ORM cascades (like deleting CryptoWallet orphans)
        investments_to_delete = self.db.query(Investment).filter(
            Investment.user_id == self.user_id,
            Investment.platform == platform_name
        ).all()
        
        for inv in investments_to_delete:
            self.db.delete(inv)
        
        # 3. Remove color preference (optional clean up)
        user = self.db.query(User).filter(User.id == self.user_id).first()
        if user and user.preferences:
            prefs = dict(user.preferences)
            colors = dict(prefs.get('platform_colors', {}))
            if platform_name in colors:
                del colors[platform_name]
                prefs['platform_colors'] = colors
                user.preferences = prefs
                flag_modified(user, "preferences")
        
        self.db.commit()
        return {"status": "success", "platform": platform_name}
    
    
    # Default colors matching Web App Tailwind classes
    DEFAULT_PLATFORM_COLORS = {
        'Degiro': '#2563EB',         # bg-blue-600
        'Trading212 ISA': '#10B981', # bg-emerald-500
        'Trading212 GIA': '#3B82F6', # bg-blue-500
        'EQ (GSK shares)': '#F43F5E',# bg-rose-500
        'InvestEngine ISA': '#F97316',# bg-orange-500
        'Crypto': '#A855F7',         # bg-purple-500
        'HL Stocks & Shares LISA': '#0EA5E9', # bg-sky-500
        'Cash': '#14B8A6',           # bg-teal-500
        'Vanguard': '#DC2626',       # bg-red-600
        'Other': '#64748B'           # bg-slate-500
    }

    def get_platform_colors(self):
        """Get all custom platform colors (Defaults + User Overrides)"""
        user = self.db.query(User).filter(User.id == self.user_id).first()
        
        prefs = user.preferences if user else {}
        if isinstance(prefs, str):
            try:
                import json
                prefs = json.loads(prefs)
            except:
                prefs = {}
        
        user_colors = prefs.get('platform_colors', {}) if prefs else {}
        
        # Merge: Defaults < User Overrides
        # We start with defaults, then update with user specific
        final_colors = self.DEFAULT_PLATFORM_COLORS.copy()
        if user_colors:
            final_colors.update(user_colors)
            
        return final_colors

    def update_all_prices(self) -> Dict[str, Any]:
        """Update live prices for all investments"""
        from app.utils.price_fetcher import PriceFetcher
        price_fetcher = PriceFetcher()
        
        investments = self.db.query(Investment).filter(
            Investment.user_id == self.user_id,
            ~Investment.platform.in_(self.TRADING212_PLATFORMS.values()),
            Investment.holdings != 0,
        ).all()
        
        updated_count = 0
        symbols = [inv.symbol for inv in investments if inv.symbol]
        
        # Eliminate duplicates
        symbols = list(set(symbols))
        
        if not symbols:
            return {"status": "skipped", "message": "No symbols to update"}
            
        prices = price_fetcher.get_multiple_prices(symbols)
        
        for investment in investments:
            if investment.symbol and price_fetcher.valid_price(prices.get(investment.symbol)):
                investment.current_price = prices[investment.symbol]
                investment.last_updated = datetime.now()
                updated_count += 1
                
        self.db.commit()
        return {"status": "success", "updated_count": updated_count}

    async def update_all_prices_async(self) -> Dict[str, Any]:
        """
        Update live prices for all investments asynchronously.
        InvestEngine holdings use 'previous_close' to align with their app.
        Others use 'live' prices.
        """
        from app.utils.price_fetcher import PriceFetcher
        import logging
        logger = logging.getLogger(__name__)
        
        price_fetcher = PriceFetcher()
        
        investments = self.db.query(Investment).filter(
            Investment.user_id == self.user_id,
            ~Investment.platform.in_(self.TRADING212_PLATFORMS.values()),
            Investment.holdings != 0,
        ).all()
        
        # Split investments
        investengine_investments = [inv for inv in investments if inv.platform == 'InvestEngine ISA']
        standard_investments = [inv for inv in investments if inv.platform != 'InvestEngine ISA']
        
        investengine_symbols = list(set([inv.symbol for inv in investengine_investments if inv.symbol]))
        standard_symbols = list(set([inv.symbol for inv in standard_investments if inv.symbol]))
        
        updated_count = 0
        
        # 1. Fetch Standard (Live)
        prices_standard = {}
        if standard_symbols:
            logger.info(f"HoldingsService: Fetching LIVE prices for {len(standard_symbols)} symbols...")
            prices_standard = await price_fetcher.get_multiple_prices_async(standard_symbols, use_previous_close=False)
            
        # 2. Fetch InvestEngine (Previous Close)
        prices_investengine = {}
        if investengine_symbols:
            logger.info(f"HoldingsService: Fetching PREV CLOSE prices for {len(investengine_symbols)} InvestEngine symbols...")
            prices_investengine = await price_fetcher.get_multiple_prices_async(investengine_symbols, use_previous_close=True)
            
        # Never promote an invalid or missing quote to a fresh observation.
        failed_count = 0
        failed_symbols = set()
        for investment in investments:
            if not investment.symbol:
                if not price_fetcher.valid_price(investment.current_price):
                    failed_count += 1
                    failed_symbols.add("Unpriced manual holding")
                continue
            prices = prices_investengine if investment.platform == 'InvestEngine ISA' else prices_standard
            price = prices.get(investment.symbol)
            if not price_fetcher.valid_price(price):
                failed_count += 1
                failed_symbols.add(investment.symbol)
                continue
            investment.current_price = price
            investment.last_updated = datetime.utcnow()
            updated_count += 1

        # Evaluate freshness before commit expires the loaded rows.
        from datetime import timedelta
        stale_threshold = datetime.utcnow() - timedelta(hours=24)
        stale_count = sum(
            1 for inv in investments
            if inv.symbol and (not inv.last_updated or inv.last_updated < stale_threshold)
        )
        self.db.commit()

        logger.info(f"HoldingsService: Updated {updated_count} investments (Std: {len(prices_standard)}, IE: {len(prices_investengine)}). Stale: {stale_count}")
        return {
            "status": "partial" if failed_count else "success",
            "updated_count": updated_count,
            "stale_count": stale_count,
            "failed_count": failed_count,
            "failed_symbols": sorted(failed_symbols),
        }
                
    
    def normalize_trading212_ticker(self, ticker: str) -> str:
        """Convert Trading 212 ticker format to standard format"""
        if ticker.endswith('_US_EQ'):
            return ticker.replace('_US_EQ', '')
        elif ticker.endswith('_EQ'):
            base = ticker.replace('_EQ', '')
            # T212 sometimes uses 'l' at the end for UK stocks (e.g. RRl -> RR.L)
            if base.endswith('l'):
                return f"{base[:-1]}.L"
            return base
        return ticker

    def remap_ticker(self, symbol: str) -> str:
        """Remap old ticker symbols to current ones"""
        TICKER_REMAPPING = {
            'FB': 'META',
            'RRI': 'RR.L' # Specific fix for user's Rolls Royce
        }
        return TICKER_REMAPPING.get(symbol, symbol)

    def get_company_name_safe(self, symbol: str, default: str) -> str:
        """Prefer the broker label without an extra remote lookup per position."""
        return (default.strip() or symbol) if isinstance(default, str) else symbol

    @staticmethod
    def _normalize_trading212_uk_prices(
        current_price: float,
        average_price: float,
        currency: str,
        is_london_instrument: bool,
    ) -> tuple[float, float]:
        """Return GBP prices when Trading 212 mixes pounds and pence.

        The legacy endpoint can omit currency and, for some London instruments,
        return currentPrice in pence while averagePrice is already in pounds.
        Comparing the two prices lets us correct that mixed-unit response without
        hard-coding individual tickers.
        """
        normalized_currency = currency.upper()
        if normalized_currency in {'GBX', 'GBPENCE'}:
            return current_price / 100.0, average_price / 100.0

        if normalized_currency != 'GBP' and not is_london_instrument:
            return current_price, average_price

        if current_price > 0 and average_price > 0:
            current_to_average = current_price / average_price
            average_to_current = average_price / current_price
            if 50.0 <= current_to_average <= 150.0:
                return current_price / 100.0, average_price
            if 50.0 <= average_to_current <= 150.0:
                return current_price, average_price / 100.0

        # With no currency metadata, two similar large London prices are most
        # likely both pence (for example 1,372p and 1,186p).
        if (
            not normalized_currency
            and is_london_instrument
            and current_price > 500.0
            and average_price > 500.0
        ):
            return current_price / 100.0, average_price / 100.0

        return current_price, average_price

    @staticmethod
    def _broker_number(value: Any) -> float:
        if isinstance(value, bool):
            raise ValueError("Invalid Trading 212 amount.")
        try:
            number = float(value)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError("Missing or invalid Trading 212 amount.") from exc
        if not isfinite(number):
            raise ValueError("Non-finite Trading 212 amount.")
        return number

    def _trading212_totals(self, summary: Dict[str, Any]) -> tuple[str, float, float]:
        """Derive independent GBP totals, never infer broker cash from our list of positions."""
        if not isinstance(summary, dict) or not isinstance(summary.get('id'), (str, int)):
            raise ValueError("Trading 212 account ID is missing.")
        account_id = str(summary['id']).strip()
        if not account_id or isinstance(summary['id'], bool) or summary.get('currency') != 'GBP':
            raise ValueError("A verified GBP Trading 212 account is required.")
        total = self._broker_number(summary.get('totalValue'))
        investments = summary.get('investments')
        if not isinstance(investments, dict):
            raise ValueError("Trading 212 investment summary is missing.")
        positions = self._broker_number(investments.get('currentValue'))
        if total < 0 or positions < 0:
            raise ValueError("Invalid Trading 212 account totals.")
        cash = summary.get('cash')
        if not isinstance(cash, dict) or not any(
            cash.get(k) is not None for k in ('availableToTrade', 'inPies', 'reservedForOrders')
        ):
            raise ValueError("Trading 212 cash summary is missing.")
        balance = sum(self._broker_number(cash.get(k, 0))
                      for k in ('availableToTrade', 'inPies', 'reservedForOrders'))
        if not isfinite(balance) or abs(positions + balance - total) > 0.02:
            raise ValueError("Trading 212 account value validation failed. Saved values were kept.")
        return account_id, positions, balance

    async def sync_trading212_investments(
        self,
        api_key_id: str,
        api_secret_key: str,
        account_type: str = 'isa',
        account_summary: Optional[Dict[str, Any]] = None,
        *,
        save_credentials: bool = False,
    ) -> Dict[str, Any]:
        """Validate the broker snapshot in memory before atomically applying one account."""
        from app.services.trading212_service import Trading212Service
        from app.utils.price_fetcher import PriceFetcher

        account_type = account_type.strip().lower()
        platform = self.TRADING212_PLATFORMS.get(account_type)
        if not platform:
            raise ValueError("Trading 212 account type must be 'isa' or 'gia'")

        started_at = datetime.utcnow()
        t212 = Trading212Service(api_key_id, api_secret_key)
        portfolio = await asyncio.to_thread(t212.fetch_portfolio)
        if not isinstance(portfolio, list):
            raise ValueError("Invalid Trading 212 portfolio.")
        if account_summary is None:
            account_summary = await asyncio.to_thread(t212.fetch_account_summary)
        account_id, expected_positions, cash_balance = self._trading212_totals(account_summary)
        if not portfolio and expected_positions != 0:
            raise ValueError("Trading 212 returned no positions for a funded account.")

        positions = {}
        synced_value = 0.0
        usd_to_gbp = None
        for item in portfolio:
            if not isinstance(item, dict) or not isinstance(item.get('ticker'), str):
                raise ValueError("Missing Trading 212 ticker.")
            ticker = item['ticker'].strip()
            symbol = self.remap_ticker(self.normalize_trading212_ticker(ticker)).upper()
            if not symbol or symbol in positions:
                raise ValueError("Missing or duplicate Trading 212 symbol.")
            quantity = self._broker_number(item.get('quantity'))
            if quantity <= 0:
                raise ValueError("Trading 212 returned an invalid position quantity.")

            if item.get('_source') == 'positions':
                # The current endpoint reports values directly in account currency.
                wallet = item.get('walletImpact')
                if not isinstance(wallet, dict) or wallet.get('currency', 'GBP') != 'GBP':
                    raise ValueError("Trading 212 account-currency position data is missing.")
                value = self._broker_number(wallet.get('currentValue'))
                cost = self._broker_number(wallet.get('totalCost'))
            else:
                price = self._broker_number(item.get('currentPrice'))
                currency = str(item.get('currency') or '').upper()
                if currency == 'USD' or (not currency and ticker.endswith('_US_EQ')):
                    if usd_to_gbp is None:
                        usd_to_gbp = await asyncio.to_thread(PriceFetcher().get_usd_to_gbp_rate)
                    if not PriceFetcher.valid_price(usd_to_gbp):
                        raise ValueError("Cannot verify Trading 212 values without a USD/GBP rate.")
                    value = quantity * price * usd_to_gbp
                    cost = value - self._broker_number(item.get('ppl'))
                else:
                    if currency not in {'GBP', 'GBX', 'GBPENCE'} and not (
                        not currency and symbol.endswith('.L')
                    ):
                        raise ValueError("Unsupported Trading 212 instrument currency.")
                    price, average = self._normalize_trading212_uk_prices(
                        price, self._broker_number(item.get('averagePrice')), currency,
                        symbol.endswith('.L'),
                    )
                    value, cost = quantity * price, quantity * average

            if not all(isfinite(v) for v in (value, cost, value / quantity, cost / quantity)) or value <= 0 or cost < 0:
                raise ValueError("Trading 212 returned an invalid price or cost.")
            synced_value += value
            positions[symbol] = {
                "symbol": symbol,
                "name": self.get_company_name_safe(symbol, item.get('name') or symbol),
                "holdings": quantity,
                "average_buy_price": cost / quantity,
                "amount_spent": cost,
                "current_price": value / quantity,
            }

        with self.db.begin_nested():
            # Serialize all writers for this user, including simultaneous first imports.
            user = self.db.query(User).filter_by(id=self.user_id).populate_existing().with_for_update().one()
            config = self._trading212_config(user, account_type)
            expected_id = config.get('account_id')
            if expected_id is not None and str(expected_id) != account_id:
                raise ValueError("The Trading 212 account ID changed. Saved values were kept.")
            other_type = 'gia' if account_type == 'isa' else 'isa'
            other = self._trading212_config(user, other_type)
            if other.get('enabled') and str(other.get('account_id')) == account_id:
                raise ValueError("That Trading 212 account is already connected under the other account type.")
            if other.get('enabled') and other.get('account_id') is None:
                credentials = self.get_trading212_credentials(other_type)
                if (not credentials or credentials['api_key_id'] == api_key_id.strip()
                        or (save_credentials and not expected_id and not config.get("enabled"))):
                    raise ValueError("Verify the other Trading 212 connection before linking this account.")

            cash = self.db.query(PlatformCash).filter_by(
                user_id=self.user_id, platform=platform,
            ).populate_existing().with_for_update().one_or_none()
            if cash and cash.last_updated and cash.last_updated > started_at:
                raise ValueError("A newer Trading 212 sync already finished. Retry later.")

            rows = self.db.query(Investment).filter_by(
                user_id=self.user_id, platform=platform,
            ).populate_existing().with_for_update().all()
            existing = {(row.symbol or '').strip().upper(): row for row in rows}
            if not all(existing) or len(existing) != len(rows):
                raise ValueError("Resolve missing or duplicate symbols before syncing this account.")

            removed = existing.keys() - positions.keys()
            # Permit ordinary intraday price movement. Replacing a position set
            # with fewer symbols requires agreement down to rounding differences.
            tolerance = 0.01 * max(1, len(positions)) if removed else max(2.0, expected_positions * 0.02)
            if abs(synced_value - expected_positions) > tolerance or (positions and expected_positions == 0):
                raise ValueError("Trading 212 investment value validation failed. Saved values were kept.")

            updated = added = unchanged = 0
            now = datetime.utcnow()
            for symbol, fields in positions.items():
                row = existing.get(symbol)
                if row is None:
                    self.db.add(Investment(user_id=self.user_id, platform=platform, **fields))
                    added += 1
                else:
                    if fields['name'] == symbol and row.name:
                        fields['name'] = row.name
                    if any(getattr(row, key) != value for key, value in fields.items()):
                        for key, value in fields.items():
                            setattr(row, key, value)
                        updated += 1
                    else:
                        unchanged += 1
                    row.last_updated = now
            for symbol in removed:
                self.db.delete(existing[symbol])
            if cash is None:
                cash = PlatformCash(user_id=self.user_id, platform=platform)
                self.db.add(cash)
            cash.cash_balance = cash_balance
            cash.last_updated = now
            if save_credentials or (config.get('enabled') and expected_id is None):
                self.save_trading212_credentials(
                    api_key_id.strip(), api_secret_key.strip(), account_type, account_id,
                    commit=False,
                )
        try:
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return {
            "status": "success",
            "message": f"Synced {len(positions)} positions into {platform}",
            "platform": platform,
            "account_type": account_type,
            "account_id": account_id,
            "cash_balance": cash_balance,
            "added": added,
            "updated": updated,
            "unchanged": unchanged,
            "deleted": len(removed),
        }

    def save_trading212_credentials(
        self,
        api_key_id: str,
        api_secret_key: str,
        account_type: str = 'isa',
        account_id: Optional[str] = None,
        *,
        commit: bool = True,
    ) -> bool:
        """Encrypt and save one account-scoped Trading 212 connection."""
        from app.utils.security import encrypt_value
        from app.models import User
        from sqlalchemy.orm.attributes import flag_modified
        import logging
        logger = logging.getLogger(__name__)
        
        user = self.db.query(User).filter(User.id == self.user_id).first()
        if not user:
            logger.error(f"T212 Save: User {self.user_id} not found")
            return False
        
        account_type = account_type.strip().lower()
        platform = self.TRADING212_PLATFORMS.get(account_type)
        if not platform:
            raise ValueError("Trading 212 account type must be 'isa' or 'gia'")

        prefs = dict(user.preferences) if user.preferences else {}
        t212_config = {
            "enabled": True,
            "account_type": account_type,
            "platform": platform,
            "account_id": str(account_id) if account_id is not None else None,
            "api_key_id_enc": encrypt_value(api_key_id),
            "api_secret_key_enc": encrypt_value(api_secret_key),
            "updated_at": datetime.utcnow().isoformat()
        }

        accounts = dict(prefs.get('trading212_accounts') or {})
        accounts[account_type] = t212_config
        prefs['trading212_accounts'] = accounts

        # Keep the original ISA slot updated so rolling back this release cannot
        # disable the established ISA auto-sync.
        if account_type == 'isa':
            prefs['trading212_sync'] = t212_config

        user.preferences = prefs
        flag_modified(user, "preferences")
        
        if commit:
            self.db.commit()
        return True

    def get_trading212_credentials(
        self,
        account_type: str = 'isa',
    ) -> Optional[Dict[str, Any]]:
        """Retrieve and decrypt one Trading 212 connection."""
        from app.utils.security import decrypt_value
        from app.models import User
        import logging
        logger = logging.getLogger(__name__)
        
        user = self.db.query(User).filter(User.id == self.user_id).first()
        if not user or not user.preferences:
            logger.debug(f"T212 Creds: User {self.user_id} has no preferences")
            return None
        
        account_type = account_type.strip().lower()
        platform = self.TRADING212_PLATFORMS.get(account_type)
        if not platform:
            return None

        t212_config = self._trading212_config(user, account_type)
        
        if not t212_config:
            logger.debug("T212 Creds: No trading212_sync config found")
            return None
        if not t212_config.get('enabled'):
            logger.debug("T212 Creds: Auto-sync is disabled")
            return None
            
        try:
            key_id = decrypt_value(t212_config.get('api_key_id_enc'))
            secret = decrypt_value(t212_config.get('api_secret_key_enc'))
            if not key_id or not secret:
                return None
            return {
                "api_key_id": key_id,
                "api_secret_key": secret,
                "account_type": account_type,
                "platform": platform,
                "account_id": t212_config.get('account_id'),
                "updated_at": t212_config.get('updated_at'),
            }
        except Exception as e:
            logger.error("T212 credential decryption failed (%s)", type(e).__name__)
            return None

    def get_trading212_connections(self) -> List[Dict[str, Any]]:
        """Return every enabled Trading 212 account without lumping them together."""
        connections = []
        for account_type in self.TRADING212_PLATFORMS:
            credentials = self.get_trading212_credentials(account_type)
            if credentials:
                connections.append(credentials)
        return connections

    def unavailable_trading212_platforms(self, connections: List[Dict[str, Any]]) -> List[str]:
        """Report enabled connections whose stored credentials could not be read."""
        user = self.db.get(User, self.user_id)
        if not user:
            return []
        available = {connection["account_type"] for connection in connections}
        return [
            platform for kind, platform in self.TRADING212_PLATFORMS.items()
            if kind not in available and self._trading212_config(user, kind).get("enabled")
        ]
