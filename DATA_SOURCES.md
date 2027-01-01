# Valuations and investment returns

## How balances enter the reports

| Measure | Included amounts |
| --- | --- |
| Net worth | All tracked positions and all account cash |
| Unrealised profit | Current value of open positions less their cost. Both the numerator and the cost basis exclude cash. |
| Investment performance | All positions and broker cash. The standalone `Cash` balance holds the combined bank balance and is excluded. |

Edit a manual holding to replace its total units and cost. Add a purchase only
for additional units. A new position can use cost until its first quote. Keep
broker cash up to date if the purchase used cash already held at the broker.

Tracker records pay separately. Log new money on the day it enters the
investment accounts and withdrawals on the day it leaves. Trades funded from
existing broker cash and transfers between investments are internal. Recording
activity does not change bank balances or holdings. A planned purchase updates
holdings and records no deposit. Clients retry the same draft with the same
`entry_key`. The holding and its `planned_purchase_receipts` row commit together.

## UK calendar boundaries

The forward calculation begins on 1 January 2027. It needs a reliable
31 December 2026 closing valuation. Existing records are preserved. If the
release happens after the boundary, verify the stored opening, daily closes
and dated flows before relying on year-to-date results. The cutover date in
code cannot verify records captured by earlier software.

The enabled scheduler aims to run every five minutes. Local SQLite and test
runtimes leave it off. Timestamps are stored in UTC. Calendar boundaries use
`Europe/London` throughout the year.

- From 31 December, only complete scheduled valuations between 23:30 and
  midnight UK time can set that day's close. The most recent successful one
  wins. Manual graph captures and partial refreshes cannot replace it.
- A monthly opening is the preceding calendar day's close. The scheduler
  saves it once. A read can show that opening before it is saved. Visiting
  a page never sets an opening from a live valuation.
- Completed years from 2027 compare successive January openings. The current
  year compares its January opening with today's value. The monthly table
  compares consecutive openings. Earlier years keep their original method.

## Account balance comparisons

`GET /net-worth/dashboard-summary` returns `platforms[]` with `value`,
`month_change_amount`, `month_change_percent`, `year_change_amount` and
`year_change_percent`. Amounts are in GBP. An account's value includes its
broker cash. Subtract its opening balance, then divide that difference by the
opening balance and multiply by 100 for percentage growth. Deposits, withdrawals
and internal transfers all affect the receiving or sending account balance.
Only `portfolio_performance` measures investment returns after funding.

- Use the UK month's first day and 1 January as separate comparison dates.
  Through 2026, the openings are the corresponding saved tracker rows.
  From 2027 they share the validated closes used by portfolio returns.
- Check `month_change_available` and `year_change_available` independently.
  A missing or rejected annual opening yields null annual fields on each row.
  The existing month amount may default to zero when the month is unavailable.
  Hide it in that case. Old monthly rates retain the pre-2027 zero fallback.
- An account absent from an otherwise populated opening is treated as new.
  Zero or new accounts show their change in pounds without a yearly growth rate.
  A positive opening followed by a zero balance is a full loss of account value,
  which can simply mean the balance moved elsewhere. Account names identify
  rows. A rename cannot be distinguished from a new account in this view.
- Dashboard reads combine positions and cash via a user-scoped `UNION ALL`.
  This avoids repeating cash for accounts with multiple holdings. Openings and
  returns share one query for historical observations and one for dated flows.
  With valid openings, the dashboard uses three reads from 2027, or four
  through 2026 including the annual totals. A missing legacy tracker row can
  add a fallback lookup for legacy returns. See the [account tests](app/tests/test_account_changes.py).

## Return calculation

Both current periods use dated `PortfolioCashFlow` entries and the same daily
valuations. Gain in pounds equals closing value less opening value and deposits,
plus withdrawals. To measure percentage return, multiply each day's growth
factor and subtract one. Today's endpoint is the live investment value.

    daily factor = (closing value + withdrawals) / (previous close + deposits)

Deposits are treated as arriving at the start of their day and withdrawals
as leaving at the end. Tracker records dates only, so periods with cash flows
are marked estimated. Use Record activity for dated entries. Annual rollup
edits cannot reconstruct the actual dates of transactions.

A missing opening makes the comparison unavailable. At most three consecutive
missing intermediate closes can be bridged as an estimate when there is no
intervening flow. A missing close needed for a flow prevents compounding.
The gain in pounds can still be shown if the endpoints and flows are known.

## Refresh failures

Trading 212 requires a GBP account summary and portfolio data. Validate the
account identity, positions, cash and totals before replacing an account.
Each account refresh is independent. A failed quote keeps the last price.
An incomplete wallet lookup keeps the previous quantity. Check the scheduler
status for partial runs, failed symbols and the last recorded close. A manual
holding's quantity is only as current as the most recent manual edit.

## Net worth graph

| Range | Source and sampling |
| --- | --- |
| 24H | All intraday `NetWorthSnapshot` observations |
| 1W | Intraday observations sampled every six hours above 40 points |
| 1M, 3M | Intraday observations sampled daily above 60 points |
| YTD | `DailyNetWorthSnapshot` closes and today's latest observation until close |
| 6M, 1Y, Max | Permanent `MonthlyFinancialRecord` openings |

Intraday retention keeps every observation for 24 hours, then roughly one
every six hours for a week and one every twelve hours thereafter. The daily
and monthly records have separate storage.

## WORTH data contract

- Pay adds to take-home totals. An investment deposit updates gross investment totals and creates a linked contribution, keyed by the Tracker entry. A withdrawal reduces net funding and leaves gross deposits alone. A direct broker transfer stays internal. Annual edits through 2026 cannot establish dates. Use dated activity from 2027 onwards. A correction changes the entry and corresponding rollups, never the actual bank or broker balance.
- Use **Payday** for pay, **Investments** for deposits and withdrawals, and **Move money** between banks or between brokers. Editing a holding replaces its totals. The linked purchase route adds units and cost once for a given entry key. Neither action sends an order or posts a second deposit.
- The sole bank asset is platform_cash for Cash. The allocation under users.preferences.worth_cash_v1 starts unconfirmed. Confirm the split against the actual total. Savings rates, end dates and planned contributions are reminders. A switch or internal bank transfer does not add an asset.
- InvestEngine ISA and HL order cash equals awaiting shares plus other broker cash. Only the combined balance in platform_cash enters valuation. The marker in worth_order_cash_v1 is in pence. Update shares and reduce the awaiting portion when filled, preserving actual residual cash. These are two separate edits. Partial orders retain the unfilled amount. Unsettled transfers need manual reconciliation.
- Bank and order writes lock the owner and verify revision and expected total. Keep unrelated preferences intact. Only a positive waiting marker blocks legacy broker-cash replacement. The annual percentage target is worth_return_target_percent, default 10. Dated pound goals remain in goals. The dial colours only the earned portion above target red.
- Net worth change equals closing less opening net worth. Investment result in pounds plus other net change equals net worth change. Other net change is the residual, including spending, savings, bank interest and manual adjustments. It cannot identify the source of cash. Account rows show monthly and annual balance changes including flows.
- Example with synthetic amounts. Start with £1,000, gain £100, then deposit £1,000 on a flat day. The balance rises £1,100 and the investment result is £100. Daily factors are 1.10 and 1.00, so the return is 10%. Dividing the gain by all capital including the later deposit would show 5%. Cash already inside a broker is never a second contribution.
- Widget windows end at the latest intraday observation. Same-day manual balances can be newer. After midnight rely on the saved breakdown until the first refresh. Stale or partial valuations carry warnings. A suspected unmatched flow withholds current results. This is a heuristic, so still check statements. Widget windows crossing 2026 can use reconciled historical observations as estimates without rewriting reports. The `day` and `week_to_date` results use the same return calculation and warnings. The latter starts on the Monday of the UK capture week, using the previous Sunday’s close for the 0% baseline. The weekly series compounds daily rates through the capture day. Monday equals Today. Missing or suspect openings never fall back to a rolling comparison. The existing `week`, `previous_week` and `previous_week_end` fields retain their seven-day meanings for older clients.
- iOS 2.6 removed the estimate suffix on all widget faces. The API still reports status and reasons, including timing assumptions on funded days. An unconfirmed flow or an unavailable rate still suppresses the comparison. The week containing 1 January 2027 starts on 28 December 2026. The first wholly forward week starts on 4 January 2027.

## Source failures

InvestEngine quotes intentionally request the previous close. Other manual holdings use the ordinary quote path. A valid manual quantity still depends on owner updates. Trading 212 uses account-specific positions, GBP summary and cash. Validate identities, currency, totals and existing symbols before changing the account. A failed account keeps its previous observations. Inspect scheduler errors and credentials before any relink. Never clear saved holdings in response to an empty or incomplete feed.

See [forward return tests](app/tests/test_forward_returns.py), [cutover](app/tests/test_reporting_cutover.py), [pending orders](app/tests/test_pending_orders.py), [synchronisation](app/tests/test_sync_protection.py), [widget cases](app/tests/test_widget.py) and [end-to-end synthetic reporting](app/tests/test_worth_reporting_journey.py).
