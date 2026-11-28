# Optional MCP server

Install the optional MCP dependency. Then explicitly seed the local operator workspace before starting MCP:

```bash
python -m pip install -e '.[mcp]'
python -m app.seed_operator_workspace
python -m app.mcp_server
```

The server uses MCP stdio transport. Copy [examples/mcp-config.json](../examples/mcp-config.json) into a compatible client's configuration and replace both absolute paths. The server exposes typed, read-only tools: `get_transaction`, `get_account_history`, `get_transaction_velocity`, `get_model_prediction`, and `evaluate_risk_policy`.

The MCP process reads the configured base SQLite database as an explicit **local operator workspace**. Browser visitors use separate per-session databases and their records are intentionally invisible to MCP. The seed command inserts only deterministic synthetic records into the base database; rerunning it is idempotent. To use a different database, configure the same `RISKLENS_DATABASE_URL` in the MCP process before seeding and startup. `get_account_history` requires an anchor transaction and returns records strictly before its event time.

Tools expose only predefined queries and outputs. Transaction descriptions are excluded, no arbitrary SQL or filesystem access is available, and a risk prediction returns unavailable when the trusted compatible artifact is absent. Never point the MCP workspace at real customer data for this portfolio demo.
