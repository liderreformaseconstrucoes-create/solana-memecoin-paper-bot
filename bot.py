#!/usr/bin/env python3
"""Solana memecoin scanner + paper trader. Live execution is intentionally disabled."""
import argparse, json, os, sqlite3, time, logging
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

BASE = "https://api.dexscreener.com"
DB = Path(os.getenv("BOT_DB", "bot.db"))
START_CASH = float(os.getenv("PAPER_CASH_USD", "30"))
MIN_LIQ = float(os.getenv("MIN_LIQUIDITY_USD", "10000"))
MIN_VOL5 = float(os.getenv("MIN_VOLUME_5M_USD", "1500"))
MIN_TX5 = int(os.getenv("MIN_TXNS_5M", "20"))
MAX_AGE_H = float(os.getenv("MAX_PAIR_AGE_HOURS", "72"))
POSITION_USD = float(os.getenv("POSITION_USD", "3"))
MAX_POSITIONS = int(os.getenv("MAX_POSITIONS", "3"))
STOP_LOSS = float(os.getenv("STOP_LOSS_PCT", "0.20"))
TAKE_PROFIT = float(os.getenv("TAKE_PROFIT_PCT", "0.35"))
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "60"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("solana-meme-bot")


def get_json(url):
    req = Request(url, headers={"User-Agent": "SolanaMemePaperBot/0.1"})
    with urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def db_init():
    con = sqlite3.connect(DB)
    con.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("CREATE TABLE IF NOT EXISTS trades (id INTEGER PRIMARY KEY, ts TEXT, action TEXT, symbol TEXT, mint TEXT, price REAL, qty REAL, usd REAL, pnl REAL, note TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS positions (mint TEXT PRIMARY KEY, symbol TEXT, qty REAL, entry REAL, invested REAL, opened TEXT, pair_url TEXT)")
    if not con.execute("SELECT 1 FROM state WHERE key='cash'").fetchone():
        con.execute("INSERT INTO state VALUES ('cash', ?)", (str(START_CASH),))
    con.commit(); return con


def cash(con):
    return float(con.execute("SELECT value FROM state WHERE key='cash'").fetchone()[0])


def set_cash(con, amount):
    con.execute("UPDATE state SET value=? WHERE key='cash'", (str(amount),))


def token_profiles():
    data = get_json(BASE + "/token-profiles/latest/v1")
    return [x for x in data if x.get("chainId") == "solana" and x.get("tokenAddress")]


def token_pairs(mint):
    return get_json(f"{BASE}/token-pairs/v1/solana/{mint}")


def pair_age_hours(pair):
    created = pair.get("pairCreatedAt")
    if not created: return 1e9
    return max(0, (time.time() * 1000 - created) / 3_600_000)


def choose_pair(pairs):
    candidates = []
    for p in pairs:
        if p.get("chainId") != "solana" or not p.get("priceUsd"):
            continue
        liq = (p.get("liquidity") or {}).get("usd") or 0
        vol5 = (p.get("volume") or {}).get("m5") or 0
        tx5 = (p.get("txns") or {}).get("m5") or {}
        tx_count = (tx5.get("buys") or 0) + (tx5.get("sells") or 0)
        age = pair_age_hours(p)
        change5 = (p.get("priceChange") or {}).get("m5") or 0
        # Require real liquidity/activity; reject extreme short-term spikes.
        if liq < MIN_LIQ or vol5 < MIN_VOL5 or tx_count < MIN_TX5 or age > MAX_AGE_H:
            continue
        if change5 < -8 or change5 > 80:
            continue
        score = (vol5 / max(liq, 1)) + min(tx_count, 200) / 1000 + min(max(change5, 0), 30) / 100
        candidates.append((score, p))
    return max(candidates, key=lambda x: x[0])[1] if candidates else None


def log_trade(con, action, pair, price, qty, usd, pnl=0.0, note=""):
    token = pair.get("baseToken") or {}
    con.execute("INSERT INTO trades(ts,action,symbol,mint,price,qty,usd,pnl,note) VALUES(?,?,?,?,?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(), action, token.get("symbol", "?"), token.get("address", ""), price, qty, usd, pnl, note))


def scan(con):
    try:
        profiles = token_profiles()
    except Exception as e:
        log.warning("Could not load latest Solana profiles: %s", e); profiles = []
    seen = set()
    for profile in profiles[:40]:
        mint = profile["tokenAddress"]
        if mint in seen: continue
        seen.add(mint)
        try:
            pair = choose_pair(token_pairs(mint))
            if pair:
                yield pair
        except Exception as e:
            log.debug("Pair lookup failed for %s: %s", mint, e)


def manage_positions(con, market_pairs):
    for mint, symbol, qty, entry, invested, opened, pair_url in con.execute("SELECT mint,symbol,qty,entry,invested,opened,pair_url FROM positions").fetchall():
        pair = market_pairs.get(mint)
        if not pair:
            # Keep monitoring held tokens even after they disappear from the latest-profile feed.
            try:
                held_pairs = token_pairs(mint)
                pair = max((p for p in held_pairs if p.get("chainId") == "solana" and p.get("priceUsd")),
                           key=lambda p: ((p.get("liquidity") or {}).get("usd") or 0), default=None)
            except Exception as e:
                log.warning("Could not refresh held token %s: %s", symbol, e)
                pair = None
        if not pair: continue
        price = float(pair.get("priceUsd") or 0)
        if price <= 0: continue
        change = price / entry - 1
        if change <= -STOP_LOSS or change >= TAKE_PROFIT:
            proceeds = qty * price
            pnl = proceeds - invested
            set_cash(con, cash(con) + proceeds)
            log_trade(con, "PAPER_SELL", pair, price, qty, proceeds, pnl, "stop-loss" if change <= -STOP_LOSS else "take-profit")
            con.execute("DELETE FROM positions WHERE mint=?", (mint,))
            log.info("PAPER SELL %s | return %.1f%% | PnL $%.2f", symbol, change*100, pnl)


def run_once(con):
    pairs = list(scan(con))
    by_mint = {((p.get("baseToken") or {}).get("address")): p for p in pairs}
    manage_positions(con, by_mint)
    open_mints = {r[0] for r in con.execute("SELECT mint FROM positions")}
    slots = max(0, MAX_POSITIONS - len(open_mints))
    for pair in sorted(pairs, key=lambda p: ((p.get("volume") or {}).get("m5") or 0), reverse=True):
        token = pair.get("baseToken") or {}; mint = token.get("address"); symbol = token.get("symbol", "?")
        if not mint or mint in open_mints or slots <= 0: continue
        price = float(pair.get("priceUsd") or 0)
        amount = min(POSITION_USD, cash(con))
        if price <= 0 or amount < 1: continue
        qty = amount / price
        set_cash(con, cash(con) - amount)
        con.execute("INSERT INTO positions VALUES(?,?,?,?,?,?,?)", (mint, symbol, qty, price, amount, datetime.now(timezone.utc).isoformat(), pair.get("url", "")))
        log_trade(con, "PAPER_BUY", pair, price, qty, amount, 0, "scanner signal")
        log.info("PAPER BUY %s | $%.2f | price $%.10f | %s", symbol, amount, price, pair.get("url", ""))
        open_mints.add(mint); slots -= 1
    con.commit()
    open_count = con.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    log.info("Cycle complete | cash $%.2f | open positions %s | candidates %s", cash(con), open_count, len(pairs))


def main():
    parser = argparse.ArgumentParser(description="Solana memecoin paper-trading scanner")
    parser.add_argument("--once", action="store_true", help="run one scan cycle and exit (for scheduled hosting)")
    args = parser.parse_args()
    if os.getenv("LIVE_TRADING", "false").lower() == "true":
        raise SystemExit("Live trading is not implemented in this starter. Keep LIVE_TRADING=false.")
    con = db_init()
    log.info("Starting in PAPER mode with $%.2f simulated cash. No wallet keys are used.", cash(con))
    if args.once:
        try:
            run_once(con)
        finally:
            con.close()
        return
    try:
        while True:
            try: run_once(con)
            except (HTTPError, URLError, TimeoutError) as e: log.warning("Network/API issue: %s", e)
            except Exception: log.exception("Unexpected cycle error")
            time.sleep(POLL_SECONDS)
    finally:
        con.close()

if __name__ == "__main__": main()
