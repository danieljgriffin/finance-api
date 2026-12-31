import calendar
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from app.utils.reporting import reporting_day
from sqlalchemy.orm import Session
from typing import Dict, Any
from app.database import get_db
from app.dependencies import get_current_user_id
from app.services.net_worth_service import NetWorthService
from app.services.widget_service import WidgetUnavailable, widget_summary

router = APIRouter(
    prefix="/net-worth",
    tags=["net-worth"]
)


@router.get("/widget")
def get_widget_summary(
    request: Request, response: Response,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return widget_summary(db, user_id, request.app.state.scheduler_status)
    except WidgetUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/summary")
def get_net_worth_summary(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = NetWorthService(db, user_id)
    platform_totals = service.calculate_platform_totals()
    total_networth = sum(platform_totals.values())
    
    return {
        "total_networth": total_networth,
        "platform_breakdown": platform_totals
    }

@router.get("/history/{year}")
def get_networth_history(
    year: str, # changed to str to accept "all" or specific year
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = NetWorthService(db, user_id)
    if year.lower() == "all":
        return service.get_networth_history(None)
    return service.get_networth_history(int(year))

@router.get("/history/range/months")
def get_networth_history_months(
    months: int,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = NetWorthService(db, user_id)
    return service.get_networth_history(year=None, months=months)

@router.post("/snapshot")
def create_snapshot(
    year: int,
    month: str,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = NetWorthService(db, user_id)
    today = reporting_day()
    if year != today.year or month.strip() not in {
        calendar.month_name[today.month], calendar.month_abbr[today.month],
        "1st " + calendar.month_abbr[today.month],
    }:
        raise HTTPException(409, "Only the current monthly opening can be recorded.")
    entry = service.save_monthly_opening(today)
    if entry is None:
        raise HTTPException(409, "No closing valuation is available for this opening.")
    db.commit()
    return {"status": "success", "total_networth": entry.net_worth}

@router.get("/dashboard-summary")
def get_dashboard_summary(
    request: Request,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = NetWorthService(db, user_id)
    data = service.get_dashboard_summary()
    warning = request.app.state.scheduler_status.get("last_error")
    if warning:
        for period in data["portfolio_performance"].values():
            if period.get("status") != "unavailable":
                period["status"] = "estimated"
                period.setdefault("reasons", []).append("partial_refresh")
    
    # Transform to match frontend expectation
    return {
        "sync_warning": warning,
        "total_networth": data["total_networth"],
        "month_change_available": data["month_change_available"],
        "year_change_available": data["year_change_available"],
        "mom_change": data["month_change"]["amount"],
        "mom_change_percent": data["month_change"]["percent"],
        "ytd_change": data["year_change"]["amount"],
        "ytd_change_percent": data["year_change"]["percent"],
        "platform_breakdown": data["platform_breakdown"],
        "platforms": data["platforms"],
        "portfolio_performance": data["portfolio_performance"],
    }

@router.get("/monthly-tracker")
def get_monthly_tracker(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    service = NetWorthService(db, user_id)
    return service.get_monthly_tracker_data()

@router.post("/snapshot/intraday")
def create_intraday_snapshot(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    """Trigger a high-frequency snapshot"""
    service = NetWorthService(db, user_id)
    entry = service.save_intraday_snapshot()
    return {"status": "success", "timestamp": entry.timestamp, "value": entry.total_amount}

@router.get("/history/intraday/{hours}")
def get_intraday_history(
    hours: int,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    """Legacy endpoint support"""
    service = NetWorthService(db, user_id)
    # Map to graph data approximation
    if hours <= 24:
        return service.get_graph_data('24H')
    else:
        return service.get_graph_data('1W')

@router.get("/graph-data")
def get_graph_data(
    period: str,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    """
    Unified endpoint for graph data.
    Period: 24H, 1W, 1M, 3M, 6M, 1Y, Max
    """
    service = NetWorthService(db, user_id)
    return service.get_graph_data(period)
