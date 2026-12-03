"""
Kalshi favorite-drop alert bot.

Watches live Kalshi tennis match markets. When a player who was the favorite
(price at or above FAVORITE_MIN) falls to DROP_BELOW or lower, and stays there
for CONFIRM_SECONDS, the bot sends a push notification (Discord and/or ntfy).

Run:
    python bot.py               start watching
    python bot.py --test-alert  send one test notification and exit

While running, type in the terminal:
    games       live matches and matches starting in the next 24 hours
    games all   every match the bot knows about
    bets        both balances and the latest 15 paper bets
    report      the daily report, printed here
    report send the daily report, sent to Discord now
"""

import asyncio
import base64
import csv
import json
import os
import sys
import threading
import time

import requests
import websockets
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from datetime import datetime

from dotenv import load_dotenv

from recorder import Recorder

load_dotenv()

# ---------------------------------------------------------------- settings
KEY_ID = os.environ.get("KALSHI_KEY_ID", "")
KEY_PATH = os.environ.get("KALSHI_KEY_PATH", "kalshi_private_key.pem")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
# Ping @everyone so phones notify even when channel settings fail.
DISCORD_PING_EVERYONE = os.environ.get("DISCORD_PING_EVERYONE", "true").lower() == "true"

# Which Kalshi series to watch. ATP and WTA match winner markets.
SERIES_PREFIXES = tuple(
    s.strip().upper()
    for s in os.environ.get("SERIES", "KXATPMATCH,KXATPCHALLENGERMATCH,KXITFMATCH,KXITFMMATCH,KXATPDOUBLES").split(",")
    if s.strip()
)

FAVORITE_MIN = float(os.environ.get("FAVORITE_MIN", "0.65"))  # was favorite if price reached this
DROP_BELOW = float(os.environ.get("DROP_BELOW", "0.35"))      # alert when price falls to this
CONFIRM_SECONDS = float(os.environ.get("CONFIRM_SECONDS", "20"))  # ignore brief flickers
MAX_SPREAD = float(os.environ.get("MAX_SPREAD", "0.10"))      # skip prices from thin books
STATUS_MINUTES = float(os.environ.get("STATUS_MINUTES", "10"))  # how often to print a status line
# "start": favorite means the last price before the scheduled start was >= FAVORITE_MIN.
#          Markets first seen after the match started never count as favorites.
# "peak":  favorite means the price hit FAVORITE_MIN at any point, including mid-match.
FAVORITE_BASIS = os.environ.get("FAVORITE_BASIS", "start").lower()
# Only alert once the match's scheduled start time (from Kalshi) has passed.
LIVE_ONLY = os.environ.get("LIVE_ONLY", "true").lower() == "true"
STATE_FILE = os.environ.get("STATE_FILE", "state.json")  # remembers prices across restarts
# First set filter: only bet when the favorite LOSES the first set and is at or below
# DROP_BELOW within SET_GRACE_SECONDS of the set ending. Favorite won set 1, or still
# above the threshold after the grace period: the match gets dropped.
FIRST_SET_FILTER = os.environ.get("FIRST_SET_FILTER", "true").lower() == "true"
SET_GRACE_SECONDS = float(os.environ.get("SET_GRACE_SECONDS", "60"))
# Data recorder: saves every price update, score change and result for backtesting.
RECORD = os.environ.get("RECORD", "true").lower() == "true"
DB_FILE = os.environ.get("DB_FILE", "market_data.db")
# Paper trading: two pretend accounts bet BET_SIZE at every alert.
#   SAFE ("Pussy") sells at SELL_MULTIPLE x the buy price.
#   RISKY ("Gore Man") holds until the match ends.
START_BALANCE = float(os.environ.get("START_BALANCE", "1000"))
BET_SIZE = float(os.environ.get("BET_SIZE", "25"))
SELL_MULTIPLE = float(os.environ.get("SELL_MULTIPLE", "2"))
SAFE_NAME = os.environ.get("SAFE_NAME", "Pussy")
RISKY_NAME = os.environ.get("RISKY_NAME", "Gore Man")
REPORT_HOUR = int(os.environ.get("REPORT_HOUR", "10"))  # daily report time, your PC's local hour
BETS_FILE = os.environ.get("BETS_FILE", "paper_bets.csv")  # log of every finished paper bet
GREEN, RED, BLUE, ORANGE = 0x2ECC71, 0xE74C3C, 0x3498DB, 0xF39C12

WS_URL = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
WS_PATH = "/trade-api/ws/v2"
REST_URL = "https://external-api.kalshi.com/trade-api/v2"


# ---------------------------------------------------------------- auth
def load_key():
    with open(KEY_PATH, "rb") as f:
        return serialization.load_pem_private_key(f.read(), password=None)


def sign(key, text: str) -> str:
    data = text.encode()
    if isinstance(key, Ed25519PrivateKey):
        sig = key.sign(data)
    else:
        sig = key.sign(
            data,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                        salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
    return base64.b64encode(sig).decode()


def auth_headers(key) -> dict:
    ts = str(int(time.time() * 1000))
    return {
        "KALSHI-ACCESS-KEY": KEY_ID,
        "KALSHI-ACCESS-SIGNATURE": sign(key, ts + "GET" + WS_PATH),
        "KALSHI-ACCESS-TIMESTAMP": ts,
    }


# ---------------------------------------------------------------- alerts
def send_alert(title: str, body: str, color: int = ORANGE) -> None:
    if DISCORD_WEBHOOK_URL:
        try:
            r = requests.post(
                DISCORD_WEBHOOK_URL,
                json={
                    "content": "@everyone" if DISCORD_PING_EVERYONE else "",
                    "embeds": [{"title": title, "description": body, "color": color}],
                    "allowed_mentions": {"parse": ["everyone"] if DISCORD_PING_EVERYONE else []},
                },
                timeout=10,
            )
            r.raise_for_status()
            print("[discord alert sent]", title, "|", body.replace("\n", " | "), flush=True)
        except requests.RequestException as e:
            print("[discord alert failed]", e, flush=True)
    if not NTFY_TOPIC:
        if not DISCORD_WEBHOOK_URL:
            print("[alert, no DISCORD_WEBHOOK_URL or NTFY_TOPIC set]", title, "|", body)
        return
    tag = {GREEN: "green_circle", RED: "red_circle", BLUE: "blue_circle"}.get(color, "tennis")
    try:
        requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=body.encode(),
            headers={"Title": title, "Priority": "high", "Tags": tag},
            timeout=10,
        )
        print("[ntfy alert sent]", title, flush=True)
    except requests.RequestException as e:
        print("[ntfy alert failed]", e, flush=True)


def market_result(ticker: str):
    """Returns 'yes' or 'no' once Kalshi has decided the market, else None."""
    try:
        r = requests.get(f"{REST_URL}/markets/{ticker}", timeout=10)
        r.raise_for_status()
        res = (r.json().get("market", {}).get("result") or "").lower()
        return res if res in ("yes", "no", "void") else None
    except Exception as e:
        print("[result lookup failed]", ticker, e, flush=True)
        return None


def market_title(ticker: str) -> str:
    """Look up a readable name for the market. Falls back to the ticker."""
    try:
        r = requests.get(f"{REST_URL}/markets/{ticker}", timeout=10)
        m = r.json().get("market", {})
        sub = m.get("yes_sub_title") or ""
        title = m.get("title") or ticker
        return f"{sub}: {title}" if sub else title
    except Exception:
        return ticker


def event_of(market_ticker: str) -> str:
    """KXATPMATCH-26NOV29SINALC-SIN -> KXATPMATCH-26NOV29SINALC"""
    return market_ticker.rsplit("-", 1)[0]


def fetch_start_times(events: list):
    """Asks Kalshi for each event's scheduled start, title and milestone id.
    Returns ({event: unix seconds}, {event: title}, {event: milestone id})."""
    found, titles, mids = {}, {}, {}
    for i in range(0, len(events), 50):
        batch = events[i:i + 50]
        try:
            r = requests.get(f"{REST_URL}/events",
                             params={"tickers": ",".join(batch), "with_milestones": "true",
                                     "limit": 200},
                             timeout=15)
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            print("[start time lookup failed]", e)
            continue
        wanted = set(batch)
        for ev in data.get("events") or []:
            if ev.get("event_ticker") in wanted and ev.get("title"):
                titles[ev["event_ticker"]] = ev["title"]
        for m in data.get("milestones") or []:
            try:
                ts = datetime.fromisoformat(m["start_date"].replace("Z", "+00:00")).timestamp()
            except (KeyError, ValueError, AttributeError, TypeError):
                continue
            for e in (m.get("primary_event_tickers") or []) + (m.get("related_event_tickers") or []):
                if e in wanted and e not in found:
                    found[e] = ts
                    if m.get("id"):
                        mids[e] = m["id"]
    return found, titles, mids


def player_position(market_ticker: str):
    """1 if the market's player is listed first in the match, 2 if second, None if unsure.
    KXITFMATCH-26DEC02ANTRIH-ANT -> codes 'ANTRIH', player 'ANT' -> 1."""
    try:
        codes = market_ticker.split("-")[1][7:]  # drop the 26DEC02 date
        code = market_ticker.rsplit("-", 1)[1]
    except IndexError:
        return None
    first, last = codes.startswith(code), codes.endswith(code)
    if first and not last:
        return 1
    if last and not first:
        return 2
    return None


def fetch_event_results(event: str) -> list:
    """Every market in one match with its player name and result ('yes', 'no' or '')."""
    r = requests.get(f"{REST_URL}/markets", params={"event_ticker": event}, timeout=15)
    r.raise_for_status()
    return r.json().get("markets") or []


def fetch_live_data(milestone_ids: list) -> list:
    """Raw live data (scores, status) for up to 100 milestones."""
    r = requests.get(f"{REST_URL}/live_data/batch",
                     params=[("milestone_ids", m) for m in milestone_ids[:100]], timeout=15)
    r.raise_for_status()
    return r.json().get("live_datas") or []


# ---------------------------------------------------------------- logic
class Watcher:
    """Tracks every tennis market and fires one alert per market."""

    def __init__(self):
        self.start = {}         # event ticker -> scheduled start (unix seconds)
        self.title = {}         # event ticker -> "Player A vs Player B"
        self.milestone = {}     # event ticker -> Kalshi milestone id (for live scores)
        self.score = {}         # event ticker -> "6-3 2-1" set scores, first player's view
        self.set1_lost = {}     # ticker -> [time set 1 loss seen, "3-6"]
        self.decided = {}       # ticker -> why the first set filter is done with it
        self.start_checked = {} # event ticker -> last failed lookup time
        self.first_seen = {}    # ticker -> [first price, unix time]
        self.last_seen = {}     # ticker -> [latest price, unix time]
        self.open = {}          # ticker -> price at start (None = bot missed the start)
        self.peak = {}          # ticker -> highest price seen
        self.below_since = {}   # ticker -> time price first went under DROP_BELOW
        self.alerted = set()    # tickers already alerted
        self.all_updates = 0    # every ticker message received (any market)
        self.tennis_updates = 0 # ticker messages for tennis markets
        self.last_ask = {}      # ticker -> latest ask
        self.bets = PaperBets()
        self.rec = None         # Recorder, when RECORD is on

    @staticmethod
    def price_from(msg: dict):
        """Mid of bid and ask when the book is tight, else last trade."""
        def f(k):
            try:
                return float(msg.get(k) or 0)
            except ValueError:
                return 0.0
        bid, ask, last = f("yes_bid_dollars"), f("yes_ask_dollars"), f("price_dollars")
        if bid > 0 and ask > 0 and ask - bid <= MAX_SPREAD:
            return (bid + ask) / 2
        return last if last > 0 else None

    def started(self, ticker: str, now: float):
        """True if the match has started, False if not yet, None if unknown."""
        ts = self.start.get(event_of(ticker))
        if ts is None:
            return None
        return now >= ts

    def opening(self, ticker: str):
        """The price the favorite check uses, or None if there isn't one."""
        if ticker in self.open:
            return self.open[ticker]
        if event_of(ticker) not in self.start:
            fs = self.first_seen.get(ticker)  # start unknown: fall back to first price seen
            return fs[0] if fs else None
        return None  # start known but not reached yet

    def is_favorite(self, ticker: str) -> bool:
        if FAVORITE_BASIS == "peak":
            return self.peak.get(ticker, 0.0) >= FAVORITE_MIN
        o = self.opening(ticker)
        return o is not None and o >= FAVORITE_MIN

    def _lock_open(self, ticker: str, now: float):
        """At the scheduled start, lock in the last price seen before the start."""
        if ticker in self.open:
            return
        ts = self.start.get(event_of(ticker))
        if ts is None or now < ts:
            return
        prev = self.last_seen.get(ticker)
        self.open[ticker] = round(prev[0], 4) if prev and prev[1] < ts else None

    def update(self, ticker: str, price: float, now: float):
        """Returns (opening, peak, price) when an alert should fire, else None."""
        self.first_seen.setdefault(ticker, [price, now])
        self._lock_open(ticker, now)
        self.last_seen[ticker] = [price, now]
        if ticker in self.alerted:
            return None
        if FIRST_SET_FILTER:
            self.peak[ticker] = max(self.peak.get(ticker, 0.0), price)
            return self.check_set1(ticker, now)
        peak = max(self.peak.get(ticker, 0.0), price)
        self.peak[ticker] = peak

        if not self.is_favorite(ticker) or price > DROP_BELOW:
            self.below_since.pop(ticker, None)
            return None
        if LIVE_ONLY and self.started(ticker, now) is False:
            self.below_since.pop(ticker, None)
            return None  # match hasn't started; keep watching

        since = self.below_since.setdefault(ticker, now)
        if now - since >= CONFIRM_SECONDS:
            self.alerted.add(ticker)
            o = self.opening(ticker)
            return (o if o is not None else 0.0), peak, price
        return None

    def check_set1(self, ticker: str, now: float):
        """First set filter: alert if the favorite lost set 1 and sits at or below
        the threshold within the grace period. Returns the alert tuple or None."""
        if ticker in self.decided or ticker in self.alerted or ticker not in self.set1_lost:
            return None
        price = self.last_seen.get(ticker, [1.0])[0]
        if price <= DROP_BELOW:
            self.decided[ticker] = f"lost set 1 {self.set1_lost[ticker][1]}, bet at {price * 100:.0f}c"
            self.alerted.add(ticker)
            o = self.opening(ticker)
            return (o if o is not None else 0.0), self.peak.get(ticker, price), price
        if now - self.set1_lost[ticker][0] > SET_GRACE_SECONDS:
            self.decided[ticker] = (f"lost set 1 {self.set1_lost[ticker][1]} but still "
                                    f"{price * 100:.0f}c, skipped")
            print(f"[skip] {ticker}: {self.decided[ticker]}", flush=True)
        return None

    def apply_live(self, event: str, d: dict, now: float):
        """Reads Kalshi live data for one match and records first set results."""
        sets1 = d.get("competitor1_round_scores") or []
        sets2 = d.get("competitor2_round_scores") or []
        self.score[event] = " ".join(f"{a.get('score', 0)}-{b.get('score', 0)}"
                                     for a, b in zip(sets1, sets2))
        winners = d.get("round_winners") or []
        if not winners:
            return
        for t in [t for t in self.first_seen if event_of(t) == event]:
            if t in self.decided or t in self.set1_lost or not self.is_favorite(t):
                continue
            pos = player_position(t)
            if pos is None:
                self.decided[t] = "couldn't match player to the score, skipped"
                continue
            mine = d.get(f"competitor{pos}_id")
            mine_set = (sets1 if pos == 1 else sets2)[:1]
            theirs_set = (sets2 if pos == 1 else sets1)[:1]
            s1 = (f"{mine_set[0].get('score', 0)}-{theirs_set[0].get('score', 0)}"
                  if mine_set and theirs_set else "")
            if winners[0] == mine:
                self.decided[t] = f"won set 1 {s1}, dropped"
                print(f"[skip] {t}: {self.decided[t]}", flush=True)
            elif len(winners) >= 2:  # bot found out late, set 1 ended a while ago
                self.decided[t] = f"lost set 1 {s1} but bot saw it after set 2, skipped"
                print(f"[skip] {t}: {self.decided[t]}", flush=True)
            else:
                self.set1_lost[t] = [now, s1]
                print(f"[set 1] {t}: favorite lost set 1 {s1}, watching for <= "
                      f"{DROP_BELOW * 100:.0f}c for {SET_GRACE_SECONDS:g}s", flush=True)

    def save(self):
        """Writes state to a temp file, then swaps it in, so a crash mid-write
        never leaves a half-written state.json."""
        tmp = STATE_FILE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump({"version": 3, "start": self.start, "title": self.title,
                           "milestone": self.milestone, "score": self.score,
                           "set1_lost": self.set1_lost, "decided": self.decided,
                           "first_seen": self.first_seen, "last_seen": self.last_seen,
                           "open": self.open, "peak": self.peak,
                           "alerted": sorted(self.alerted), "bets2": self.bets.bets,
                           "last_report": self.bets.last_report}, f)
            os.replace(tmp, STATE_FILE)
        except OSError as e:
            print("[state save failed]", e)

    def load(self):
        try:
            with open(STATE_FILE) as f:
                d = json.load(f)
        except (OSError, ValueError):
            return
        if d.get("version") != 3:
            print(f"Ignoring old {STATE_FILE} from an earlier version")
            return
        cutoff = time.time() - 7 * 24 * 3600  # forget markets older than a week
        self.first_seen = {t: v for t, v in d.get("first_seen", {}).items() if v[1] >= cutoff}
        keep = self.first_seen.keys()
        self.last_seen = {t: v for t, v in d.get("last_seen", {}).items() if t in keep}
        self.open = {t: v for t, v in d.get("open", {}).items() if t in keep}
        self.peak = {t: v for t, v in d.get("peak", {}).items() if t in keep}
        self.alerted = {t for t in d.get("alerted", []) if t in keep}
        events = {event_of(t) for t in keep}
        self.start = {e: v for e, v in d.get("start", {}).items() if e in events}
        self.title = {e: v for e, v in d.get("title", {}).items() if e in events}
        self.milestone = {e: v for e, v in d.get("milestone", {}).items() if e in events}
        self.score = {e: v for e, v in d.get("score", {}).items() if e in events}
        self.set1_lost = {t: v for t, v in d.get("set1_lost", {}).items() if t in keep}
        self.decided = {t: v for t, v in d.get("decided", {}).items() if t in keep}
        self.bets.bets = d.get("bets2", {})  # paper bets survive restarts
        self.bets.last_report = d.get("last_report", "")
        print(f"Loaded {len(self.first_seen)} markets and {len(self.bets.bets)} paper bets from {STATE_FILE}")

    # ------------------------------------------------------------ games command
    def lock_all(self, now: float):
        for t in self.first_seen:
            self._lock_open(t, now)

    def games_report(self, show_all: bool = False) -> str:
        now = time.time()
        self.lock_all(now)
        by_event = {}
        for t in self.first_seen:
            by_event.setdefault(event_of(t), []).append(t)

        def when(e):
            ts = self.start.get(e)
            return ts if ts is not None else float("inf")

        live, upcoming, unknown = [], [], []
        for e in sorted(by_event, key=when):
            ts = self.start.get(e)
            if ts is None:
                unknown.append(e)
            elif now >= ts:
                if now - ts < 6 * 3600 or show_all:  # hide matches started 6+ hours ago
                    live.append(e)
            elif ts - now < 24 * 3600 or show_all:
                upcoming.append(e)

        def line(e):
            ts = self.start.get(e)
            start_txt = time.strftime("%a %H:%M", time.localtime(ts)) if ts else "start ?"
            parts = []
            for t in sorted(by_event[e]):
                code = t.rsplit("-", 1)[-1]
                now_p = self.last_seen.get(t, [0])[0]
                if t in self.open:
                    o = self.open[t]
                    o_txt = f"open {o * 100:.0f}c" if o is not None else "open missed"
                elif ts is None:
                    o_txt = f"first {self.first_seen[t][0] * 100:.0f}c"
                else:
                    o_txt = "open at start"
                fav = " FAV" if self.is_favorite(t) else ""
                sent = " ALERTED" if t in self.alerted else ""
                parts.append(f"{code} {now_p * 100:.0f}c ({o_txt}){fav}{sent}")
            name = self.title.get(e, e)
            score = f"  [{self.score[e]}]" if self.score.get(e) else ""
            notes = "".join(f"\n      {t.rsplit('-', 1)[-1]}: {self.decided[t]}"
                            for t in sorted(by_event[e]) if t in self.decided)
            notes += "".join(f"\n      {t.rsplit('-', 1)[-1]}: lost set 1 {self.set1_lost[t][1]}, waiting"
                             for t in sorted(by_event[e])
                             if t in self.set1_lost and t not in self.decided)
            return f"  {start_txt}  {name}{score}\n      " + "  |  ".join(parts) + notes

        out = [f"LIVE ({len(live)})"] + [line(e) for e in live]
        out += [f"UPCOMING, next 24h ({len(upcoming)})" if not show_all
                else f"UPCOMING ({len(upcoming)})"] + [line(e) for e in upcoming]
        out += [f"NO START TIME YET ({len(unknown)})"]
        out += [line(e) for e in unknown] if show_all else (
            ["  type 'games all' to list them"] if unknown else [])
        return "\n".join(out)


class PaperBets:
    """Two pretend accounts. Each alert places the same bet in both:
    the safe account sells at SELL_MULTIPLE x, the risky account holds to the end."""

    def __init__(self):
        self.bets = {}            # ticker -> bet dict
        self.last_report = ""     # date of the last daily report, YYYY-MM-DD

    # ------------------------------------------------ placing and tracking
    def open(self, ticker: str, name: str, entry: float, now: float) -> dict:
        b = {
            "ticker": ticker, "name": name, "entry": round(entry, 4),
            "stake": BET_SIZE, "contracts": round(BET_SIZE / entry, 4),
            "target": round(min(entry * SELL_MULTIPLE, 0.99), 4),
            "opened": now, "high": entry, "sold": None, "sold_at": None,
            "final": None, "final_at": None,
            "safe": self.cash("safe") >= BET_SIZE,    # skipped if the account is broke
            "risky": self.cash("risky") >= BET_SIZE,
        }
        self.bets[ticker] = b
        return b

    def on_price(self, ticker: str, bid: float, price: float, now: float):
        """Returns the bet when the safe account's sell target gets hit, else None."""
        b = self.bets.get(ticker)
        if not b or b["final"] is not None:
            return None
        sell_px = bid if bid > 0 else price  # you sell into the bid
        b["high"] = max(b["high"], sell_px)
        if b["sold"] is None and sell_px >= b["target"]:
            b["sold"], b["sold_at"] = b["target"], now
            return b
        return None

    # ------------------------------------------------ money
    @staticmethod
    def payout(b, acct: str):
        """Money returned to the account, or None while the bet is still open for it."""
        if not b[acct]:
            return 0.0
        if b["final"] == "void":
            return b["stake"] if (acct == "risky" or b["sold"] is None) else b["contracts"] * b["sold"]
        if acct == "safe":
            if b["sold"] is not None:
                return b["contracts"] * b["sold"]
            return 0.0 if b["final"] == "no" else None
        if b["final"] is None:
            return None
        return b["contracts"] * 1.0 if b["final"] == "yes" else 0.0

    @staticmethod
    def done_at(b, acct: str):
        """When the bet finished for this account."""
        if acct == "safe" and b["sold"] is not None:
            return b["sold_at"]
        return b["final_at"]

    def profit(self, b, acct: str):
        p = self.payout(b, acct)
        return None if p is None else p - (b["stake"] if b[acct] else 0.0)

    def in_play(self, acct: str) -> float:
        """Money sitting in bets that haven't finished for this account."""
        return sum(b["stake"] for b in self.bets.values()
                   if b[acct] and self.payout(b, acct) is None)

    def balance(self, acct: str) -> float:
        """Cash plus open bets at cost. Changes only when a bet finishes."""
        return self.cash(acct) + self.in_play(acct)

    def cash(self, acct: str) -> float:
        """Money not tied up in open bets."""
        bal = START_BALANCE
        for b in self.bets.values():
            if not b[acct]:
                continue
            bal -= b["stake"]
            p = self.payout(b, acct)
            if p is not None:
                bal += p
        return bal

    def stats(self, acct: str, since: float = 0.0):
        """(wins, losses, profit) for bets that finished after `since`."""
        wins = losses = 0
        pnl = 0.0
        for b in self.bets.values():
            pr = self.profit(b, acct)
            if pr is None or not b[acct] or b["final"] == "void":
                continue
            if (self.done_at(b, acct) or 0) < since:
                continue
            pnl += pr
            if pr > 0:
                wins += 1
            else:
                losses += 1
        return wins, losses, pnl

    def open_count(self):
        return sum(1 for b in self.bets.values() if b["final"] is None)

    def summary_line(self) -> str:
        return (f"{SAFE_NAME}: ${self.balance('safe'):,.2f}  |  "
                f"{RISKY_NAME}: ${self.balance('risky'):,.2f}")

    # ------------------------------------------------ logging and reports
    def log(self, b):
        """Appends a finished bet to the CSV log for later analysis."""
        new = not os.path.exists(BETS_FILE)
        try:
            with open(BETS_FILE, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["opened", "ticker", "name", "stake", "entry", "target",
                                "high_after_entry", "hit_target", "favorite_won",
                                f"{SAFE_NAME}_profit", f"{RISKY_NAME}_profit"])
                sp, rp = self.profit(b, "safe"), self.profit(b, "risky")
                w.writerow([
                    time.strftime("%Y-%m-%d %H:%M", time.localtime(b["opened"])), b["ticker"],
                    b["name"], b["stake"], b["entry"], b["target"], round(b["high"], 4),
                    b["sold"] is not None, b["final"] == "yes",
                    round(sp, 2) if sp is not None else "", round(rp, 2) if rp is not None else "",
                ])
        except OSError as e:
            print("[bet log write failed]", e, flush=True)

    def report(self, hours: float = 24) -> str:
        since = time.time() - hours * 3600
        placed = sum(1 for b in self.bets.values() if b["opened"] >= since)
        lines = [f"Last {hours:g} hours: {placed} bets placed, {self.open_count()} still open", ""]
        for acct, name, word in (("safe", SAFE_NAME, f"sold at {SELL_MULTIPLE:g}x"),
                                 ("risky", RISKY_NAME, "won")):
            w24, l24, p24 = self.stats(acct, since)
            wa, la, pa = self.stats(acct)
            rate = f"{wa / (wa + la) * 100:.0f}%" if wa + la else "n/a"
            lines += [
                f"{name}",
                f"  Balance ${self.balance(acct):,.2f} (started ${START_BALANCE:,.0f}), "
                f"${self.in_play(acct):,.0f} in open bets",
                f"  Last {hours:g}h: {w24} {word}, {l24} lost, profit ${p24:+,.2f}",
                f"  All time: {wa} {word}, {la} lost ({rate}), profit ${pa:+,.2f}",
                "",
            ]
        return "\n".join(lines).rstrip()

    def recent(self, n: int = 15) -> str:
        lines = [self.summary_line()]
        for b in sorted(self.bets.values(), key=lambda b: b["opened"], reverse=True)[:n]:
            if b["final"] == "void":
                state = "VOID, refunded"
            else:
                sp, rp = self.profit(b, "safe"), self.profit(b, "risky")
                s_txt = f"{SAFE_NAME} {sp:+.2f}" if sp is not None else \
                        f"{SAFE_NAME} open (high {b['high'] * 100:.0f}c / {b['target'] * 100:.0f}c)"
                r_txt = f"{RISKY_NAME} {rp:+.2f}" if rp is not None else f"{RISKY_NAME} holding"
                state = f"{s_txt}  |  {r_txt}"
            lines.append(f"  {time.strftime('%a %H:%M', time.localtime(b['opened']))}  "
                         f"{b['name'][:35]}  in {b['entry'] * 100:.0f}c  {state}")
        return "\n".join(lines)


def name_of(watcher, ticker: str) -> str:
    title = watcher.title.get(event_of(ticker))
    code = ticker.rsplit("-", 1)[-1]
    return f"{code} in {title}" if title else ticker


async def sold_alert(bets: PaperBets, b):
    if not b["safe"]:
        return
    await asyncio.to_thread(
        send_alert, f"{SAFE_NAME} SOLD at {b['sold'] * 100:.0f}c: +${bets.profit(b, 'safe'):.2f}",
        f"{b['name']}\nBought ${b['stake']:.0f} at {b['entry'] * 100:.0f}c, "
        f"sold at {b['sold'] * 100:.0f}c. {RISKY_NAME} keeps holding.\n"
        f"{bets.summary_line()}\n{b['ticker']}", GREEN)


async def final_alert(bets: PaperBets, b):
    if b["final"] == "void":
        title, color = "Market voided, bets refunded", BLUE
        result = ""
    else:
        won = b["final"] == "yes"
        sp, rp = bets.profit(b, "safe"), bets.profit(b, "risky")
        if not won and b["sold"] is None:
            title, color = f"LOST: favorite lost, never hit {b['target'] * 100:.0f}c", RED
        else:
            title, color = f"Final: favorite {'WON' if won else 'LOST'}", BLUE
        safe_txt = (f"sold at {b['sold'] * 100:.0f}c, {sp:+.2f}" if b["sold"] is not None
                    else f"never sold, {sp:+.2f}") if b["safe"] else "skipped, balance too low"
        risky_txt = f"held to the end, {rp:+.2f}" if b["risky"] else "skipped, balance too low"
        result = (f"Bought at {b['entry'] * 100:.0f}c, best price after {b['high'] * 100:.0f}c\n"
                  f"{SAFE_NAME}: {safe_txt}\n{RISKY_NAME}: {risky_txt}\n")
    body = f"{b['name']}\n{result}{bets.summary_line()}\n{b['ticker']}"
    await asyncio.to_thread(send_alert, title, body, color)


async def daily_report_loop(watcher):
    """Sends the daily report at REPORT_HOUR local time."""
    bets = watcher.bets
    if not bets.last_report and time.localtime().tm_hour >= REPORT_HOUR:
        bets.last_report = time.strftime("%Y-%m-%d")  # first run after report time: start tomorrow
    while True:
        today = time.strftime("%Y-%m-%d")
        if time.localtime().tm_hour >= REPORT_HOUR and bets.last_report != today:
            bets.last_report = today
            watcher.save()
            await asyncio.to_thread(send_alert, f"Daily report, {time.strftime('%a %b %d')}",
                                    bets.report(), BLUE)
        await asyncio.sleep(60)


async def settle_loop(watcher):
    """Every 60 seconds, asks Kalshi whether markets with paper bets have finished."""
    bets = watcher.bets
    while True:
        await asyncio.sleep(60)
        for b in [b for b in bets.bets.values() if b["final"] is None]:
            res = await asyncio.to_thread(market_result, b["ticker"])
            if res is None:
                continue
            if res == "yes" and b["sold"] is None:  # won without a recorded sell: target was passed
                b["sold"], b["sold_at"] = b["target"], time.time()
                await sold_alert(bets, b)
            b["final"], b["final_at"] = res, time.time()
            if res != "void":
                bets.log(b)
            watcher.save()
            await final_alert(bets, b)


async def handle_alert(watcher: Watcher, ticker: str, open_price: float, peak: float, price: float):
    name = await asyncio.to_thread(market_title, ticker)
    title = f"Favorite down to {price * 100:.0f}c"
    if ticker in watcher.set1_lost:
        title = f"Favorite lost set 1 ({watcher.set1_lost[ticker][1]}), down to {price * 100:.0f}c"
    body = (f"{name}\nAt start {open_price * 100:.0f}c, peak {peak * 100:.0f}c, "
            f"now {price * 100:.0f}c\n{ticker}")
    if LIVE_ONLY and watcher.started(ticker, time.time()) is None:
        body += "\n(start time unknown, check the match is live)"
    ask = watcher.last_ask.get(ticker, 0.0)
    entry = ask if 0 < ask < 1 and ask - price <= MAX_SPREAD else price  # you buy at the ask
    b = watcher.bets.open(ticker, name_of(watcher, ticker), entry, time.time())
    body += (f"\nPaper bets: ${b['stake']:.0f} at {entry * 100:.0f}c. "
             f"{SAFE_NAME} sells at {b['target'] * 100:.0f}c, {RISKY_NAME} holds to the end."
             f"\n{watcher.bets.summary_line()}")
    watcher.save()
    await asyncio.to_thread(send_alert, title, body, ORANGE)


async def run(watcher: Watcher, key):
    async with websockets.connect(WS_URL, additional_headers=auth_headers(key)) as ws:
        await ws.send(json.dumps({
            "id": 1,
            "cmd": "subscribe",
            "params": {"channels": ["ticker"]},
        }))
        print(f"Connected. Watching {', '.join(SERIES_PREFIXES)} "
              f"(favorite >= {FAVORITE_MIN:.2f}, alert <= {DROP_BELOW:.2f})")

        async for raw in ws:
            data = json.loads(raw)
            kind = data.get("type")
            if kind == "error":
                print("Kalshi error:", data.get("msg"))
                continue
            if kind != "ticker":
                continue

            msg = data.get("msg", {})
            ticker = msg.get("market_ticker", "")
            watcher.all_updates += 1
            if not ticker.upper().startswith(SERIES_PREFIXES):
                continue
            watcher.tennis_updates += 1

            price = watcher.price_from(msg)
            if price is None:
                continue

            now = time.time()
            def num(k):
                try:
                    return float(msg.get(k) or 0)
                except ValueError:
                    return 0.0
            bid, ask = num("yes_bid_dollars"), num("yes_ask_dollars")
            if watcher.rec:
                watcher.rec.tick(now, ticker, round(price, 4), bid, ask)
            if ask > 0:
                watcher.last_ask[ticker] = ask
            sold = watcher.bets.on_price(ticker, bid, price, now)
            if sold:
                watcher.save()
                asyncio.create_task(sold_alert(watcher.bets, sold))

            hit = watcher.update(ticker, price, now)
            if hit:
                asyncio.create_task(handle_alert(watcher, ticker, *hit))


async def start_time_loop(watcher: Watcher):
    """Every 30 seconds, looks up start times for new tennis events."""
    while True:
        now = time.time()
        events = sorted({event_of(t) for t in watcher.first_seen})
        todo = [e for e in events if (e not in watcher.start or e not in watcher.milestone)
                and now - watcher.start_checked.get(e, 0) > 600]
        if todo:
            found, titles, mids = await asyncio.to_thread(fetch_start_times, todo)
            watcher.start.update(found)
            watcher.title.update(titles)
            watcher.milestone.update(mids)
            if watcher.rec:
                for t in watcher.first_seen:
                    e = event_of(t)
                    if e in found or e in titles:
                        watcher.rec.market(t, event=e, title=watcher.title.get(e),
                                           start_ts=watcher.start.get(e))
            for e in todo:
                if e not in found or e not in mids:
                    watcher.start_checked[e] = now
        await asyncio.sleep(30)


def command_reader(loop, queue: asyncio.Queue):
    """Reads commands typed in the terminal (runs in a background thread)."""
    while True:
        try:
            cmd = input()
        except (EOFError, OSError):
            return
        loop.call_soon_threadsafe(queue.put_nowait, cmd.strip().lower())


async def command_loop(watcher: Watcher):
    queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    threading.Thread(target=command_reader, args=(loop, queue), daemon=True).start()
    while True:
        cmd = await queue.get()
        if cmd in ("games", "g"):
            print(watcher.games_report(), flush=True)
        elif cmd in ("games all", "ga"):
            print(watcher.games_report(show_all=True), flush=True)
        elif cmd in ("bets", "b"):
            print(watcher.bets.recent(), flush=True)
        elif cmd == "data":
            print(watcher.rec.counts() if watcher.rec else "Recording is off (RECORD=false).",
                  flush=True)
        elif cmd == "score":
            await show_live_data(watcher)
        elif cmd in ("report", "r"):
            print(watcher.bets.report(), flush=True)
        elif cmd == "report send":
            await asyncio.to_thread(send_alert, "Report (sent by hand)", watcher.bets.report(), BLUE)
        elif cmd:
            print("Commands: games, games all, bets, report, report send, score, data", flush=True)


async def save_loop(watcher: Watcher):
    """Saves state every 30 seconds so a crash or restart loses almost nothing."""
    while True:
        await asyncio.sleep(30)
        watcher.lock_all(time.time())
        watcher.save()


async def live_score_loop(watcher: Watcher):
    """Every 15 seconds, pulls live scores for started matches with an undecided favorite."""
    while True:
        await asyncio.sleep(15)
        if not FIRST_SET_FILTER:
            continue
        now = time.time()
        events = sorted({event_of(t) for t in watcher.first_seen
                         if watcher.started(t, now) and watcher.is_favorite(t)
                         and t not in watcher.decided and t not in watcher.alerted
                         and t not in watcher.set1_lost and event_of(t) in watcher.milestone})
        if events:
            by_mid = {watcher.milestone[e]: e for e in events}
            try:
                datas = []
                mids = list(by_mid)
                for i in range(0, len(mids), 100):
                    datas += await asyncio.to_thread(fetch_live_data, mids[i:i + 100])
            except Exception as e:
                print("[live score lookup failed]", e, flush=True)
                datas = []
            for d in datas:
                e = by_mid.get(d.get("milestone_id"))
                if e and isinstance(d.get("details"), dict):
                    watcher.apply_live(e, d["details"], now)
        # check matches waiting after a lost first set (price already low, or grace expired)
        for t in list(watcher.set1_lost):
            hit = watcher.check_set1(t, now)
            if hit:
                watcher.save()
                asyncio.create_task(handle_alert(watcher, t, *hit))


async def recorder_loop(watcher: Watcher):
    """Saves queued data every 5 seconds. Every 30 seconds, records live scores for all
    live matches and fetches final results for finished ones."""
    rec = watcher.rec
    opens_written = set()
    tick = 0
    while True:
        await asyncio.sleep(5)
        tick += 1
        now = time.time()
        for t, o in watcher.open.items():  # opening prices locked since last time
            if t not in opens_written:
                opens_written.add(t)
                rec.market(t, event=event_of(t), open_price=o)
        if tick % 6 == 0:
            live = [e for e, ts in watcher.start.items()
                    if now >= ts and now - ts < 8 * 3600
                    and e in watcher.milestone and e not in rec.resolved]
            by_mid = {watcher.milestone[e]: e for e in live}
            mids = list(by_mid)
            finished = []
            for i in range(0, len(mids), 100):
                try:
                    datas = await asyncio.to_thread(fetch_live_data, mids[i:i + 100])
                except Exception as ex:
                    print("[recorder live data failed]", ex, flush=True)
                    break
                for d in datas:
                    e = by_mid.get(d.get("milestone_id"))
                    det = d.get("details")
                    if not e or not isinstance(det, dict):
                        continue
                    rec.score(now, e, det)
                    if det.get("winner") or det.get("status") == "closed":
                        finished.append(e)
            for e in finished:
                try:
                    markets = await asyncio.to_thread(fetch_event_results, e)
                except Exception as ex:
                    print("[recorder result lookup failed]", e, ex, flush=True)
                    continue
                results = [(m.get("result") or "").lower() for m in markets]
                for m, res in zip(markets, results):
                    rec.market(m["ticker"], event=e, title=watcher.title.get(e),
                               player=m.get("yes_sub_title"), start_ts=watcher.start.get(e),
                               result=res or None)
                if results and all(r in ("yes", "no", "void") for r in results):
                    rec.resolved.add(e)
        try:
            rec.flush()
        except Exception as ex:
            print("[recorder write failed]", ex, flush=True)


async def show_live_data(watcher: Watcher):
    """Prints Kalshi's raw live data for up to 3 live matches (for building set tracking)."""
    now = time.time()
    live = [e for e, ts in watcher.start.items()
            if now >= ts and now - ts < 4 * 3600 and e in watcher.milestone]
    if not live:
        print("No live matches with a milestone id yet. Try again in a minute.", flush=True)
        return
    picks = live[:3]
    try:
        datas = await asyncio.to_thread(fetch_live_data, [watcher.milestone[e] for e in picks])
    except Exception as e:
        print("[live data failed]", e, flush=True)
        return
    by_mid = {d.get("milestone_id"): d for d in datas}
    for e in picks:
        print(f"===== {watcher.title.get(e, e)}  ({e})", flush=True)
        print(json.dumps(by_mid.get(watcher.milestone[e], "no live data returned"), indent=2),
              flush=True)


async def status_loop(watcher: Watcher):
    """Prints a heartbeat so you know the bot is alive and receiving data."""
    while True:
        await asyncio.sleep(STATUS_MINUTES * 60)
        now = time.time()
        watcher.lock_all(now)
        watcher.save()
        favorites = [t for t in watcher.first_seen if watcher.is_favorite(t) and t not in watcher.alerted]
        live = [t for t in favorites if watcher.started(t, now)]
        price = lambda t: watcher.last_seen.get(t, [1])[0]
        closest = sorted(live, key=price)[:3]
        closest_txt = ", ".join(f"{t} {price(t) * 100:.0f}c" for t in closest) or "none"
        print(f"[{time.strftime('%H:%M')}] Alive. Last {STATUS_MINUTES:g} min: "
              f"{watcher.all_updates} Kalshi updates, {watcher.tennis_updates} tennis. "
              f"Tracking {len(watcher.first_seen)} tennis markets, {len(favorites)} favorites "
              f"({len(live)} live), "
              f"{len(watcher.alerted)} alerts sent. Lowest live favorites: {closest_txt}", flush=True)
        print(f"        {watcher.bets.summary_line()}  |  {watcher.bets.open_count()} bets open",
              flush=True)
        watcher.all_updates = 0
        watcher.tennis_updates = 0


async def main():
    if not KEY_ID:
        sys.exit("Set KALSHI_KEY_ID in your .env file.")
    key = load_key()
    watcher = Watcher()  # kept across reconnects so peaks and alerts survive
    watcher.load()
    status_task = asyncio.create_task(status_loop(watcher))  # noqa: F841 keep a reference
    start_task = asyncio.create_task(start_time_loop(watcher))  # noqa: F841
    command_task = asyncio.create_task(command_loop(watcher))  # noqa: F841
    settle_task = asyncio.create_task(settle_loop(watcher))  # noqa: F841
    save_task = asyncio.create_task(save_loop(watcher))  # noqa: F841
    report_task = asyncio.create_task(daily_report_loop(watcher))  # noqa: F841
    live_task = asyncio.create_task(live_score_loop(watcher))  # noqa: F841
    if RECORD:
        watcher.rec = Recorder(DB_FILE)
        rec_task = asyncio.create_task(recorder_loop(watcher))  # noqa: F841
        print(f"Recording data to {DB_FILE}. Type data to see how much is saved.", flush=True)
    print("Commands: type games, bets, report, or report send, then press Enter.")
    delay = 1
    try:
        while True:
            try:
                await run(watcher, key)
                delay = 1
            except Exception as e:
                print(f"Disconnected ({e}). Reconnecting in {delay}s", flush=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
    finally:
        watcher.save()  # runs on Ctrl+C too
        if watcher.rec:
            watcher.rec.flush()
        print(f"Saved {STATE_FILE}.", flush=True)


if __name__ == "__main__":
    if "--test-alert" in sys.argv:
        send_alert("Kalshi bot test", "Alerts work. You will get these on your phone.")
    else:
        try:
            asyncio.run(main())
        except KeyboardInterrupt:
            print("Stopped.")