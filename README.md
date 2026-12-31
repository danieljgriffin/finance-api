# WORTH · production API

This is a personal, single-owner FastAPI service. The Next.js web app authenticates the browser and proxies requests to this service. The iPhone presents that web app with native navigation and widgets. The API alone reads and writes the Neon Postgres database. [Reporting rules](DATA_SOURCES.md) describe the money calculations.

## First checks

1. Compare the deployed GitHub revision with the eight characters returned by `GET /health`. This public route checks the process only. The web app exposes its own revision on the sign-in response in `X-Worth-Release`.
2. With owner authentication, examine `GET /scheduler/status`. Check the latest run, status, failed symbols, stale count, last successful quote update and last valid daily close. A restart resets these process-local fields. Wait for the next five-minute cycle. A partial run can still update some accounts.
3. Compare `/net-worth/dashboard-summary`, `/holdings/portfolio`, `/banks`, `/holdings/order-cash` and `/net-worth/widget`. The widget portfolio excludes the bank aggregate. The portfolio endpoint's overall total includes it. Manual orders must appear once and only once.
4. For a missing return, inspect each period's reasons and the preceding close. Check timestamps in UK time, per-account values, the sum against the total and dated flows. A missing return can coexist with a known pound result. Never create a closing value from a later quote.
5. A 401 at the browser proxy usually needs web sign-in. For an authenticated request rejected upstream, compare Render's API token configuration across services without logging it. A 409 on a balance means reload before submitting again. Check existing Activity entries before retrying a submission.

## Release on 31 December 2026

The WORTH release added the two tables in [the migration](migrations/20261231_worth.sql), deployed API `ef1f4e6c` and web `e9d8dae4`, then installed iOS `6babab18` (2.0 build 3). The previous code revisions were `861803e1`, `44b36c84` and `2cc68238` respectively. The first API build `f1900733` lacked the Linux HTML cleaner and failed at import. Avoid that revision for rollback. Documentation-only commits may follow the live revisions.

The 17:05 UTC cycle completed with both Trading 212 feeds and no missing prices. It was an intraday observation. Verify the 31 December closing observation after midnight UK time. The five-minute job schedules quotes and Trading 212. Wallet quantities update separately through connection or an explicit wallet sync. Manual broker quantities, order cash, dated Tracker entries and bank balances still require owner reconciliation. No historical recalculation or preview database import was part of the release.

Run `.venv/bin/python ops/check_worth.py 2027` from this directory against the configured Neon database. The [checker](ops/check_worth.py) uses a read-only transaction, avoids application startup, and never prints amounts or credentials. It checks daily boundaries, monthly opening cache agreement, recent observations, contribution links, gross investment totals and cash consistency. A missing cache row can be transient. A missing or invalid opening after the boundary, conflicting cache, incomplete coverage or stale observation needs investigation. A confirmed bank split must match combined Cash. An unconfirmed split is informational. An all-clear cannot verify external statements, actual share fills or events missing in both ledgers.

## Source map

| Path | Responsibility |
| --- | --- |
| [app/main.py](app/main.py), [dependencies](app/dependencies.py) | Startup, authentication, single owner scope, scheduler, health. |
| [models](app/models.py), [database](app/database.py) | SQLAlchemy tables and request-scoped sessions. |
| [cashflow](app/routers/cashflow.py) | Pay, funding, withdrawals, transfers, corrections, rollups and legacy history. |
| [banks](app/routers/banks.py), [order cash](app/routers/order_cash.py), [owner locks](app/services/user_state.py) | Combined bank balance, manual account allocation, pending orders and write coordination. |
| [holdings](app/services/holdings_service.py), [Trading 212](app/services/trading212_service.py), [quotes](app/utils/price_fetcher.py), [wallets](app/services/crypto_service.py) | Ingestion, validation and open cost basis. |
| [analytics](app/services/analytics_service.py), [UK clock](app/utils/reporting.py) | Intraday retention, validated daily closes and monthly openings. |
| [net worth](app/services/net_worth_service.py), [returns](app/services/portfolio_returns.py), [widgets](app/services/widget_service.py) | Valuation and reporting from the same records. |
| [goals](app/routers/goals.py), [finance plan](app/routers/finance_plan.py), [monthly plans](app/routers/monthly_plan.py) | Dated pound goals, annual return target, planned spending, investment allocations and linked purchase receipts. |

## Deployment and recovery

The production service is `finance-api-snqw.onrender.com`. Use the connected GitHub main branch. Build with `pip install -r requirements.txt`. Run one Uvicorn worker with `uvicorn app.main:app --host 0.0.0.0 --port $PORT`. Each process runs its own scheduler. Keep one active scheduler and a service that stays awake through the UK close.

Keep `DATABASE_URL`, `SECRET_KEY` and `PERSONAL_API_TOKEN` in private service configuration. The web service needs the matching API token and its own separate web password. Changing the encryption secret without migrating existing Trading 212 credentials breaks their decryption. Use a production environment and leave `ENABLE_SCHEDULER` enabled. Never publish a .env file, personal snapshot, scheduler log, key, cookie, user preferences dump or device configuration.

The [31 December 2026 SQL migration](migrations/20261231_worth.sql) adds two tables. Test on a temporary branch first. The API also uses create_all for absent tables. It cannot repair incompatible columns. Deploy schema, API, web, then phone. Confirm the live commit, authentication, scheduler and connections after each release. For rollback, return clients and services to compatible known-good builds. Leave additive tables intact. Review cash awaiting shares, split bank balances and new flows before using an older writer. Restore data separately only if necessary, first to an isolated branch for comparison. Do not blindly restore a whole database over newer entries.

## Tests

On Linux use the complete requirements file. Trafilatura imports `lxml.html.clean`, a separate [distribution](https://pypi.org/project/lxml-html-clean/) with modern lxml. The macOS version of Trafilatura pins an older lxml, so a local import alone cannot verify the Linux dependency set. If Uvicorn exits before health checks, inspect the last traceback line in Render's deploy log.

Use Python in the project virtual environment. From this directory run `python -m pytest app/tests -q`. The test fixture selects in-memory SQLite before importing the app, disables scheduling and sets synthetic credentials. Older root-level scripts include manual repairs and live calls. Do not run them as a test suite. A normal app startup can create tables, seed an owner and run scheduled synchronisation. Use an explicitly isolated database and disable the scheduler for experiments.
