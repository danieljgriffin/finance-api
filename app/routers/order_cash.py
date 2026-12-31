"""Reserved order money is a component of the broker's existing cash balance.

Only platform_cash is valued. The marker in preferences is informational.
Changing the split never posts a deposit, moves bank money or edits shares.
"""
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, get_args

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator
from sqlalchemy import and_
from app.services.user_state import lock_owner
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import get_current_user_id
from app.models import PlatformCash, User


router = APIRouter()
KEY = "worth_order_cash_v1"
ManualBroker = Literal["InvestEngine ISA", "HL Stocks & Shares LISA"]
BROKERS = get_args(ManualBroker)
Money = Annotated[Decimal, Field(ge=0, decimal_places=2, max_digits=13, allow_inf_nan=False)]
_money = TypeAdapter(Money)


class CashSplit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    platform: ManualBroker
    total: Money
    waiting: Money
    revision: int = Field(ge=0, strict=True)
    expected_total: Money

    @model_validator(mode="after")
    def check_split(self):
        if self.waiting > self.total:
            raise ValueError("Cash awaiting shares must be included in total broker cash.")
        return self


class BrokerCash(BaseModel):
    platform: ManualBroker
    total: float
    waiting: float
    revision: int


def _view(user, platform, row):
    details = (user.preferences or {}).get(KEY, {}).get(platform, {})
    return BrokerCash(
        platform=platform, total=row.cash_balance if row else 0,
        waiting=details.get("waiting_pence", 0) / 100,
        revision=details.get("revision", 0),
    )


def _revise(user, platform, waiting_pence):
    prefs = user.preferences or {}
    state = dict(prefs.get(KEY, {}))
    state[platform] = {
        "waiting_pence": waiting_pence,
        "revision": state.get(platform, {}).get("revision", 0) + 1,
    }
    user.preferences = {**prefs, KEY: state}


def guard_legacy_change(db, user_id, *names, cash_total=None):
    """Protect the marker on older cash writes, renames, merges and deletions.

    The existing endpoint commits this revision and its own edits together.
    """
    user = lock_owner(db, user_id)
    affected = set(names).intersection(BROKERS)
    if not affected:
        return
    if any(_view(user, name, None).waiting for name in affected):
        raise HTTPException(409, "Reconcile the cash awaiting shares in this broker account first.")
    if cash_total is not None:
        try:
            _money.validate_python(cash_total)
        except ValueError as exc:
            raise HTTPException(422, "Enter non-negative broker cash in pounds and pence.") from exc
    for name in affected:
        _revise(user, name, 0)


@router.get("/order-cash", response_model=list[BrokerCash])
def get_order_cash(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)):
    # Read the two parts in one statement to avoid mixed revisions.
    records = db.query(User, PlatformCash).outerjoin(PlatformCash, and_(
        PlatformCash.user_id == User.id, PlatformCash.platform.in_(BROKERS),
    )).filter(User.id == user_id).populate_existing().all()
    if not records:
        raise HTTPException(404, "Account unavailable.")
    rows = {row.platform: row for _, row in records if row}
    return [_view(records[0][0], name, rows.get(name)) for name in BROKERS]


@router.put("/order-cash", response_model=BrokerCash)
def set_order_cash(
    change: CashSplit, db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id),
):
    user = lock_owner(db, user_id)
    row = db.query(PlatformCash).filter_by(
        user_id=user_id, platform=change.platform,
    ).populate_existing().with_for_update().one_or_none()
    current = _view(user, change.platform, row)
    if change.revision != current.revision or change.expected_total != Decimal(str(current.total)):
        raise HTTPException(409, "Broker cash changed. Refresh and check the latest amounts.")
    if row is None:
        row = PlatformCash(user_id=user_id, platform=change.platform)
        db.add(row)
    row.cash_balance = float(change.total)
    row.last_updated = datetime.utcnow()
    _revise(user, change.platform, int(change.waiting * 100))
    result = _view(user, change.platform, row)
    db.commit()
    return result
