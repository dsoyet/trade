# Authenticated order RPC

The optional Linux Unix socket accepts requests only from the configured MCP
service UID using kernel peer credentials. The MCP endpoint verifies the OAuth
access token and forwards its authenticated subject, expiry and actual scopes.
The Trading Server enforces the configured gateway, account, contract list,
operation, limits and operator signature. Enabling this socket disables native
mutation methods on the existing vn.py query RPC. Native in-process gateways
retain their existing global trading policy.

Portfolio Margin USDⓈ-M perpetual LIMIT orders support GTC or GTX. Explicit
Post Only uses GTX. Explicit Reduce Only is supported in one-way mode and
requires CLOSE. Hedge mode Reduce Only is rejected. Prices and quantities must
be exact decimal strings. The venue's quantity and price filters and local
limits apply. A live, fresh account snapshot is required. Preview neither
subscribes nor contacts the trading endpoint. An unobserved quote, fees,
incremental margin and exchange acceptance remain unconfirmed.

For each mutation an independent operator signs the compact, ASCII-escaped,
sorted-key JSON array
[ "trading-order-v2", subject, action, normalized_payload, expires ] with
Ed25519. The separators are comma and colon with no whitespace. Use
base64url for the signature and a Unix expiry at most five minutes ahead.
Normalize decimal fields to canonical non-exponent strings with no redundant
trailing zeros. Other fields must match exactly. The operator key is configured
on the Trading Server; the signing key stays with the operator.

The journal commits the normalized and original order before dispatch. The
gateway receives a deterministic venue client ID for each gateway/account/order
ID. A retry with the same actor and normalized intent reads status only.
An altered or cross-actor replay is rejected. Pending or uncertain rows use the
existing Portfolio recovery and exact-order lookup. A network timeout or
missing upstream order remains uncertain. SQLite and gateway state must both be
retained across upgrades. Audit fields exclude OAuth tokens and keys.
PENDING reports gateway dispatch, and ACCEPTED requires exchange evidence.
Trading scopes are distinct from the read scope. A root-created stop file
blocks new submits while retaining cancel permission. A separate revocation
file blocks both mutations and leaves existing queries and preview available.
