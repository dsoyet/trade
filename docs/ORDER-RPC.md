# Authenticated transaction RPC

Trading MCP calls the local Unix Socket from its dedicated service UID. The read RPC provides OMS and Gateway evidence and rejects direct mutation calls on transaction-enabled deployments. Across hosts, the Trading MCP QMT guard verifies the existing HMAC transport.

The protocol supports get_trading_protocol, get_trading_permissions, preview_trading_intent, execute_trading_intent and get_trading_operation. A write refers to a stored preview and carries the authenticated OAuth subject, exact intent, digest and expiry. See [Trading MCP protocol](https://github.com/dsoyet/mcp/blob/main/docs/transaction-protocol.md).

Trading Server applies one live policy per instance. Connected accounts inherit it after native account verification. The confirmation digest binds the Gateway and target account. The global stop file blocks submissions and cancellations. Trading Server records each intent before dispatch. Retries query the same operation. Unconfirmed IB requests are matched by the broker order reference or a broker-generated order identifier. Activity snapshots and history have different coverage. IB history spans records available from the broker and records actually observed by the local OMS.

IB previews use native contract details and support DAY and GTC limit orders. IB permits an individual cancellation only for an order owned by the active API client. The service does not bind external orders or issue global cancellation. IBKR may apply price bands and other broker rules beyond the local checks.

IB account and position downloads are refreshed every two minutes using the existing `reqAccountUpdates` subscription. Only a completed, nonempty account download for the configured account can confirm unchanged balances again. `confirmed_at` advances on confirmation, while `data_at` advances only when the data changes. During a periodic download, the previous confirmed snapshot keeps its original deadline. Cached or unconfirmed evidence remains ineligible for order execution, and the account freshness limit remains 240 seconds.
