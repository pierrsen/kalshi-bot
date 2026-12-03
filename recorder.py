"""
Records every tennis price update, live score change and final result into a SQLite
database (market_data.db) so you can backtest betting rules later.

Tables:
    ticks    one row per price update:  ts, ticker, price, bid, ask
    scores   one row per score change:  ts, event, status, completed_sets, score, details (raw JSON)
    markets  one row per market:        ticker, event, title, player, start_ts, open_price, result

Open the file with any SQLite tool (DB Browser for SQLite is free) or with pandas:
    import sqlite3, pandas as pd
    con = sqlite3.connect("market_data.db")
    ticks = pd.read_sql("select * from ticks where ticker = ?", con, params=[ticker])
"""

import json
import sqlite3
import time

SCHEMA = """
create table if not exists ticks (
    ts real not null, ticker text not null, price real, bid real, ask real
);
create index if not exists ticks_ticker_ts on ticks (ticker, ts);

create table if not exists scores (
    ts real not null, event text not null, status text, completed_sets integer,
    score text, details text
);
create index if not exists scores_event_ts on scores (event, ts);

create table if not exists markets (
    ticker text primary key, event text, title text, player text,
    start_ts real, open_price real, result text, updated real
);
"""


class Recorder:
    def __init__(self, path: str):
        self.path = path
        self.con = sqlite3.connect(path)
        self.con.execute("pragma journal_mode=wal")
        self.con.executescript(SCHEMA)
        self.ticks = []
        self.scores = []
        self.markets = {}
        self.last_score = {}  # event -> last details JSON written
        self.resolved = {r[0] for r in self.con.execute(
            "select distinct event from markets where result in ('yes', 'no', 'void')")}

    def tick(self, ts, ticker, price, bid, ask):
        self.ticks.append((ts, ticker, price, bid or None, ask or None))

    def score(self, ts, event, details: dict):
        raw = json.dumps(details, sort_keys=True)
        if self.last_score.get(event) == raw:
            return
        self.last_score[event] = raw
        s1 = details.get("competitor1_round_scores") or []
        s2 = details.get("competitor2_round_scores") or []
        text = " ".join(f"{a.get('score', 0)}-{b.get('score', 0)}" for a, b in zip(s1, s2))
        self.scores.append((ts, event, details.get("status"),
                            details.get("completed_rounds"), text, raw))

    def market(self, ticker, **fields):
        """Queues an update for one market row. Only the given fields change."""
        self.markets.setdefault(ticker, {}).update(fields)

    def flush(self):
        if not (self.ticks or self.scores or self.markets):
            return
        with self.con:
            if self.ticks:
                self.con.executemany("insert into ticks values (?, ?, ?, ?, ?)", self.ticks)
            if self.scores:
                self.con.executemany("insert into scores values (?, ?, ?, ?, ?, ?)", self.scores)
            for ticker, f in self.markets.items():
                self.con.execute("insert or ignore into markets (ticker) values (?)", (ticker,))
                f = dict(f, updated=time.time())
                cols = ", ".join(f"{k} = ?" for k in f)
                self.con.execute(f"update markets set {cols} where ticker = ?",
                                 (*f.values(), ticker))
        self.ticks, self.scores, self.markets = [], [], {}

    def counts(self) -> str:
        n = {t: self.con.execute(f"select count(*) from {t}").fetchone()[0]
             for t in ("ticks", "scores", "markets")}
        done = self.con.execute(
            "select count(*) from markets where result in ('yes', 'no')").fetchone()[0]
        events = self.con.execute("select count(distinct event) from markets").fetchone()[0]
        return (f"{self.path}: {n['ticks']:,} price updates, {n['scores']:,} score changes, "
                f"{n['markets']:,} markets in {events:,} matches, {done:,} with final results")