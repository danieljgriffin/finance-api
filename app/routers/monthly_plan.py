from datetime import date
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import get_current_user_id
from app.models import MonthlyInvestment, MonthlyPlan, PortfolioCashFlow
from app.utils.portfolio import is_standalone_cash_platform

router = APIRouter(prefix="/monthly-plan", tags=["monthly-plan"])

Pence = Annotated[int, Field(strict=True, ge=0, le=10_000_000_000)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Platform = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class PlanItem(BaseModel):
    name: Name
    amount_pence: Pence


class PlanAllocation(BaseModel):
    platform: Platform
    amount_pence: Pence
    funds: list[PlanItem] = Field(default_factory=list, max_length=100)


class PlannedInvestments(BaseModel):
    allocations: list[PlanAllocation] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def validate_platforms(self):
        platforms = [row.platform.casefold() for row in self.allocations]
        if any(is_standalone_cash_platform(name) for name in platforms):
            raise ValueError("Choose an investment platform for each planned deposit.")
        if len(platforms) != len(set(platforms)):
            raise ValueError("Enter each platform once.")
        return self


class PlanDetails(PlannedInvestments):
    expected_pay_pence: Pence = 0
    existing_cash_pence: Pence = 0
    bills: list[PlanItem] = Field(default_factory=list, max_length=100)


class SavePlan(BaseModel):
    scope: Literal["month", "forward"]
    plan: PlanDetails


class RecordedDeposit(BaseModel):
    platform: Optional[str] = None
    amount_pence: int


class PlanResponse(BaseModel):
    month: date
    source_month: Optional[date] = None
    source_scope: Optional[Literal["month", "forward"]] = None
    plan: PlanDetails
    recorded_pay_pence: Optional[int] = None
    recorded_deposits: list[RecordedDeposit]


def require_month(month: date):
    if month.day != 1 or month.year == date.max.year:
        raise HTTPException(status_code=422, detail="Use the first day of a calendar month.")


def get_month(db: Session, user_id: int, month: date) -> PlanResponse:
    saved = db.get(MonthlyPlan, (user_id, month, False))
    if saved is None:
        saved = db.query(MonthlyPlan).filter(
            MonthlyPlan.user_id == user_id,
            MonthlyPlan.recurring.is_(True),
            MonthlyPlan.month <= month,
        ).order_by(MonthlyPlan.month.desc()).first()

    activity = db.query(MonthlyInvestment).filter_by(
        user_id=user_id, year=month.year, month=month.month,
    ).first()
    next_month = date(month.year + month.month // 12, month.month % 12 + 1, 1)
    movements = db.query(PortfolioCashFlow).filter(
        PortfolioCashFlow.user_id == user_id,
        PortfolioCashFlow.flow_type == "contribution",
        PortfolioCashFlow.effective_date >= month,
        PortfolioCashFlow.effective_date < next_month,
    ).all()
    deposits = {}
    for movement in movements:
        if movement.source == "income_annual_total":
            continue
        platform = movement.destination_platform
        deposits[platform] = deposits.get(platform, 0) + round(movement.amount * 100)

    return PlanResponse(
        month=month,
        source_month=saved.month if saved else None,
        source_scope=("forward" if saved.recurring else "month") if saved else None,
        plan=PlanDetails.model_validate(saved.details) if saved else PlanDetails(),
        recorded_pay_pence=round(activity.income_received * 100) if activity and activity.income_received else None,
        recorded_deposits=[RecordedDeposit(platform=k, amount_pence=v) for k, v in deposits.items()],
    )


@router.get("/{month}", response_model=PlanResponse)
def read_plan(month: date, db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)):
    require_month(month)
    return get_month(db, user_id, month)


@router.put("/{month}", response_model=PlanResponse)
def save_plan(
    month: date, update: SavePlan,
    db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id),
):
    require_month(month)
    details = update.plan.model_dump()
    override = db.get(MonthlyPlan, (user_id, month, False))
    if update.scope == "forward":
        recurring = db.get(MonthlyPlan, (user_id, month, True))
        if recurring is None:
            recurring = MonthlyPlan(user_id=user_id, month=month, recurring=True)
            db.add(recurring)
        recurring.details = {**details, "existing_cash_pence": 0}

    if update.scope == "month" or update.plan.existing_cash_pence:
        if override is None:
            override = MonthlyPlan(user_id=user_id, month=month, recurring=False)
            db.add(override)
        override.details = details
    elif override is not None:
        db.delete(override)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="The plan changed while saving. Reload the month and try again.")
    return get_month(db, user_id, month)
