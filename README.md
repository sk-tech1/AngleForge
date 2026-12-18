# AngleForge 📐

**Live market-angle analysis for AI agents.** AngleForge watches your
screen like Skydive/Freefall, reads the chart angle, volume, momentum and
market structure, and tells your agent the bias, the entry window in
minutes, where the idea is wrong, and where to take profit — with a reason
printed for every point of every score. No black box.

![AngleForge dashboard](examples/dashboard-v3-final.png)

One MCP server that installs into **Claude Code, Codex, Cursor, Muse**
and any other MCP client. Zero dependencies, no API keys, analysis only —
**AngleForge never places trades by itself.**

> 🎬 **Demo video:** a 41-second walkthrough (dashboard, screen watching,
> verification engine, pricing) ships with the release announcement. The
> animated overview below shows the same flow.

![AngleForge demo](examples/demo.svg)

## Free edition — what is included

- **16 MCP tools**: `analyze_market`, `watch_screen`, `watch_screen_loop`,
  `screen_stream`, `execute_command`, `scan_market`, `confluence`,
  `backtest`, `watch_alerts`, `risk_check`, `trade_plan`, `journal`,
  `paper_record`, `paper_check`, `analyze_patterns`, `vision_check`.
- **Angle & trend scoring** — EMA 9/21/50, candle slope as the actual
  angle, RSI + divergence, ATR, VWAP, volume ratio/bias, volume-profile
  POC, support/resistance, higher-timeframe agreement, one auditable
  score (-100..+100).
- **Chart patterns & market structure** — triangles, wedges, flags,
  double top/bottom, head & shoulders, S/R flip, HH/HL vs LH/LL, break of
  structure, liquidity sweep, with entry, invalidation, measured-move
  target and an annotated chart frame your agent's vision can cross-check.
- **7-layer Verification Engine** — price/structure, volume, momentum,
  liquidity/order book, derivatives, multi-timeframe and data quality,
  each AGREE / DISAGREE / NEUTRAL / MISSING with its reason. When the
  evidence is not enough, the dashboard says **NO VERIFIED FINDING**
  instead of inventing a signal.
- **Accuracy Center** — the real record, losses included, datasets kept
  separate so nothing is double-counted.
- **Paper-trading record system** — record a signal with time, entry,
  stop and target; check later whether target or stop came first. Paper
  only, nothing is traded.
- **Live dashboard** (V3.0) — scanner with search/filters, 80-coin
  heatmap, top movers, exchange health with real latency, futures
  funding/open-interest/liquidations, research journal.
- **Cost-aware no-trade gate** — if fees/slippage would eat more than
  0.25R, or reward:risk is under 1.5, the tool says *no trade* and
  prints why.

Live data: Binance public API, no key. Any Binance spot symbol, 1m–1d.

## Install

Requires Python 3.9+. Nothing to pip-install.

```bash
git clone <this-repo>
cd angleforge
./install.sh        # prints the configs below with your path filled in
```

**Claude Code**

```bash
claude mcp add angleforge -- python3 /path/to/angleforge/angleforge.py serve
```

**Codex** (`~/.codex/config.toml`)

```toml
[mcp_servers.angleforge]
command = "python3"
args = ["/path/to/angleforge/angleforge.py", "serve"]
```

**Cursor / generic MCP client**

```json
{
  "mcpServers": {
    "angleforge": {
      "command": "python3",
      "args": ["/path/to/angleforge/angleforge.py", "serve"]
    }
  }
}
```

**Dashboard**

```bash
python3 dashboard.py          # http://127.0.0.1:8765
```

**Quick check without an agent**

```bash
python3 angleforge.py analyze BTCUSDT 15m
```

## Honesty first — read this before trusting any signal

AngleForge is an analysis and research tool, not financial advice, and
**there is no profit guarantee. Ever.** What the record actually says:

- The first fixed-rule backtest lost money after fees
  (490 trades, 38.8% win rate, average -0.578R). Fees were the main
  killer; that is why the cost-aware no-trade gate exists.
- Out-of-sample, the shipped daily rule made 103 trades at 29.1% win
  rate and +0.039R average — small, unstable, and **not** proof of an
  edge. A survivorship-corrected test erased the headline edge
  (-0.052R); the exact shipped combo was +0.133R with a confidence
  interval that still touches zero.
- Chart patterns are **recognition only**. Tested one by one, triangles
  and S/R flips lost money out of sample and give no signal here.
- The score is a ranking, not a probability: the 70+ band won only
  31.6% of its trades. 70 does not mean 70% correct.

### The frozen ship gate

Pro will not be sold on a promise. Before any paid launch, the tool must
pass a gate that was frozen in advance and will not be moved to
rationalize results:

- **≥150 fresh forward main paper trades** decided (score ≥70, recorded
  after the freeze; shadow records never count),
- bootstrap confidence-interval lower bound **> -0.05R**,
- point estimate **> +0.10R**,
- drawdown budget **≤25R and ≤12% equity**.

**Current forward record: 0/150.** The market regime gate is closed
(BTC far below its 100-day average), so no main signal has formed yet.
That silence is the tool working as designed: a wrong signal is worse
than no signal. The free edition exists so you can watch the record
build in public, losses included.

## AngleForge Pro — coming

**Founding offer: $99 lifetime — first 20 seats only.** After the founding
seats, regular Pro pricing is **$49/month or $249 lifetime**.
Paper record: **0/150**. No profit guarantee.

| | Monthly | Lifetime |
|---|---|---|
| Price | **$49/month** | **$249 one-time** |
| Full AI research | ✓ | ✓ |
| Live market scanner | ✓ | ✓ |
| Futures intelligence | ✓ | ✓ |
| Desktop alerts | ✓ | ✓ |
| License | 1 device, cancel anytime | 1 device, product lifetime |

Pro opens only after the ship gate above passes. No license is sold
today, and the free edition will stay genuinely useful.

## Safety

- Analysis only by default. The executor is dry-run unless you confirm,
  and trade-placement language is blocked.
- Paper record first; the tool never trades on its own, and real orders
  would require your own exchange key plus confirmation for every trade.
- Leverage does not create profit; it magnifies profit and loss and can
  liquidate you. AngleForge warns about leverage and never suggests
  large leverage.
- Stale or missing data produces a **STALE DATA** warning and no signal,
  never a guess dressed up as analysis.

## Tests

```bash
python3 -m unittest discover -s tests
```

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 the AngleForge
contributors.
