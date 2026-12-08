# Claude MCP server

`stack/mcp-server` gives Claude (claude.ai, the Claude mobile app, Claude Code)
read access to sensor data and control of the Honkaranta heat pump.

- Endpoint: `https://<PAKU_DOMAIN>/mcp/<MCP_TOKEN>` (Caddy → `mcp-server:8000`)
- Auth: the `MCP_TOKEN` GitHub secret, either in the path (claude.ai connectors have
  no header field) or as `Authorization: Bearer <MCP_TOKEN>` on `/mcp`.
  Without the secret every request gets 401.
- Database access runs in read-only transactions; the only write path is
  `set_heatpump`, which publishes to `{site}/climate/heatpump/control` like the Telegram bot.
- Every `set_heatpump` call is announced in the Telegram chat ("🤖 Claude → …").

## Tools

| Tool | What it does |
|---|---|
| `get_status(site?)` | Latest reading of every sensor and the heat pump, alert limits, and current limit breaches (same conditions as the Grafana rules) |
| `get_history(site, device_id, hours, metrics?)` | Time series for one device, averaged into at most 150 buckets |
| `get_heatpump(site)` | Current heat pump state |
| `get_ecoflow(device_sn?)` | Latest EcoFlow power station readings (battery, power flows, temperatures) |
| `get_ecoflow_history(device_sn, hours, metrics?)` | EcoFlow time series, averaged into at most 150 buckets |
| `set_heatpump(power?, mode?, temperature?, fan?, vane?, wide_vane?, site)` | Change settings; waits for the controller ack and for the heat pump to report the new state |

## Connecting

claude.ai / mobile app: Settings → Connectors → Add custom connector, URL
`https://<PAKU_DOMAIN>/mcp/<MCP_TOKEN>`, no OAuth.

Claude Code:

```
claude mcp add --transport http paku https://<PAKU_DOMAIN>/mcp --header "Authorization: Bearer <MCP_TOKEN>"
```

Rotate the token by changing the `MCP_TOKEN` secret and redeploying; update the connector URL afterwards.

## Tests

```
cd stack/mcp-server && pip install -r requirements.txt pytest && pytest -q
```
