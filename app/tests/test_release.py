"""Production boundaries, tested without a deployment or network connection."""
from types import SimpleNamespace

import pytest

from app.config import settings
from app.main import validate_render_runtime
from app.models import User


def test_shared_return_target_keeps_other_preferences(client, db, test_user_id):
    user = db.get(User, test_user_id)
    existing = {"other": {"opaque": "test"}, "worth_order_cash_v1": {"test": {}}}
    user.preferences = existing
    db.commit()
    path = "/goals/return-target"
    assert client.get(path).json() == {"percent": 10}
    for invalid in (0, -1, 101, True, "10"):
        assert client.put(path, json={"percent": invalid}).status_code == 422
    assert client.put(path, json={"percent": 12.5}).json() == {"percent": 12.5}
    assert client.get(path).json() == {"percent": 12.5}
    db.refresh(user)
    assert user.preferences == {**existing, "worth_return_target_percent": 12.5}


def test_health_exposes_short_commit_only(client, monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abcde0123456")
    assert client.get("/health").json() == {"status": "healthy", "release": "abcde012"}
    monkeypatch.setenv("RENDER_GIT_COMMIT", "value that is not a git hash")
    assert client.get("/health").json() == {"status": "healthy"}


@pytest.mark.parametrize("path", ["/banks", "/net-worth/widget", "/goals/return-target", "/scheduler/status"])
def test_production_token_cannot_override_personal_account(client, monkeypatch, path):
    assert client.get(path, headers={"Authorization": "Bearer incorrect"}).status_code == 401
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    assert client.get(path, headers={"X-User-Id": "2"}).status_code == 403
    monkeypatch.setattr(settings, "API_TOKEN", "")
    assert client.get(path, headers={"Authorization": "Bearer "}).status_code == 401


def test_invalid_render_runtime_refused_before_schema_setup():
    valid = dict(API_TOKEN="test", DATABASE_URL="postgresql://example.invalid", ENVIRONMENT="development")
    validate_render_runtime(SimpleNamespace(**valid))
    for bad in (dict(API_TOKEN=" "), dict(ENVIRONMENT="local"), dict(DATABASE_URL="sqlite:///:memory:")):
        with pytest.raises(RuntimeError):
            validate_render_runtime(SimpleNamespace(**{**valid, **bad}))
