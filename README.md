# Polymarket CLOB Edge & NegRisk Arb MCP Server

Zero-proxy Model Context Protocol (MCP) server and Apify Actor written in pure Python 3.12 standard library (zero external wheels, zero residential proxies).

- **Apify Store (Pay-Per-Event)**: [breathtaking_tourist/polymarket-clob-edge-mcp](https://apify.com/breathtaking_tourist/polymarket-clob-edge-mcp)
- **Hosted Standby MCP Endpoint**: `https://breathtaking-tourist--polymarket-clob-edge-mcp.apify.actor/mcp`
- **Companion Calculators**: [PolyEdge Tools](https://polyedgelab.com/) · [FundingEdge Tools](https://fundingedgetools.com/)

## Tools & Pay-Per-Event Pricing

| MCP Tool | Price / Call | What It Does |
| :--- | :--- | :--- |
| `scan_polymarket_clob` | `$0.003` | Scans active Polymarket markets with properly sorted CLOB orderbook depth, spread, and fee metadata. |
| `analyze_market_edge` | `$0.002` | Computes VWAP slippage, parabolic taker fee drag, expected value, and quarter-Kelly sizing. |
| `scan_rewards_safety` | `$0.003` | Ranks sampling markets by daily liquidity reward rate and adverse-selection safety metrics. |
| `scan_negrisk_arb` | `$0.004` | Flags multi-outcome NegRisk YES ask-sum / bid-sum mispricings net of estimated fees. |

## Quick MCP Client Config (HTTP JSON-RPC 2.0)

```json
{
  "mcpServers": {
    "polymarket-clob-edge": {
      "url": "https://breathtaking-tourist--polymarket-clob-edge-mcp.apify.actor/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_APIFY_TOKEN>"
      }
    }
  }
}
```

## Local Run & Tests

```bash
python -m unittest discover -s tests -v
MCP_STANDBY_MODE=1 PORT=8080 python -m src.main
```

Research and risk-modeling software only. Not financial advice.
