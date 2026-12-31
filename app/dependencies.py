"""The personal API token scopes access to the owner's account only."""
from typing import Optional

from fastapi import Header, HTTPException

from app.config import settings


def get_current_user_id(x_user_id: Optional[str] = Header(None)) -> int:
    if x_user_id is None or x_user_id == "1":
        return 1
    if settings.ENVIRONMENT == "testing" and settings.DATABASE_URL.startswith("sqlite"):
        # Synthetic multi-user fixtures check query scoping independently of auth.
        try:
            return int(x_user_id)
        except ValueError as exc:
            raise HTTPException(400, "Invalid X-User-ID header") from exc
    raise HTTPException(403, "Account unavailable.")
