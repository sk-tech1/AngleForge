"""AngleForge execution module — paper first, real orders gated hard.

Safety contract (the house rule):
- Default is PAPER: simulated fills on live prices, no money moves.
- A real order needs BOTH the user's own exchange API key (env vars
  ANGLEFORGE_EXCHANGE_KEY / ANGLEFORGE_EXCHANGE_SECRET, never stored in
  the repo or journal) AND explicit per-trade user confirmation.
- Without key or confirmation, place_order refuses — always.
- Buy/sell commands from an agent are never executed silently.
Analysis only by default; this module exists so the path is tested in
dry-run before any real money is ever discussed.
"""
import hashlib
import hmac
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
EXEC_LOG = BASE / "paper" / "execution_log.jsonl"


def _log(row):
    EXEC_LOG.parent.mkdir(parents=True, exist_ok=True)
    with EXEC_LOG.open("a") as fh:
        fh.write(json.dumps(row) + "\n")


def paper_order(symbol, side, quantity, price, stop=None, target=None):
    """Simulated fill at the given live price. No money, ever."""
    if side not in ("BUY", "SELL") or quantity <= 0 or price <= 0:
        raise ValueError("side BUY/SELL, quantity>0, price>0 required")
    row = {"mode": "paper", "symbol": symbol, "side": side,
           "quantity": quantity, "fill_price": price, "stop": stop,
           "target": target, "notional_usd": round(quantity * price, 2),
           "recorded_utc": datetime.now(timezone.utc).isoformat(),
           "status": "paper_filled"}
    _log(row)
    return row


def place_order(symbol, side, quantity, user_confirmed=False, dry_run=True):
    """Real order path. Refuses unless key + confirmation + dry_run=False."""
    key = os.environ.get("ANGLEFORGE_EXCHANGE_KEY")
    secret = os.environ.get("ANGLEFORGE_EXCHANGE_SECRET")
    if dry_run:
        row = {"mode": "dry_run", "symbol": symbol, "side": side,
               "quantity": quantity, "status": "dry_run_no_order_sent",
               "recorded_utc": datetime.now(timezone.utc).isoformat()}
        _log(row)
        return row
    if not user_confirmed:
        raise PermissionError(
            "Refused: real orders need explicit per-trade user confirmation.")
    if not key or not secret:
        raise PermissionError(
            "Refused: no user exchange key configured "
            "(ANGLEFORGE_EXCHANGE_KEY/SECRET). AngleForge never trades "
            "without the user's own key.")
    # Signed Binance spot market order (user's own account, user's risk).
    params = {"symbol": symbol, "side": side, "type": "MARKET",
              "quantity": quantity, "timestamp": int(time.time() * 1000)}
    query = urllib.parse.urlencode(params)
    signature = hmac.new(secret.encode(), query.encode(),
                         hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        f"https://api.binance.com/api/v3/order?{query}&signature={signature}",
        method="POST", headers={"X-MBX-APIKEY": key,
                                "User-Agent": "AngleForge/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        result = json.loads(resp.read().decode())
    row = {"mode": "live", "symbol": symbol, "side": side,
           "quantity": quantity, "status": result.get("status"),
           "order_id": result.get("orderId"),
           "recorded_utc": datetime.now(timezone.utc).isoformat()}
    _log(row)
    return row
