from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from typing import List, Optional, Literal
from datetime import date
from app.utils.reporting import reporting_day
from decimal import Decimal
from app.database import get_db
from app.dependencies import get_current_user_id
from app.models import IncomeData, MonthlyInvestment, PortfolioCashFlow, TrackerEntry, MonthlyFinancialRecord
from app.schemas import (
    IncomeData as IncomeDataSchema,
    MonthlyInvestment as MonthlyInvestmentSchema,
    PortfolioCashFlow as PortfolioCashFlowSchema,
    PortfolioCashFlowCreate,
    TrackerEntry as TrackerEntrySchema,
    TrackerEntryCreate,
)
from app.utils.portfolio import is_standalone_cash_platform
from app.services.portfolio_returns import FORWARD_START
from app.services.user_state import lock_owner

router = APIRouter(
    prefix="/cashflow",
    tags=["cashflow"]
)

def _number_token(value: float) -> str:
    """Stable representation for idempotent annual-total event keys."""
    return format(Decimal(str(value)).normalize(), 'f')

def _annual_change_event_key(user_id: int, year: str, previous: float, new: float) -> str:
    return (
        f'income_annual_total:{user_id}:{year}:'
        f'{_number_token(previous)}:{_number_token(new)}'
    )

def _get_or_create_annual_row(db: Session, user_id: int, year: int) -> IncomeData:
    row = db.query(IncomeData).filter(
        IncomeData.user_id == user_id,
        IncomeData.year == str(year),
    ).with_for_update().first()
    if row is None:
        row = IncomeData(
            user_id=user_id,
            year=str(year),
            income=0.0,
            investment=0.0,
        )
        db.add(row)
        db.flush()
    return row

def _get_or_create_month_row(db: Session, user_id: int, entry_date: date) -> MonthlyInvestment:
    row = db.query(MonthlyInvestment).filter(
        MonthlyInvestment.user_id == user_id,
        MonthlyInvestment.year == entry_date.year,
        MonthlyInvestment.month == entry_date.month,
    ).with_for_update().first()
    if row is None:
        row = MonthlyInvestment(
            user_id=user_id,
            year=entry_date.year,
            month=entry_date.month,
            month_name=entry_date.strftime('%B'),
            income_received=0.0,
            amount_invested=0.0,
        )
        db.add(row)
        db.flush()
    return row

@router.get("/income", response_model=List[IncomeDataSchema])
def get_income_data(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    # Show a new year immediately. Only a submitted activity or edit persists it.
    current_year = str(reporting_day().year)
    rows = db.query(IncomeData).filter(IncomeData.user_id == user_id).all()
    if not any(row.year == current_year for row in rows):
        rows.append(IncomeDataSchema(year=current_year))
    return rows

@router.post("/income", response_model=IncomeDataSchema)
def update_income(
    year: str,
    income: float,
    investment: float,
    effective_date: Optional[date] = None,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    lock_owner(db, user_id)
    # A difference between two annual totals has no reliable funding date.
    # Keep this compatibility route limited to historical years.
    if not (year.isascii() and year.isdigit() and len(year) == 4 and 1900 <= int(year) < FORWARD_START.year):
        raise HTTPException(422, "Use dated Activity entries for pay and deposits from 2027.")
    if investment < 0:
        raise HTTPException(status_code=400, detail="investment total cannot be negative")
    if effective_date and effective_date > reporting_day():
        raise HTTPException(status_code=400, detail="effective_date cannot be in the future")

    entry = db.query(IncomeData).filter(
        IncomeData.user_id == user_id,
        IncomeData.year == year
    ).first()

    previous_investment = float(entry.investment or 0.0) if entry else 0.0

    if entry:
        entry.income = income
        entry.investment = investment
    else:
        entry = IncomeData(
            user_id=user_id,
            year=year,
            income=income,
            investment=investment
        )
        db.add(entry)

    new_investment = float(investment)
    if new_investment != previous_investment:
        current_year = str(reporting_day().year)
        event_type = (
            'contribution'
            if year == current_year and new_investment > previous_investment
            else 'correction'
        )
        event_date = effective_date or reporting_day()
        if event_type == 'contribution' and event_date.year != int(year):
            raise HTTPException(
                status_code=400,
                detail="effective_date for a current-year contribution must be in that year",
            )

        event = PortfolioCashFlow(
            user_id=user_id,
            effective_date=event_date,
            amount=abs(new_investment - previous_investment),
            flow_type=event_type,
            previous_invested_total=previous_investment,
            new_invested_total=new_investment,
            note=(
                f'Annual invested total updated for {year}'
                if event_type == 'contribution'
                else f'Excluded correction to annual invested total for {year}'
            ),
            source='income_annual_total',
            event_key=_annual_change_event_key(
                user_id, year, previous_investment, new_investment
            ),
        )
        db.add(event)

    try:
        db.commit()
    except IntegrityError:
        # Concurrent retries can race after reading the same previous total.
        # The deterministic unique event key makes the write idempotent.
        db.rollback()
        entry = db.query(IncomeData).filter(
            IncomeData.user_id == user_id,
            IncomeData.year == year,
        ).first()
        persisted_investment = float(entry.investment or 0.0) if entry else None
        if entry is None or persisted_investment != new_investment:
            raise HTTPException(
                status_code=409,
                detail="income update conflicted and the requested investment total was not persisted",
            )

    db.refresh(entry)
    return entry

@router.get("/monthly-activity", response_model=List[MonthlyInvestmentSchema])
def get_monthly_activity(
    year: Optional[int] = None,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    query = db.query(MonthlyInvestment).filter(MonthlyInvestment.user_id == user_id)
    if year is not None:
        query = query.filter(MonthlyInvestment.year == year)
    return query.order_by(MonthlyInvestment.year, MonthlyInvestment.month).all()

class WorthEntry(TrackerEntryCreate):
    source_platform: Optional[str] = Field(None, max_length=100)


def _matching_entry(existing, requested):
    if any(getattr(existing, key) != val for key, val in requested.model_dump(exclude={"source_platform"}).items()):
        raise HTTPException(409, "This saved entry differs from your submission. Check Activity before retrying.")
    return existing


def _stage_tracker_entry(
    tracker_entry: WorthEntry, db: Session, user_id: int,
):
    dated_values = (
        (tracker_entry.income_amount, tracker_entry.income_date, 'income_date'),
        (tracker_entry.investment_amount, tracker_entry.investment_date, 'investment_date'),
    )
    for amount, effective_date, field_name in dated_values:
        if amount != round(amount, 2) or amount > 1e11:
            raise HTTPException(400, "Use pounds and pence.")
        if amount > 0 and effective_date and effective_date > reporting_day():
            raise HTTPException(status_code=400, detail=f"{field_name} cannot be in the future")
    if tracker_entry.investment_amount and is_standalone_cash_platform(tracker_entry.destination_platform):
        raise HTTPException(400, "Choose an investment account.")

    existing = db.query(TrackerEntry).filter(
        TrackerEntry.user_id == user_id,
        TrackerEntry.entry_key == tracker_entry.entry_key,
    ).first()
    if existing:
        if tracker_entry.investment_amount:
            original = _entry_flow(db, user_id, existing)
            if not original or original.source_platform != tracker_entry.source_platform:
                raise HTTPException(409, "The original movement changed. Check Activity before retrying.")
        return _matching_entry(existing, tracker_entry)

    entry = TrackerEntry(
        user_id=user_id,
        entry_key=tracker_entry.entry_key,
        income_amount=tracker_entry.income_amount,
        income_date=tracker_entry.income_date,
        investment_amount=tracker_entry.investment_amount,
        investment_date=tracker_entry.investment_date,
        destination_platform=tracker_entry.destination_platform,
        note=tracker_entry.note,
    )
    db.add(entry)

    if tracker_entry.income_amount > 0 and tracker_entry.income_date:
        annual_income = _get_or_create_annual_row(
            db, user_id, tracker_entry.income_date.year
        )
        annual_income.income = float(annual_income.income or 0.0) + tracker_entry.income_amount

        monthly_income = _get_or_create_month_row(
            db, user_id, tracker_entry.income_date
        )
        monthly_income.income_received = (
            float(monthly_income.income_received or 0.0) + tracker_entry.income_amount
        )

    if tracker_entry.investment_amount > 0 and tracker_entry.investment_date:
        annual_investment = _get_or_create_annual_row(
            db, user_id, tracker_entry.investment_date.year
        )
        previous_total = float(annual_investment.investment or 0.0)
        new_total = previous_total + tracker_entry.investment_amount
        annual_investment.investment = new_total

        monthly_investment = _get_or_create_month_row(
            db, user_id, tracker_entry.investment_date
        )
        monthly_investment.amount_invested = (
            float(monthly_investment.amount_invested or 0.0)
            + tracker_entry.investment_amount
        )

        db.add(PortfolioCashFlow(
            user_id=user_id,
            effective_date=tracker_entry.investment_date,
            amount=tracker_entry.investment_amount,
            flow_type='contribution',
            source_platform=tracker_entry.source_platform,
            destination_platform=tracker_entry.destination_platform,
            previous_invested_total=previous_total,
            new_invested_total=new_total,
            note=tracker_entry.note or 'Investment recorded from Tracker',
            source='tracker_entry',
            event_key=f'tracker_entry:{tracker_entry.entry_key}:investment',
        ))

    return entry


@router.post("/tracker-entries", response_model=TrackerEntrySchema)
def create_tracker_entry(
    tracker_entry: WorthEntry, db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    lock_owner(db, user_id)
    try:
        entry = _stage_tracker_entry(tracker_entry, db, user_id)
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.query(TrackerEntry).filter(
            TrackerEntry.user_id == user_id,
            TrackerEntry.entry_key == tracker_entry.entry_key,
        ).first()
        if existing:
            return _matching_entry(existing, tracker_entry)
        raise HTTPException(status_code=409, detail="tracker entry conflicted; please refresh and try again")

    db.refresh(entry)
    return entry


@router.post("/payday", response_model=List[TrackerEntrySchema])
def post_payday(
    entries: List[WorthEntry], db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    """One transaction for pay and any deposits, with independent effective dates."""
    if not entries or len(entries) > 25 or len({row.entry_key for row in entries}) != len(entries):
        raise HTTPException(422, "Choose between 1 and 25 distinct entries.")
    lock_owner(db, user_id)
    try:
        rows = [_stage_tracker_entry(row, db, user_id) for row in entries]
        db.commit()
        return rows
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Activity changed. Please check your entries.")

@router.get("/movements", response_model=List[PortfolioCashFlowSchema])
def get_movements(
    flow_type: Optional[Literal['contribution', 'withdrawal', 'transfer', 'correction', 'baseline']] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    query = db.query(PortfolioCashFlow).filter(PortfolioCashFlow.user_id == user_id)
    if flow_type:
        query = query.filter(PortfolioCashFlow.flow_type == flow_type)
    else:
        query = query.filter(PortfolioCashFlow.flow_type.in_((
            'contribution', 'withdrawal', 'transfer'
        )))
    if start_date:
        query = query.filter(PortfolioCashFlow.effective_date >= start_date)
    if end_date:
        query = query.filter(PortfolioCashFlow.effective_date <= end_date)
    return query.order_by(
        PortfolioCashFlow.effective_date.desc(),
        PortfolioCashFlow.id.desc(),
    ).all()

@router.post("/movements", response_model=PortfolioCashFlowSchema)
def create_movement(
    movement: PortfolioCashFlowCreate,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    lock_owner(db, user_id)
    if movement.amount != round(movement.amount, 2) or movement.amount > 1e11:
        raise HTTPException(400, "Use pounds and pence.")
    if movement.effective_date > reporting_day():
        raise HTTPException(status_code=400, detail="effective_date cannot be in the future")
    if movement.flow_type in {'withdrawal', 'transfer'} and is_standalone_cash_platform(movement.source_platform):
        raise HTTPException(
            status_code=400,
            detail="standalone Cash is outside portfolio performance",
        )
    if movement.flow_type == 'transfer' and is_standalone_cash_platform(movement.destination_platform):
        raise HTTPException(
            status_code=400,
            detail="transfers involving standalone Cash must be recorded as a contribution or withdrawal",
        )
    if movement.event_key:
        existing = db.query(PortfolioCashFlow).filter(
            PortfolioCashFlow.user_id == user_id,
            PortfolioCashFlow.event_key == movement.event_key,
        ).first()
        if existing:
            if any(getattr(existing, name) != getattr(movement, name)
                   for name in ("amount", "flow_type", "effective_date", "source_platform", "destination_platform", "note")):
                raise HTTPException(409, "This movement was saved with different details.")
            return existing

    event = PortfolioCashFlow(
        user_id=user_id,
        effective_date=movement.effective_date,
        amount=movement.amount,
        flow_type=movement.flow_type,
        source_platform=movement.source_platform,
        destination_platform=movement.destination_platform,
        previous_invested_total=movement.previous_invested_total,
        new_invested_total=movement.new_invested_total,
        note=movement.note,
        source=movement.source or 'manual',
        event_key=movement.event_key,
    )
    db.add(event)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if movement.event_key:
            existing = db.query(PortfolioCashFlow).filter(
                PortfolioCashFlow.user_id == user_id,
                PortfolioCashFlow.event_key == movement.event_key,
            ).first()
            if existing:
                return existing
        raise HTTPException(status_code=409, detail="movement conflicted; please refresh and try again")
    db.refresh(event)
    return event

@router.delete("/movements/{movement_id}")
def delete_movement(
    movement_id: int,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    lock_owner(db, user_id)
    event = db.query(PortfolioCashFlow).filter(
        PortfolioCashFlow.id == movement_id,
        PortfolioCashFlow.user_id == user_id,
    ).first()
    if not event:
        raise HTTPException(status_code=404, detail="movement not found")
    if event.flow_type == 'contribution':
        raise HTTPException(409, "Correct the original deposit in Activity.")
    db.delete(event)
    db.commit()
    return {"status": "success", "deleted_id": movement_id}


def _entry_flow(db, user_id, entry):
    return db.query(PortfolioCashFlow).filter_by(
        user_id=user_id, event_key=f"tracker_entry:{entry.entry_key}:investment",
        flow_type="contribution",
    ).first()


@router.get("/activity")
def get_activity(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)):
    """Pay and each movement appear once, even when entered together."""
    events = []
    linked = {}
    for row in db.query(TrackerEntry).filter_by(user_id=user_id):
        if row.income_amount and row.income_date:
            events.append(dict(id=row.id, kind="pay", day=row.income_date,
                               amount=row.income_amount, note=row.note,
                               created=row.created_at, editable=True))
        if row.investment_amount:
            linked[f"tracker_entry:{row.entry_key}:investment"] = row
    for flow in get_movements(None, None, None, db, user_id):
        entry = linked.get(flow.event_key)
        events.append(dict(
            id=entry.id if entry else flow.id, day=flow.effective_date,
            kind=flow.flow_type, amount=flow.amount, created=flow.created_at,
            origin=flow.source_platform, destination=flow.destination_platform,
            note=None if flow.note == 'Investment recorded from Tracker' else flow.note,
            editable=bool(entry) or flow.flow_type != "contribution",
        ))
    return sorted(events, key=lambda row: (row["day"], row["created"], row["id"]), reverse=True)


class ActivityEdit(BaseModel):
    amount: Decimal = Field(gt=0, max_digits=13, decimal_places=2)
    day: date


def _rollup(db, user_id, day, amount, pay):
    year = _get_or_create_annual_row(db, user_id, day.year)
    month = _get_or_create_month_row(db, user_id, day)
    for row, key in [(year, "income" if pay else "investment"),
                     (month, "income_received" if pay else "amount_invested")]:
        revised = round(float(getattr(row, key) or 0) + amount, 2)
        if revised < 0:
            raise HTTPException(409, "This change conflicts with saved totals. Check the original entry.")
        setattr(row, key, revised)


@router.patch("/activity/{kind}/{entry_id}")
def amend_activity(
    kind: Literal["pay", "contribution", "withdrawal", "transfer"], entry_id: int,
    change: ActivityEdit, db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    """Move just the selected leg, keeping annual totals, months and return flows in sync."""
    lock_owner(db, user_id)
    if change.day > reporting_day():
        raise HTTPException(400, "Choose a date up to today.")
    amount = float(change.amount)
    flow = None
    if kind in {"pay", "contribution"}:
        row = db.query(TrackerEntry).filter_by(id=entry_id, user_id=user_id).with_for_update().first()
        pay = kind == "pay"
        date_key, amount_key = ("income_date", "income_amount") if pay else ("investment_date", "investment_amount")
        if not row or not getattr(row, date_key) or not getattr(row, amount_key):
            raise HTTPException(404, "Entry missing.")
        if not pay:
            flow = _entry_flow(db, user_id, row)
            if not flow or flow.amount != row.investment_amount or flow.effective_date != row.investment_date:
                raise HTTPException(409, "Cannot reconcile this funding record.")
        _rollup(db, user_id, getattr(row, date_key), -getattr(row, amount_key), pay)
        _rollup(db, user_id, change.day, amount, pay)
        setattr(row, date_key, change.day)
        setattr(row, amount_key, amount)
    else:
        flow = db.query(PortfolioCashFlow).filter_by(id=entry_id, user_id=user_id, flow_type=kind).first()
        if not flow:
            raise HTTPException(404, "Movement missing.")
    if flow:
        flow.amount, flow.effective_date = amount, change.day
    db.commit()
    return {"ok": True}


class OpeningEdit(BaseModel):
    month: date
    values: dict[str, Decimal] = Field(min_length=1)


@router.put("/openings")
def edit_openings(
    changes: List[OpeningEdit], db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    """Edit only explicitly changed cells in the legacy monthly history."""
    lock_owner(db, user_id)
    if len(changes) > 12 or len({item.month for item in changes}) != len(changes):
        raise HTTPException(422, "Provide up to twelve distinct months.")
    if any(item.month >= FORWARD_START for item in changes):
        raise HTTPException(422, "Openings from 2027 come from the previous UK closing valuation.")
    for item in changes:
        if item.month.day != 1 or item.month > reporting_day():
            raise HTTPException(422, "Use the first day of a month up to today.")
        row = db.query(MonthlyFinancialRecord).filter_by(user_id=user_id, period_date=item.month).first()
        if row is None:
            row = MonthlyFinancialRecord(user_id=user_id, period_date=item.month)
            db.add(row)
        details = dict(row.details or {})
        total = float(row.net_worth or 0)
        for name, val in item.values.items():
            if not name.strip() or not val.is_finite() or val < 0 or val > 1e11 or val != round(val, 2):
                raise HTTPException(422, "Use a non-negative balance in pounds and pence.")
            total += float(val) - float(details.get(name) or 0)
            details[name] = float(val)
        row.details = details
        row.net_worth = total
    db.commit()
    return {"ok": True}


class AnnualTotal(BaseModel):
    year: int = Field(ge=1900, lt=FORWARD_START.year)
    income: Decimal = Field(ge=0, max_digits=13, decimal_places=2)
    investment: Decimal = Field(ge=0, max_digits=13, decimal_places=2)


@router.put("/legacy-totals")
def edit_legacy_totals(
    values: List[AnnualTotal], db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    """Historical corrections do not imply a new, dated cash movement."""
    lock_owner(db, user_id)
    if len({item.year for item in values}) != len(values):
        raise HTTPException(422, "Provide one row per year.")
    for item in values:
        row = _get_or_create_annual_row(db, user_id, item.year)
        row.income = float(item.income)
        row.investment = float(item.investment)
    db.commit()
    return {"ok": True}
