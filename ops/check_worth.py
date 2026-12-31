"""Read-only production checks for WORTH. No owner details or money in output."""
import argparse
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

import psycopg2
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

API = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(API))
# Pure calculation modules only. Importing app.main could create tables.
from app.services.portfolio_returns import FORWARD_START, ONE_DAY, closing_portfolio_value


def check(cursor, year, now):
    today = now.astimezone(ZoneInfo("Europe/London")).date()
    start = date(year, 1, 1)
    end = date(year + 1, 1, 1)
    opening = start - ONE_DAY
    cursor.execute("""SELECT snapshot_date,created_at,total_amount,assets_breakdown
                      FROM daily_net_worth_snapshots
                      WHERE user_id=1 AND snapshot_date BETWEEN %s AND %s""", (opening, end - ONE_DAY))
    closes = {d: (total, accounts) for d, t, total, accounts in cursor
              if closing_portfolio_value(d, t, total, accounts) is not None}
    missing, day = [], start
    while day < min(end, today):
        if day not in closes:
            missing.append(day.isoformat())
        day += ONE_DAY
    print("Opening", opening, "valid" if opening in closes else "pending" if today <= opening else "missing or invalid")
    print("Completed days without valid close", len(missing), *missing[:10])
    # The dashboard derives openings from prior closes. A cache discrepancy
    # warrants inspection even when the dashboard can show the right result.
    cursor.execute("""SELECT period_date,net_worth,details FROM monthly_financial_records
                      WHERE user_id=1 AND period_date>=%s AND period_date<%s AND period_date<=%s""",
                   (start, end, today))
    saved = {d: (total, accounts) for d, total, accounts in cursor}
    expected = {d + ONE_DAY: values for d, values in closes.items()
                if (d + ONE_DAY).day == 1 and d < today and d + ONE_DAY < end}
    conflicts = sum(saved[d] != expected.get(d) for d in saved)
    print("Monthly opening cache conflicts", conflicts, "uncached", len(expected.keys() - saved.keys()))
    cursor.execute("""SELECT MAX(timestamp) FROM net_worth_snapshots WHERE user_id=1""")
    last, = cursor.fetchone()
    fresh = last is not None and 0 <= (now - last.replace(tzinfo=timezone.utc)).total_seconds() <= 900
    print("Last intraday observation UTC", last, "recent" if fresh else "check scheduler")
    cursor.execute("""SELECT entry_key,investment_date,investment_amount,destination_platform
                      FROM tracker_entries WHERE user_id=1 AND investment_amount>0
                      AND investment_date>=%s AND investment_date<%s""", (start, end))
    entries = {"tracker_entry:" + key + ":investment": (day, amount, platform)
               for key, day, amount, platform in cursor}
    cursor.execute("""SELECT event_key,id,effective_date,amount,destination_platform
                      FROM portfolio_cash_flows WHERE user_id=1 AND flow_type='contribution'
                      AND effective_date>=%s AND effective_date<%s""", (start, end))
    flows = {key or ("unlinked", pk): (day, amount, platform) for key, pk, day, amount, platform in cursor}
    mismatch = sum(entries.get(k) != flows.get(k) for k in entries.keys() | flows.keys())
    cursor.execute("SELECT investment FROM income_data WHERE user_id=1 AND year=%s", (str(year),))
    annual = Decimal(str((cursor.fetchone() or (0,))[0] or 0))
    gross = sum(Decimal(str(item[1])) for item in flows.values())
    matches = round(annual, 2) == round(gross, 2)
    print("Unmatched contribution keys", mismatch, "gross deposits match annual total", matches)
    cursor.execute("""SELECT preferences->'worth_order_cash_v1', preferences->'worth_cash_v1'
                      FROM users WHERE id=1""")
    reserved, banks = cursor.fetchone()
    cursor.execute("SELECT platform,cash_balance FROM platform_cash WHERE user_id=1")
    cash = {name:round(value * 100) for name, value in cursor}
    issues = sum(not 0 <= row["waiting_pence"] <= cash.get(name, 0)
                 for name,row in (reserved or {}).items())
    print("Invalid pending cash markers", issues)
    active = [a for a in (banks or {}).get("accounts",[]) if not a["archived"]]
    confirmed = bool(active) and all(a["balance"] is not None for a in active)
    bank_issue = confirmed and sum(round(a["balance"] * 100) for a in active) != cash.get("Cash",0)
    print("Bank split", "mismatch" if bank_issue else "reconciled" if confirmed else "unconfirmed")
    return int(bool(missing or conflicts or mismatch or issues or bank_issue or not matches or not fresh
                    or (today > opening and opening not in closes)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("year", type=int)
    args = parser.parse_args()
    if not FORWARD_START.year <= args.year <= 9998:
        parser.error("Choose a year from 2027 onwards.")
    uri = dotenv_values(API / ".env").get("DATABASE_URL")
    if not uri or not (make_url(uri).host or "").endswith(".neon.tech"):
        parser.error("Expected the project's configured Neon database.")
    with closing(psycopg2.connect(uri, connect_timeout=10, application_name="worth_read_only")) as db:
        db.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with db.cursor() as cursor:
            cursor.execute("SHOW transaction_read_only")
            if cursor.fetchone()[0] != "on":
                raise RuntimeError("Read-only mode unavailable.")
            result = check(cursor, args.year, datetime.now(timezone.utc))
        db.rollback()
    return result


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except psycopg2.Error as exc:
        raise SystemExit("Database check failed. " + type(exc).__name__) from None
