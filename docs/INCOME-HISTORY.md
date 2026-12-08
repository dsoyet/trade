# Account income ledger

The Binance Portfolio Margin USDⓈ-M gateway synchronizes its signed income endpoint for the whole account. Open positions, contract caches, and trade tracking do not determine coverage. Binance Spot adds the signed wallet and Earn sources below in the same SQLite database. Rows carry a normalized `income_type`, `original_income_type`, `source_market` and, where applicable, `product_type` and `product_id`. Amounts and aggregates use `Decimal` and appear in RPC as decimal strings.

The upstream limit is 1,000 records per request, at request weight 30 per IP. Full batches are split by time into disjoint millisecond ranges. A full batch in a single millisecond is stored without marking that millisecond covered. Binance disabled `page` on October 28, 2026 and provides approximately three months of online history. Backfill leaves a one-day margin at the retention boundary. Previously persisted rows remain queryable. [API reference](https://developers.binance.com/en/docs/catalog/advanced-trading-derivatives-trading-portfolio-margin/api/rest-api/account#get-um-income-history) · [Change log](https://developers.binance.com/en/docs/products/derivatives-trading-portfolio-margin/change-log#2026-10-21)

```toml
[income_history]
initial_days = 7
interval_seconds = 60
overlap_seconds = 3600
```

The worker resumes from a persisted cursor, rereads the overlap to capture late postings, and schedules requested historical gaps for background backfill. Reads use the configured OMS SQLite database and continue while the gateway is offline. Entries are isolated by gateway, market, and local API key fingerprint. Replacing the key starts a separate ledger partition. No key or fingerprint is returned by RPC.

| Table | Contents |
| --- | --- |
| `income_entry` | Ledger partition, original income type and transaction ID as primary key, UTC epoch milliseconds, contract and asset indexes for filtering, and the serialized `IncomeData` payload |
| `income_coverage` | Confirmed half-open ranges per partition |
| `income_sync` | Last successful sync time, incremental cursor, row revision used by pagination |

Read-only RPC methods are `get_income_capability(gateway)`, `get_income_history(gateway, filters)`, and `get_income_summary(gateway, filters, groups)`. Filters accept `account`, `contract`, `income_type`, `asset`, `start` and `end`. History also accepts `limit` (1–200) and `cursor`. Time windows are `[start,end)` and default to the last 24 hours. Use offset-qualified ISO 8601. A cursor freezes the interval and is invalidated when ledger rows change. `missing_intervals` lists uncovered parts of the request. A query ending at the current wall clock can have an uncovered tail until the next sync. An empty result is confirmed only when `complete_in_scope` is true.

Summary dimension names also include `original_income_type`, `product_type` and `product_id`. `net_realized_trading_income` still sums only `REALIZED_PNL`, `FUNDING_FEE`, and `COMMISSION`. `net_total_income` combines trading, Earn, interest and recognized other income, with assets reported separately. `income_total` still includes requested principal movements. Unknown entries stay available as `OTHER` with their original source type. Transfers, deposits, withdrawals and unidentified entries are excluded from net income. Databases and backups must retain service-only access.

## Spot sources and scope

All requests are signed `GET USER_DATA` using the configured Spot key. Service code uses an allowlist of endpoint paths and the existing Spot REST signer and time offset. Spot sources share a limiter and honor Binance cooldowns. Each source has an independent SQLite coverage record and incremental cursor. Initial backfill defaults to seven days, and Spot polls every five minutes or the configured interval if longer. The worker queries in seven-day windows. Failed or unsupported sources do not certify coverage.

| Source | Endpoint and limits |
| --- | --- |
| BFUSD rewards, subscriptions, redemptions | `/sapi/v1/bfusd/history/{rewardsHistory,subscriptionHistory,redemptionHistory}`, `current` and `size` up to 100, six-month maximum per request, IP weight 150 each |
| Wallet asset dividends | `/sapi/v1/asset/assetDividend`, limit 500, time splitting, IP weight 10 |
| Flexible and Locked Simple Earn rewards | `/sapi/v1/simple-earn/{flexible,locked}/history/rewardsRecord`, 30-day windows, `current` and `size` up to 100, IP weight 150 each |
| Spot to/from Portfolio Margin movements | `/sapi/v1/asset/transfer`, `MAIN_PORTFOLIO_MARGIN` and `PORTFOLIO_MARGIN_MAIN`, page size up to 100, six-month retention |
| Spot crypto deposits and withdrawals | `/sapi/v1/capital/deposit/hisrec` and `/sapi/v1/capital/withdraw/history`, 90-day windows, limit 1000. Addresses and blockchain transaction identifiers are omitted |

Sources [BFUSD](https://developers.binance.com/en/docs/catalog/investment-and-services-simple-earn/api/rest-api/bfusd) · [Simple Earn](https://developers.binance.com/en/docs/catalog/investment-and-services-simple-earn/api/rest-api/flexible-locked) · [Wallet asset](https://developers.binance.com/en/docs/catalog/core-trading-wallet/api/rest-api/asset) · [Wallet capital](https://developers.binance.com/en/docs/catalog/core-trading-wallet/api/rest-api/capital)

When both views report the same daily BFUSD payout, the canonical row uses the wallet posting time. Matching requires the same account, UTC distribution date, currency and exact amount, with a wallet description explicitly identifying the daily reward. Campaigns are separate. The product endpoint can omit the currency field. For rewards from 2025-11-12 onward, the response marks the BFUSD denomination as supplied by the published product rule. Source rows are retained independently; pagination is invalidated if a late mirror changes the canonical view. Principal conversions preserve the destination asset and amount as metadata, and only successful entries are represented as movements. [Binance BFUSD payout denomination](https://www.binance.com/en/support/announcement/detail/f0800e1b313a49a6b313cf0497e94bea)

The combined API accepts one gateway name or an explicit list of gateway names in the same RPC argument. `sources` shows coverage per gateway and source, and combined completeness requires every applicable source. The supplied account can be `SPOT`, `PORTFOLIO_USD` or the corresponding gateway-qualified ID. Full Spot cash-flow reconciliation, historical settlement conversions, and Binance App equity PnL remain outside the API's coverage. Spot trade history is symbol-scoped and account-wide Spot PnL is not available through these sources.
