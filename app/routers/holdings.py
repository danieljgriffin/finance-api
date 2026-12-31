from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from typing import List, Dict, Optional, Literal
from app.database import get_db
from app.dependencies import get_current_user_id
from app.services.holdings_service import HoldingsService
from app.services.search_service import SearchService
from app.routers import order_cash
from app.utils.portfolio import is_standalone_cash_platform
from app.services.user_state import lock_owner
from app.schemas import Investment, InvestmentCreate, InvestmentUpdate, PlatformCash, PlatformCashUpdate
from app.utils.runtime import require_remote_data_enabled

router = APIRouter(
    prefix="/holdings",
    tags=["holdings"]
)

# Static /order-cash PUT must precede the dynamic /{investment_id}.
router.include_router(order_cash.router)

# Singleton search service instance (stateless except for cache)
_search_service = SearchService()

@router.get("/search")
def search_investments(
    q: str = Query(..., min_length=1, description="Search query (name or ticker)"),
    limit: int = Query(15, ge=1, le=30, description="Max results to return"),
):
    """Search for market instruments (stocks, ETFs, funds, crypto) by name or ticker symbol"""
    return _search_service.search(q, limit)

@router.get("/", response_model=Dict[str, List[Investment]])
def get_holdings(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = HoldingsService(db, user_id)
    return service.get_investments_by_platform()

from app.schemas import PortfolioSummary

@router.get("/portfolio", response_model=PortfolioSummary)
def get_portfolio_summary_endpoint(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    """Get full portfolio summary including global totals and platform breakdowns"""
    service = HoldingsService(db, user_id)
    return service.get_portfolio_summary()

@router.post("/", response_model=Investment)
def add_investment(
    investment: InvestmentCreate,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = HoldingsService(db, user_id)
    if is_standalone_cash_platform(investment.platform):
        raise HTTPException(422, "Use Cash for bank balances and a broker for investments.")
    return service.add_investment(investment.platform, investment, match_symbol=True)

@router.put("/{investment_id}", response_model=Investment)
def update_investment(
    investment_id: int,
    updates: InvestmentUpdate,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = HoldingsService(db, user_id)
    try:
        updated = service.update_investment(investment_id, updates.dict(exclude_unset=True))
        if not updated:
            raise HTTPException(status_code=404, detail="Investment not found")
        return updated
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.delete("/{investment_id}")
def delete_investment(
    investment_id: int,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = HoldingsService(db, user_id)
    try:
        service.delete_investment(investment_id)
        return {"status": "success"}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

@router.get("/cash/{platform}", response_model=PlatformCash)
def get_platform_cash(
    platform: str,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = HoldingsService(db, user_id)
    balance = service.get_platform_cash(platform)
    return PlatformCash(platform=platform, cash_balance=balance)

@router.post("/cash/{platform}", response_model=PlatformCash)
def update_platform_cash(
    platform: str,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
    cash_data: Optional[PlatformCashUpdate] = None,
    amount: Optional[float] = None,
):
    """Update cash using the JSON contract or the legacy amount query parameter."""
    if cash_data is None and amount is None:
        raise HTTPException(status_code=422, detail="cash_balance or amount is required")
    service = HoldingsService(db, user_id)
    balance = cash_data.cash_balance if cash_data is not None else amount
    order_cash.guard_legacy_change(db, user_id, platform, cash_total=balance)
    return service.update_platform_cash(platform, balance)

@router.post("/platform/rename")
def rename_platform(
    old_name: str,
    new_name: str,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = HoldingsService(db, user_id)
    if any(is_standalone_cash_platform(n) for n in (old_name, new_name)):
        raise HTTPException(409, "Cash is reserved for bank balances.")
    order_cash.guard_legacy_change(db, user_id, old_name, new_name)
    try:
        return service.rename_platform(old_name, new_name)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

@router.post("/platform/color")
def update_platform_color(
    platform: str,
    color: str,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = HoldingsService(db, user_id)
    lock_owner(db, user_id)
    return service.update_platform_color(platform, color)

@router.get("/platform/colors")
def get_platform_colors(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = HoldingsService(db, user_id)
    return service.get_platform_colors()

@router.delete("/platform/{platform_name}")
def delete_platform(
    platform_name: str,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = HoldingsService(db, user_id)
    if is_standalone_cash_platform(platform_name):
        raise HTTPException(409, "Use the Cash page to manage your banks.")
    order_cash.guard_legacy_change(db, user_id, platform_name)
    try:
        return service.delete_platform(platform_name)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

@router.post("/refresh-prices")
async def refresh_prices(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    """Update current prices for all investments with symbols using robust PriceFetcher"""
    require_remote_data_enabled()
    holdings_service = HoldingsService(db, user_id)
    return await holdings_service.update_all_prices_async()

from pydantic import BaseModel

class Trading212ImportRequest(BaseModel):
    api_key_id: str
    api_secret_key: str
    account_type: Literal['isa', 'gia'] = 'isa'

@router.post("/import/trading212")
@router.post("/config/trading212")
async def import_trading212(
    request: Trading212ImportRequest,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    """Import investments from Trading212 and save credentials for auto-sync"""
    require_remote_data_enabled()
    service = HoldingsService(db, user_id)
    try:
        return await service.sync_trading212_investments(
            request.api_key_id, request.api_secret_key,
            account_type=request.account_type, save_credentials=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/config/trading212")
def get_trading212_config(
    account_type: Literal['isa', 'gia'] = Query('isa'),
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    """Check if T212 auto-sync is enabled"""
    holdings_service = HoldingsService(db, user_id)
    creds = holdings_service.get_trading212_credentials(account_type)
    return {
        "enabled": creds is not None,
        "account_type": account_type,
        "platform": HoldingsService.TRADING212_PLATFORMS[account_type],
        "account_id": creds.get('account_id') if creds else None,
        "updated_at": creds.get('updated_at') if creds else None,
    }
