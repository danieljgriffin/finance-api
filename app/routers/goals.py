from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List
from app.database import get_db
from app.dependencies import get_current_user_id
from app.models import Goal, User
from app.services.user_state import lock_owner
from pydantic import BaseModel, ConfigDict, Field
from app.schemas import GoalCreate, Goal as GoalSchema
from datetime import datetime, date

router = APIRouter(
    prefix="/goals",
    tags=["goals"]
)


RETURN_TARGET = "worth_return_target_percent"


class ReturnTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    percent: float = Field(ge=.1, le=100, allow_inf_nan=False, strict=True)


@router.get("/return-target", response_model=ReturnTarget)
def read_return_target(db: Session = Depends(get_db), user_id: int = Depends(get_current_user_id)):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Account unavailable.")
    return ReturnTarget(percent=(user.preferences or {}).get(RETURN_TARGET, 10))


@router.put("/return-target", response_model=ReturnTarget)
def save_return_target(change: ReturnTarget, db: Session = Depends(get_db),
                       user_id: int = Depends(get_current_user_id)):
    user = lock_owner(db, user_id)
    user.preferences = {**(user.preferences or {}), RETURN_TARGET: change.percent}
    db.commit()
    return change


@router.get("/", response_model=List[GoalSchema])
def get_goals(
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    return db.query(Goal).filter(Goal.user_id == user_id).all()

@router.post("/", response_model=GoalSchema)
def create_goal(
    goal: GoalCreate,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    # If this goal is set to primary, unset others for this user
    if goal.is_primary:
        db.query(Goal).filter(
            Goal.user_id == user_id,
            Goal.is_primary == True
        ).update({"is_primary": False})

    db_goal = Goal(
        user_id=user_id,
        title=goal.title,
        description=goal.description,
        target_amount=goal.target_amount,
        target_date=goal.target_date,
        status=goal.status,
        is_primary=goal.is_primary
    )
    db.add(db_goal)
    db.commit()
    db.refresh(db_goal)
    return db_goal

@router.patch("/{goal_id}", response_model=GoalSchema)
def update_goal(
    goal_id: int,
    updates: dict,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    db_goal = db.query(Goal).filter(Goal.id == goal_id, Goal.user_id == user_id).first()
    if not db_goal:
        raise HTTPException(status_code=404, detail="Goal not found")
    
    for key, value in updates.items():
        if key not in GoalCreate.model_fields:
            continue
        if key == "target_date":
            try:
                value = date.fromisoformat(value)
            except (ValueError, TypeError) as exc:
                raise HTTPException(422, "Invalid target date") from exc
        if key == "status":
             # If moving to completed state from non-completed
             status_upper = value.upper() if isinstance(value, str) else value
             current_status_upper = db_goal.status.upper() if isinstance(db_goal.status, str) else db_goal.status
             
             if status_upper in ["ACHIEVED", "COMPLETED"] and current_status_upper not in ["ACHIEVED", "COMPLETED"]:
                 if not db_goal.completed_date: # Only set if null
                     db_goal.completed_date = datetime.utcnow().date()
             # If moving back to active
             elif status_upper == "ACTIVE":
                 db_goal.completed_date = None
        
        if hasattr(db_goal, key):
            setattr(db_goal, key, value)
            
    # If is_primary is being set to True, unset others
    if updates.get("is_primary") is True:
        db.query(Goal).filter(
            Goal.user_id == user_id,
            Goal.is_primary == True,
            Goal.id != goal_id # Ensure we don't unset the one we just set (though update happens after so safe)
        ).update({"is_primary": False})
    
    db_goal.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(db_goal)
    return db_goal

@router.delete("/{goal_id}", status_code=204)
def delete_goal(
    goal_id: int,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id)
):
    db_goal = db.query(Goal).filter(Goal.id == goal_id, Goal.user_id == user_id).first()
    if not db_goal:
        raise HTTPException(status_code=404, detail="Goal not found")
    
    db.delete(db_goal)
    db.commit()
    return None
