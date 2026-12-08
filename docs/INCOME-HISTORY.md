# Account income ledger

The Binance Portfolio Margin USDⓈ-M gateway synchronizes its signed income endpoint for the whole account. Open positions, contract caches, and trade tracking do not determine coverage. The ledger preserves exchange income types, including unknown values and entries without a contract or trade. Amounts and aggregates use `Decimal` and appear in RPC as decimal strings.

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

Summary dimension names are `contract`, `income_type`, `asset`, `account`, and `gateway`. The results always separate assets. `income_total` includes all requested ledger movements. `net_realized_trading_income` sums only `REALIZED_PNL`, `FUNDING_FEE`, and `COMMISSION` within the same asset and query filters. It excludes transfers and uses the exchange ledger as its sole input. Databases and backups contain private account information and must retain service-only access.
