"""Widget fixtures use synthetic balances and in-memory SQLite only."""
from datetime import date, datetime, time, timedelta, timezone

import pytest

from app.main import app
from app.models import DailyNetWorthSnapshot, PlatformCash, PortfolioCashFlow, User, NetWorthSnapshot
from app.utils.reporting import utc_start


ONE_DAY = timedelta(days=1)
BROKER = "InvestEngine ISA"


def close(db, day, value, *, bank=200, at=None, user=1):
    row = DailyNetWorthSnapshot(
        user_id=user, snapshot_date=day, total_amount=value + bank,
        assets_breakdown={BROKER: value, "Cash": bank},
        created_at=at or utc_start(day + ONE_DAY) - timedelta(minutes=5),
    )
    db.add(row)
    return row


def movement(db, day, amount, kind="contribution", **fields):
    db.add(PortfolioCashFlow(
        user_id=1, effective_date=day, amount=amount, flow_type=kind,
        created_at=utc_start(day) + timedelta(hours=10),
        source_platform=fields.get("source", BROKER if kind != "contribution" else "Barclays"),
        destination_platform=fields.get("target", "Barclays" if kind == "withdrawal" else BROKER),
    ))


def prepare(db, monkeypatch, day, value, stamp=None):
    monkeypatch.setattr("app.services.widget_service.reporting_day", lambda: day)
    when = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else datetime.combine(day, time(12, 30, 0, 123456), timezone.utc)
    observed = when.astimezone(timezone.utc).replace(tzinfo=None)
    monkeypatch.setattr("app.services.widget_service._now", lambda: when)
    monkeypatch.setattr(app.state, "scheduler_status", {"last_run": observed.isoformat()})
    db.add(NetWorthSnapshot(user_id=1, timestamp=observed, total_amount=value + 300,
                            assets_breakdown={BROKER: value, "Cash": 300}))
    cash = PlatformCash(user_id=1, platform=BROKER, cash_balance=value,
                        last_updated=utc_start(day) - ONE_DAY)
    db.add_all([cash, PlatformCash(user_id=1, platform="Cash", cash_balance=300)])
    return cash


def get(client):
    result = client.get('/net-worth/widget')
    assert result.status_code == 200, result.text
    assert result.headers['cache-control'] == 'private, no-store'
    return result.json()


def test_monday_resets_week_to_date_and_preserves_rolling_windows(client, db, monkeypatch, test_user_id):
    day = date(2027, 2, 8)
    prepare(db, monkeypatch, day, 1980)
    for age, value in enumerate([2200, 2200, 2200, 2200, 2200, 1100, 1000, 800], 1):
        close(db, day - age * ONE_DAY, value)
    movement(db, day - 5 * ONE_DAY, 1100)
    db.commit()
    result = get(client)
    assert result["as_of"] == "2027-02-08T12:30:00Z"
    assert result["frozen"] is False and result["stale"] is False
    assert result["net_worth"] == 2280 and result["portfolio"] == 1980
    assert result["day"]["points"] == pytest.approx([0, -10])
    assert result["day"]["amount"] == -220
    assert result["week_to_date"] == result["day"]
    assert result["week"]["amount"] == -120
    assert result["week"]["percent"] == pytest.approx(-1)
    assert result["week"]["points"] == pytest.approx([0, 10, 10, 10, 10, 10, 10, -1])
    assert result["previous_week"]["percent"] == pytest.approx(37.5)
    assert result["previous_week_end"] == "2027-02-07"
    for key in ("day", "week", "previous_week"):
        period = result[key]
        assert period["status"] == ("available" if key == "day" else "estimated")
        assert "offline_snapshot" not in period["reasons"]
        assert "legacy_daily" not in period["reasons"]
        assert period["points"][-1] == period["percent"]
        assert len(period["point_dates"]) == len(period["points"])
    assert db.query(DailyNetWorthSnapshot).count() == 8
    assert db.query(PortfolioCashFlow).count() == 1


def test_week_to_date_compounds_from_sunday_close_and_excludes_funding(client, db, monkeypatch, test_user_id):
    wednesday = date(2027, 2, 10)
    prepare(db, monkeypatch, wednesday, 1880)
    close(db, date(2027, 2, 7), 1000)
    movement(db, date(2027, 2, 7), 200)  # Already included in the opening.
    close(db, date(2027, 2, 8), 1100)
    movement(db, date(2027, 2, 9), 1100)
    close(db, date(2027, 2, 9), 2200)
    movement(db, wednesday, 100, "withdrawal")
    db.commit()
    result = get(client)
    assert result["day"]["amount"] == -220
    week = result["week_to_date"]
    assert week["amount"] == -120
    assert week["percent"] == pytest.approx(-1)
    assert week["point_dates"] == ["2027-02-07", "2027-02-08", "2027-02-09", "2027-02-10"]
    assert week["points"] == pytest.approx([0, 10, 10, -1])
    assert week["status"] == "estimated" and "dated_flows" in week["reasons"]


def test_sunday_includes_seven_days_until_first_uk_monday_capture(client, db, monkeypatch, test_user_id):
    sunday = date(2027, 7, 4)
    prepare(db, monkeypatch, sunday, 107, "2027-07-04T22:55:00Z")
    for age in range(1, 8):
        close(db, sunday - age * ONE_DAY, 107 - age)
    db.commit()
    result = get(client)
    week = result["week_to_date"]
    assert week == result["week"]
    assert week["points"] == pytest.approx(range(8))
    assert week["point_dates"][0] == "2027-06-27"
    assert week["point_dates"][-1] == "2027-07-04"
    monkeypatch.setattr("app.services.widget_service.reporting_day", lambda: sunday + ONE_DAY)
    stale = get(client)
    assert stale["stale"] and "stale_valuation" in stale["week_to_date"]["reasons"]
    assert stale["week_to_date"]["point_dates"] == week["point_dates"]


def test_uk_monday_starts_on_sunday_utc_in_summer(client, db, monkeypatch, test_user_id):
    monday = date(2027, 7, 5)
    prepare(db, monkeypatch, monday, 108, "2027-07-04T23:05:00Z")
    close(db, monday - ONE_DAY, 100)
    db.commit()
    result = get(client)
    assert result["week_to_date"] == result["day"]
    assert result["week_to_date"]["point_dates"] == ["2027-07-04", "2027-07-05"]
    assert result["week_to_date"]["points"] == pytest.approx([0, 8])


def test_week_crossing_cutover_keeps_legacy_warning_until_monday(client, db, monkeypatch, test_user_id):
    day = date(2027, 1, 1)
    prepare(db, monkeypatch, day, 105)
    for age in range(1, 6):
        close(db, day - age * ONE_DAY, 105 - age)
    db.commit()
    result = get(client)
    assert result["day"]["status"] == "available"
    week = result["week_to_date"]
    assert week["status"] == "estimated" and "legacy_daily" in week["reasons"]
    assert week["point_dates"][0] == "2026-12-27"
    assert week["points"] == pytest.approx(range(6))


@pytest.mark.parametrize("opening", ["missing", "outside_close_window"])
def test_invalid_sunday_does_not_fall_back_to_rolling_week(client, db, monkeypatch, test_user_id, opening):
    day = date(2027, 2, 10)
    prepare(db, monkeypatch, day, 110)
    for age in [1, 2, 4, 5, 6, 7, 8]:
        close(db, day - age * ONE_DAY, 100)
    if opening == "outside_close_window":
        close(db, day - 3 * ONE_DAY, 100, at=datetime(2027, 2, 7, 11, 30))
    db.commit()
    result = get(client)
    assert result["day"]["amount"] == result["week"]["amount"] == 10
    week = result["week_to_date"]
    assert week["status"] == "unavailable" and "missing_opening" in week["reasons"]
    assert week["amount"] is week["percent"] is None
    assert week["points"] == week["point_dates"] == []


def test_same_day_pending_order_does_not_appear_as_loss(client, db, monkeypatch, test_user_id):
    day = date(2026, 12, 31)
    # A small gain and a balance check before the deposit are insufficient.
    cash = prepare(db, monkeypatch, day, 1025)
    cash.last_updated = datetime(2026, 12, 31, 8)
    for age in range(1, 9):
        close(db, day - age * ONE_DAY, 1020, at=datetime.combine(day - age * ONE_DAY, time(0, 1)))
    movement(db, day, 880)
    db.commit()
    unconfirmed = get(client)
    assert unconfirmed["previous_week"]["percent"] == 0
    assert "legacy_daily" in unconfirmed["previous_week"]["reasons"]
    for key in ("day", "week", "week_to_date"):
        result = unconfirmed[key]
        assert result["amount"] is result["percent"] is None
        assert result["points"] == [] and "unverified_flow" in result["reasons"]
    # The local 11am valuation is corrected in the afternoon. A genuine £20
    # position loss remains after the deposit is reflected at the broker.
    cash.cash_balance = 1880
    cash.last_updated = datetime(2026, 12, 31, 16, 45)
    db.commit()
    for key in ("day", "week", "week_to_date"):
        result = get(client)[key]
        assert result["amount"] == -20
        assert result["percent"] == pytest.approx(-20 / 1900 * 100)
        assert "legacy_daily" in result["reasons"] and "unverified_flow" not in result["reasons"]


def test_london_date_in_summer_and_frozen_after_midnight(client, db, monkeypatch, test_user_id):
    day = date(2027, 7, 2)
    prepare(db, monkeypatch, day, 100, "2027-07-01T23:05:00Z")
    close(db, day - ONE_DAY, 110)
    movement(db, day, 10, "withdrawal")
    db.commit()
    result = get(client)
    assert result["day"]["amount"] == result["day"]["percent"] == 0
    assert result["day"]["point_dates"] == ["2027-07-01", "2027-07-02"]
    assert result["stale"] is False
    monkeypatch.setattr("app.services.widget_service.reporting_day", lambda: day + ONE_DAY)
    stale_day = get(client)
    assert stale_day["stale"] and stale_day["day"]["amount"] == result["day"]["amount"]
    assert "stale_valuation" in stale_day["day"]["reasons"]
    movement(db, day + ONE_DAY, 5)
    db.commit()
    stale = get(client)
    assert stale["stale"] and stale["day"]["amount"] is None
    assert "post_snapshot_activity" in stale["week"]["reasons"]


def test_daytime_december_row_cannot_become_january_opening(client, db, monkeypatch, test_user_id):
    day = date(2027, 1, 1)
    prepare(db, monkeypatch, day, 100)
    close(db, day - ONE_DAY, 100, at=datetime(2026, 12, 31, 11, 37))
    db.commit()
    widget = get(client)
    assert "missing_opening" in widget["day"]["reasons"]
    assert widget["day"]["percent"] is widget["day"]["amount"] is None
    assert widget["previous_week"]["percent"] is None
    assert "missing_current" in widget["previous_week"]["reasons"]


def test_missed_closes_skip_points_without_fabricating_zeroes(client, db, monkeypatch, test_user_id):
    day = date(2027, 3, 9)
    prepare(db, monkeypatch, day, 105)
    for age in [1, 2, 4, 5, 6, 7]:
        close(db, day - age * ONE_DAY, 100)
    db.commit()
    week = get(client)["week"]
    assert week["percent"] == pytest.approx(5)
    assert "daily_gap" in week["reasons"] and len(week["points"]) == 7
    assert (day - 3 * ONE_DAY).isoformat() not in week["point_dates"]
    movement(db, day - 3 * ONE_DAY, 2)
    db.commit()
    week = get(client)["week"]
    assert week["amount"] == 3 and week["percent"] is None and not week["points"]
    assert "missing_flow_close" in week["reasons"]


def test_internal_transfer_and_other_users_are_excluded(client, db, monkeypatch, test_user_id):
    day = date(2027, 1, 8)
    prepare(db, monkeypatch, day, 500)
    db.add(PlatformCash(user_id=1, platform="Trading212 ISA", cash_balance=500))
    previous = close(db, day - ONE_DAY, 0)
    previous.assets_breakdown = {"Trading212 ISA": 1000, "Cash": 200}
    previous.total_amount = 1200
    movement(db, day, 500, "transfer", source="Trading212 ISA")
    db.add(User(id=2, email="test2@example.invalid"))
    db.add(PlatformCash(user_id=2, platform=BROKER, cash_balance=5000))
    close(db, day - ONE_DAY, 10000, user=2)
    db.add(PortfolioCashFlow(user_id=2, effective_date=day, amount=5000, flow_type="withdrawal"))
    db.commit()
    result = get(client)
    assert result["net_worth"] == 1300
    assert result["day"]["amount"] == result["day"]["percent"] == 0


def test_no_invented_as_of_for_missing_capture(client, db, test_user_id):
    db.get(User, test_user_id).preferences = {"snapshot_created_at": "2026-12-31T00:00:00Z"}
    db.commit()
    assert client.get("/net-worth/widget").status_code == 409


@pytest.mark.parametrize("status", [
    {}, {"last_run": "2027-01-05T12:14:59"},
    {"last_run": "2027-01-05T12:30:00", "last_error": "price refresh partial"},
])
def test_stale_or_partial_prices_are_not_live(client, db, test_user_id, monkeypatch, status):
    day = date(2027, 1, 5)
    prepare(db, monkeypatch, day, 160)
    close(db, day - ONE_DAY, 150)
    db.commit()
    monkeypatch.setattr(app.state, "scheduler_status", status)
    stale = get(client)
    assert stale["stale"] and not stale["frozen"]
    assert stale["day"]["status"] == "estimated"
    assert "stale_valuation" in stale["day"]["reasons"]
    assert ("partial_refresh" in stale["day"]["reasons"]) == bool(status.get("last_error"))
