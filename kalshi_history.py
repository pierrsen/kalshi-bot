"""
Downloads past Kalshi tennis matches (1-minute prices, final set scores, results) and
backtests the first set rule on them.

    python kalshi_history.py download              every settled men's match Kalshi has
    python kalshi_history.py download --days 30    only the last 30 days
    python kalshi_history.py backtest              run the rule on what you downloaded
    python kalshi_history.py backtest --fav 0.70 --buy 0.33 --sell 2

Downloads go into history.db (SQLite). Re-running download skips matches already saved,
so you can stop it with Ctrl+C and pick up later.

No API key needed: these are public Kalshi endpoints.
"""

import argparse
import sqlite3
import sys
import time
from datetime import datetime

import requests

REST = "https://external-api.kalshi.com/trade-api/v2"
SERIES = ["KXATPMATCH", "KXATPCHALLENGERMATCH", "KXITFMATCH", "KXITFMMATCH"]
DB = "history.db"
PAUSE = 0.25         # seconds between requests per worker
WORKERS = 4          # parallel downloads; 4 x (1 / 0.25s) = about 16 requests a second
MIN_FAV_DOWNLOAD = 0.55  # full match prices only for players priced at least this pre-match

SCHEMA = """
create table if not exists matches (
    event text primary key, series text, title text, start_ts real, close_ts real,
    sets text, set1_winner integer, winner integer, status text
);
create table if not exists players (
    ticker text primary key, event text, name text, pos integer, result text, pre_price real
);
create table if not exists candles (
    ticker text, ts integer, price real, low real, high real, bid real, bid_high real,
    ask real, volume real, primary key (ticker, ts)
);
"""


# ---------------------------------------------------------------- http
session = requests.Session()


def get(path, params=None, tries=5):
    for i in range(tries):
        time.sleep(PAUSE)
        try:
            r = session.get(REST + path, params=params, timeout=30)
        except requests.RequestException as e:
            print("  network error, retrying:", e)
            time.sleep(2 ** i)
            continue
        if r.status_code == 429:
            time.sleep(2 ** i)
            continue
        if r.status_code >= 500:
            time.sleep(2 ** i)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"giving up on {path}")


def ts(iso):
    if not iso:
        return None
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def num(obj, key):
    """Reads '0.5200' style prices. Kalshi uses 'close' in some places, 'close_dollars' in others."""
    if not isinstance(obj, dict):
        return None
    v = obj.get(key, obj.get(key + "_dollars"))
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def player_position(market_ticker):
    """1 if the player is listed first in the match, 2 if second, None if unsure."""
    try:
        codes = market_ticker.split("-")[1][7:]
        code = market_ticker.rsplit("-", 1)[1]
    except IndexError:
        return None
    first, last = codes.startswith(code), codes.endswith(code)
    return 1 if first and not last else 2 if last and not first else None


# ---------------------------------------------------------------- download
def list_settled(series, since):
    """Every settled market in a series, from the live and the historical endpoints."""
    out = {}
    for path, extra in (("/markets", {"status": "settled"}), ("/historical/markets", {})):
        cursor = None
        while True:
            params = {"series_ticker": series, "limit": 1000, **extra}
            if cursor:
                params["cursor"] = cursor
            data = get(path, params)
            markets = data.get("markets") or []
            for m in markets:
                if not m.get("ticker", "").startswith(series + "-"):
                    continue  # guards against a filter being ignored
                close = ts(m.get("close_time"))
                if since and close and close < since:
                    continue
                out[m["ticker"]] = m
            cursor = data.get("cursor")
            oldest = min((ts(m.get("close_time")) or 0 for m in markets), default=0)
            if not cursor or not markets or (since and oldest and oldest < since):
                break
    return out


def fetch_candles(series, ticker, start, end, historical):
    path = (f"/historical/markets/{ticker}/candlesticks" if historical
            else f"/series/{series}/markets/{ticker}/candlesticks")
    rows = []
    t = int(start)
    while t < end:
        t2 = min(int(end), t + 3600)  # 1 hour chunks; long ranges get refused
        data = get(path, {"start_ts": t, "end_ts": t2, "period_interval": 1})
        for c in data.get("candlesticks") or []:
            p, b, a = c.get("price") or {}, c.get("yes_bid") or {}, c.get("yes_ask") or {}
            vol = c.get("volume", c.get("volume_fp"))
            rows.append((ticker, int(c["end_period_ts"]), num(p, "close"), num(p, "low"),
                         num(p, "high"), num(b, "close"), num(b, "high"), num(a, "close"),
                         float(vol) if vol not in (None, "") else None))
        t = t2
    return rows


def process_event(series, e, ms, cutoff):
    """Downloads one match. Returns (match_row, player_rows, candle_rows)."""
    mil = (get("/milestones", {"related_event_ticker": e, "limit": 5}).get("milestones") or [])
    mil = next((x for x in mil if e in (x.get("primary_event_tickers") or [])),
               mil[0] if mil else None)
    start = ts(mil.get("start_date")) if mil else None
    details = {}
    if mil:
        live = get("/live_data/batch", [("milestone_ids", mil["id"])])
        details = ((live.get("live_datas") or [{}])[0].get("details")) or {}
    close = max(ts(m.get("close_time")) or 0 for m in ms)
    if not start:
        start = close - 3 * 3600  # no start time: assume a 3 hour match
    s1 = details.get("competitor1_round_scores") or []
    s2 = details.get("competitor2_round_scores") or []
    sets = " ".join(f"{a.get('score', 0)}-{b.get('score', 0)}" for a, b in zip(s1, s2))
    rw = details.get("round_winners") or []
    pos_of = {details.get("competitor1_id"): 1, details.get("competitor2_id"): 2}
    set1 = pos_of.get(rw[0]) if rw else None
    winner = pos_of.get(details.get("winner"))
    hist = close < cutoff if cutoff else False

    players, candles = [], []
    for m in ms:
        # pre-match hour first; only download the full match for likely favorites
        pre_c = fetch_candles(series, m["ticker"], start - 3600, start + 60, hist)
        pre = [r[2] for r in pre_c if r[1] <= start and r[2] is not None]
        pre_price = pre[-1] if pre else None
        if pre_price is not None and pre_price >= MIN_FAV_DOWNLOAD:
            candles += pre_c + fetch_candles(series, m["ticker"], start + 60, close + 60, hist)
        players.append((m["ticker"], e, m.get("yes_sub_title"), player_position(m["ticker"]),
                        m.get("result"), pre_price))
    match = (e, series, mil.get("title") if mil else None, start, close, sets, set1, winner,
             details.get("status"))
    return match, players, candles


def download(args):
    from concurrent.futures import ThreadPoolExecutor, as_completed
    con = sqlite3.connect(DB)
    con.executescript(SCHEMA)
    done = {r[0] for r in con.execute("select event from matches")}
    cutoff = ts(get("/historical/cutoff").get("market_settled_ts"))
    since = time.time() - args.days * 86400 if args.days else None

    for series in args.series:
        print(f"Listing settled {series} markets...")
        markets = list_settled(series, since)
        events = {}
        for m in markets.values():
            events.setdefault(m["event_ticker"], []).append(m)
        todo = [e for e in sorted(events, reverse=True) if e not in done]
        print(f"  {len(events)} matches, {len(todo)} new")
        if not todo:
            continue
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futs = {pool.submit(process_event, series, e, events[e], cutoff): e for e in todo}
            for i, f in enumerate(as_completed(futs), 1):
                e = futs[f]
                try:
                    match, players, candles = f.result()
                except Exception as ex:
                    print(f"  skipped {e}: {ex}")
                    continue
                con.executemany("insert or replace into players values (?, ?, ?, ?, ?, ?)", players)
                con.executemany("insert or replace into candles values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                candles)
                con.execute("insert or replace into matches values (?, ?, ?, ?, ?, ?, ?, ?, ?)", match)
                con.commit()
                if i % 25 == 0 or i == len(todo):
                    rate = i / (time.time() - t0)
                    left = (len(todo) - i) / rate / 60 if rate else 0
                    print(f"  {i}/{len(todo)} saved, about {left:.0f} min left for {series}")
    con.close()


# ---------------------------------------------------------------- backtest
def backtest(args):
    con = sqlite3.connect(DB)
    q = """select p.ticker, p.event, p.pos, p.result, p.pre_price, m.series, m.start_ts,
                  m.set1_winner, m.sets
           from players p join matches m on m.event = p.event
           where p.pre_price >= ? and p.result in ('yes', 'no')"""
    favs = con.execute(q, (args.fav,)).fetchall()
    if not favs:
        sys.exit("No favorites found. Run: python kalshi_history.py download")

    groups = {"lost set 1 (your rule)": [], "won set 1": [], "set score unknown": []}
    for ticker, event, pos, result, pre, series, start, set1, sets in favs:
        candles = con.execute("select ts, price, low, bid, bid_high, ask from candles "
                              "where ticker = ? and ts > ? order by ts", (ticker, start)).fetchall()
        entry = None
        for k, (t, price, low, bid, bid_high, ask) in enumerate(candles):
            if low is not None and low <= args.buy:
                entry = (k, ask if ask and ask - (price or ask) <= 0.10 else (price or args.buy))
                break
        if entry is None:
            continue
        k, buy = entry
        buy = min(max(buy, 0.01), 0.99)
        target = min(buy * args.sell, 0.99)
        hit = any((bh or 0) >= target for _, _, _, _, bh, _ in candles[k + 1:])
        bet = {"series": series, "won": result == "yes", "hit": hit, "buy": buy}
        if set1 is None or pos is None:
            groups["set score unknown"].append(bet)
        elif set1 == pos:
            groups["won set 1"].append(bet)
        else:
            groups["lost set 1 (your rule)"].append(bet)

    stake = args.stake
    print(f"Favorites at {args.fav * 100:.0f}c+ before the match that later traded at "
          f"{args.buy * 100:.0f}c or lower. ${stake:.0f} per bet.\n")
    for name, bets in groups.items():
        if not bets:
            continue
        print(f"=== Favorite {name}: {len(bets)} bets")
        for label, sub in [("all", bets)] + [(s, [b for b in bets if b["series"] == s])
                                            for s in SERIES]:
            if not sub:
                continue
            n = len(sub)
            hits = sum(b["hit"] for b in sub)
            wins = sum(b["won"] for b in sub)
            pussy = sum(stake * (args.sell - 1) if b["hit"] else -stake for b in sub)
            gore = sum(stake / b["buy"] - stake if b["won"] else -stake for b in sub)
            avg_buy = sum(b["buy"] for b in sub) / n
            print(f"  {label:22s} n={n:4d}  avg buy {avg_buy * 100:.0f}c  "
                  f"hit {args.sell:g}x {hits / n * 100:5.1f}%  Pussy ${pussy:+9,.2f}  |  "
                  f"fav won {wins / n * 100:5.1f}%  Gore Man ${gore:+9,.2f}")
        print()
    print("Note: Kalshi doesn't say when set 1 ended for past matches, so the buy is the first\n"
          "minute the price touched your threshold after the start, which can fall during set 1.\n"
          "Your recorder (market_data.db) has exact timing for matches from now on.")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("download")
    d.add_argument("--days", type=float, help="only matches from the last N days")
    d.add_argument("--series", nargs="+", default=SERIES)
    b = sub.add_parser("backtest")
    b.add_argument("--fav", type=float, default=0.65, help="pre-match price to count as favorite")
    b.add_argument("--buy", type=float, default=0.33, help="buy when price falls to this")
    b.add_argument("--sell", type=float, default=2.0, help="Pussy sells at this multiple")
    b.add_argument("--stake", type=float, default=25.0)
    args = ap.parse_args()
    download(args) if args.cmd == "download" else backtest(args)


if __name__ == "__main__":
    main()