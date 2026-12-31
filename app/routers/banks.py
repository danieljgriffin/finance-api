"""Manual bank accounts backed by the single Cash platform."""

from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Annotated, Literal, Union, Optional
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from app.services.user_state import lock_owner
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import get_current_user_id
from app.models import PlatformCash, User
from app.utils.reporting import reporting_day

router = APIRouter(prefix="/banks", tags=["bank balances"])
KEY = "worth_cash_v1"
Money = Annotated[Decimal, Field(ge=0, max_digits=13, decimal_places=2)]


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(ge=0)
    expected_total: Decimal = Field(decimal_places=2)


class Confirm(Change):
    kind: Literal["balances"]
    balances: dict[str, Money]
    accept_difference: bool = False


class Transfer(Change):
    kind: Literal["transfer"]
    source: str
    destination: str
    amount: Money
    effective_date: date


class AccountDetails(Change):
    name: str = Field(min_length=1, max_length=50)
    rate: Optional[Annotated[Decimal, Field(ge=0, le=100, decimal_places=3)]] = None
    ends: Optional[date] = None
    monthly: Money = Decimal(0)


class Add(AccountDetails):
    kind: Literal["add"]
    switch_from: Optional[str] = None


class Edit(AccountDetails):
    kind: Literal["edit"]
    account_id: str


class Archive(Change):
    kind: Literal["archive"]
    account_id: str


def pennies(value) -> int:
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _initial():
    # Only the names and the savings plan are known until the first confirmation.
    return {
        "accounts": [
            dict(id="barclays", name="Barclays", rate=None, ends=None, monthly=0,
                 balance=None, confirmed=None, archived=False),
            dict(id="chase", name="Chase", rate=6.5, ends=None, monthly=300,
                 balance=None, confirmed=None, archived=False),
        ],
        "history": [],
        "revision": 0,
    }


def _load(db, user_id, *, write=False):
    user = lock_owner(db, user_id) if write else db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Account unavailable.")
    balance = db.query(PlatformCash).filter_by(user_id=user_id, platform="Cash")
    if write:
        balance = balance.populate_existing().with_for_update()
    row = balance.one_or_none()
    state = deepcopy((user.preferences or {}).get(KEY) or _initial())
    return user, row, state


def _view(state, row):
    total = pennies(row.cash_balance or 0) if row else 0
    active = [a for a in state["accounts"] if not a["archived"]]
    confirmed = all(a["balance"] is not None for a in active)
    mismatch = confirmed and sum(pennies(a["balance"]) for a in active) != total
    return {
        **state, "total": total / 100, "ready": confirmed and not mismatch,
        "mismatch": mismatch, "today": reporting_day().isoformat(),
    }


@router.get("")
def get_banks(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)):
    _, row, state = _load(db, user_id)
    return _view(state, row)


@router.post("")
def change_banks(
    change: Annotated[Union[Confirm, Transfer, Add, Edit, Archive], Body(discriminator="kind")],
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    # Serialize the read/modify/write, including the check against edits made in Portfolio.
    user, row, state = _load(db, user_id, write=True)
    view = _view(state, row)
    total = pennies(view["total"])
    if change.revision != state["revision"] or pennies(change.expected_total) != total:
        raise HTTPException(409, "Cash has changed. Refresh and check the latest balances.")

    active = {a["id"]: a for a in state["accounts"] if not a["archived"]}
    today = view["today"]
    event = dict(id=uuid4().hex, date=today, kind=change.kind, from_name="", to_name="",
                 amount=0, previous_total=view["total"])

    def account(account_id):
        if account_id not in active:
            raise HTTPException(400, "Choose an active bank account.")
        return active[account_id]

    def require_split():
        if not view["ready"]:
            raise HTTPException(400, "Confirm the bank balances before moving money.")

    if isinstance(change, Confirm):
        if change.balances.keys() != active.keys():
            raise HTTPException(400, "Confirm a balance for each open bank account.")
        combined = sum(pennies(v) for v in change.balances.values())
        if combined != total and not change.accept_difference:
            raise HTTPException(400, "Confirm the difference from the current Cash total.")
        for key, value in change.balances.items():
            active[key].update(balance=float(value), confirmed=today)
        if row is None:
            row = PlatformCash(user_id=user_id, platform="Cash")
            db.add(row)
        row.cash_balance = combined / 100
        row.last_updated = datetime.utcnow()
        event.update(amount=(combined - total) / 100)

    elif isinstance(change, Transfer):
        require_split()
        src, dst = account(change.source), account(change.destination)
        if src is dst:
            raise HTTPException(400, "Choose two different accounts.")
        amount = pennies(change.amount)
        if not 0 < amount <= pennies(src["balance"]):
            raise HTTPException(400, "Enter a positive amount within the source balance.")
        if change.effective_date > reporting_day():
            raise HTTPException(400, "Record the transfer only after it has happened.")
        if change.effective_date.isoformat() < max(src["confirmed"], dst["confirmed"]):
            raise HTTPException(400, "This predates a confirmed balance. Check balances instead.")
        src["balance"] = (pennies(src["balance"]) - amount) / 100
        dst["balance"] = (pennies(dst["balance"]) + amount) / 100
        event.update(date=change.effective_date.isoformat(), from_name=src["name"],
                     to_name=dst["name"], amount=amount / 100)

    elif isinstance(change, AccountDetails):
        if any(a["name"].casefold() == change.name.casefold()
               for a in active.values() if not isinstance(change, Edit) or a["id"] != change.account_id):
            raise HTTPException(400, "An open account already has this name.")
        if isinstance(change, Edit):
            target = account(change.account_id)
            event.update(from_name=target["name"])
        else:
            target = dict(id=uuid4().hex, balance=0, archived=False, confirmed=today)
            if change.switch_from:
                require_split()
                previous = account(change.switch_from)
                target.update(balance=previous["balance"])
                event.update(kind="switch", from_name=previous["name"], amount=previous["balance"])
                previous.update(balance=0, archived=True, confirmed=today)
            state["accounts"].append(target)
        target.update(name=change.name, rate=float(change.rate) if change.rate is not None else None,
                      ends=change.ends.isoformat() if change.ends else None, monthly=float(change.monthly))
        event.update(to_name=change.name)

    elif isinstance(change, Archive):
        target = account(change.account_id)
        if target["balance"] != 0 or len(active) <= 1:
            raise HTTPException(400, "Only empty accounts can be archived. Keep one account open.")
        target.update(archived=True)
        event.update(from_name=target["name"])

    # Bank transfers and account switches don't post to income, broker flows or net worth.
    state["revision"] += 1
    event["accounts"] = deepcopy([a for a in state["accounts"] if not a["archived"]])
    event["total"] = _view(state, row)["total"]
    state["history"].insert(0, event)
    user.preferences = {**(user.preferences or {}), KEY: state}
    response = _view(state, row)
    db.commit()
    return response
