"""Transaction-scoped coordination for a user's shared JSON and observed balances."""
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import User


def lock_owner(db: Session, user_id: int) -> User:
    """Lock in user → balance/holding order, matching the Trading 212 importer.

    PostgreSQL's row lock and populate_existing prevent stale JSON copies in
    concurrent sessions replacing unrelated preferences or encrypted credentials.
    SQLite ignores FOR UPDATE, so test sessions acquire their write intent first.
    Never commit inside this helper.
    """
    if db.get_bind().dialect.name == "sqlite" and not db.connection().connection.driver_connection.in_transaction:
        db.execute(text("BEGIN IMMEDIATE"))
    user = db.query(User).filter_by(id=user_id).populate_existing().with_for_update().one_or_none()
    if user is None:
        raise HTTPException(404, "Account unavailable.")
    if user.preferences is not None and not isinstance(user.preferences, dict):
        raise HTTPException(409, "Account preferences are unreadable. Saved data was kept.")
    return user
