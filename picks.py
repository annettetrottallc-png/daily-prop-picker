"""Daily prop / spread / moneyline picker.

Pulls lines from The Odds API for NBA, NFL, college football and college
basketball, estimates a no-vig "fair" probability for every two-sided market
from the market consensus (Pinnacle when it is available, otherwise the median
across books), and keeps the best-priced side at a book you can bet where the
price beats fair value. The top picks (mixing player props, spreads and
moneylines) are sent to a Telegram chat.

Secrets come from environment variables only and are never printed:
  ODDS_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""

from __future__ import annotations

import json
import os
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Callable
from zoneinfo import ZoneInfo

import requests

API_HOST = "https://api.the-odds-api.com"
ET = ZoneInfo("America/New_York")

SPORTS = {
    "basketball_nba": ("NBA", "🏀"),
    "americanfootball_nfl": ("NFL", "🏈"),
    "americanfootball_ncaaf": ("CFB", "🏈"),
    "basketball_ncaab": ("CBB", "🏀"),
}

PRA = "player_points_rebounds_assists"

PROP_MARKETS = {
    "basketball_nba": [PRA, "player_points", "player_rebounds", "player_assists", "player_threes"],
    "americanfootball_nfl": ["player_pass_yds", "player_rush_yds", "player_reception_yds", "player_receptions"],
    "americanfootball_ncaaf": ["player_pass_yds", "player_rush_yds", "player_reception_yds"],
    "basketball_ncaab": [PRA, "player_points", "player_rebounds"],
}

# NBA gets props pulled for more games than the other sports.
PROP_EVENTS_OVERRIDE = {"basketball_nba": 7}

MARKET_LABELS = {
    "h2h": "Moneyline",
    "spreads": "Spread",
    "totals": "game total",
    PRA: "PRA (pts+reb+ast)",
    "player_points": "pts",
    "player_rebounds": "reb",
    "player_assists": "ast",
    "player_threes": "3PM",
    "player_pass_yds": "pass yds",
    "player_rush_yds": "rush yds",
    "player_reception_yds": "rec yds",
    "player_receptions": "receptions",
}

# Books used only as a price reference, never recommended (offshore, sharp or exchange).
REFERENCE_ONLY = {
    "pinnacle", "bovada", "betonlineag", "mybookieag", "lowvig", "betus",
    "betfair_ex_eu", "betfair_ex_uk", "matchbook", "betfair_sb_uk", "onexbet",
    "marathonbet", "unibet_eu", "everygame", "coolbet", "nordicbet", "betsson",
    "williamhill", "sport888", "gtbets", "suprabets", "tipico_de",
}
SHARP_BOOK = "pinnacle"


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class Config:
    num_picks: int = 10
    hours_ahead: int = 20
    featured_regions: str = "us,eu"
    prop_regions: str = "us"
    prop_events_per_sport: int = 4
    credit_budget: int = 130
    min_edge: float = 0.015       # 1.5% expected value
    max_edge: float = 0.15        # above this the line is probably stale or an error
    min_books: int = 3
    min_american: int = -250
    max_american: int = 250
    max_picks_per_game: int = 2
    bet_books: frozenset[str] = frozenset()

    @classmethod
    def from_env(cls) -> "Config":
        books = os.environ.get("BET_BOOKS", "").strip()
        return cls(
            num_picks=env_int("NUM_PICKS", 10),
            hours_ahead=env_int("HOURS_AHEAD", 20),
            featured_regions=os.environ.get("FEATURED_REGIONS", "us,eu"),
            prop_regions=os.environ.get("PROP_REGIONS", "us"),
            prop_events_per_sport=env_int("PROP_EVENTS_PER_SPORT", 4),
            credit_budget=env_int("CREDIT_BUDGET", 130),
            min_edge=env_float("MIN_EDGE", 0.015),
            max_edge=env_float("MAX_EDGE", 0.15),
            min_books=env_int("MIN_BOOKS", 3),
            bet_books=frozenset(b.strip() for b in books.split(",") if b.strip()),
        )

    def can_bet_at(self, book: str) -> bool:
        if self.bet_books:
            return book in self.bet_books
        return book not in REFERENCE_ONLY


# ---------------------------------------------------------------- odds math

def decimal_to_american(dec: float) -> int:
    if dec >= 2.0:
        return round((dec - 1) * 100)
    return round(-100 / (dec - 1))


def fmt_american(dec: float) -> str:
    a = decimal_to_american(dec)
    return f"+{a}" if a > 0 else str(a)


def fair_to_american(p: float) -> str:
    return fmt_american(1 / p)


def no_vig(dec_a: float, dec_b: float) -> tuple[float, float]:
    ia, ib = 1 / dec_a, 1 / dec_b
    total = ia + ib
    return ia / total, ib / total


# ---------------------------------------------------------------- API client

class OddsClient:
    def __init__(self, api_key: str, session: requests.Session | None = None):
        self.api_key = api_key
        self.session = session or requests.Session()
        self.credits_used_this_run = 0
        self.remaining: int | None = None

    def get(self, path: str, params: dict) -> list | dict:
        resp = self.session.get(
            API_HOST + path,
            params=params,
            headers={"x-api-key": self.api_key, "Accept-Encoding": "gzip"},
            timeout=30,
        )
        last = resp.headers.get("x-requests-last")
        if last and last.isdigit():
            self.credits_used_this_run += int(last)
        rem = resp.headers.get("x-requests-remaining")
        if rem is not None:
            try:
                self.remaining = int(float(rem))
            except ValueError:
                pass
        if resp.status_code != 200:
            # Never include the key; the request URL does not contain it.
            raise RuntimeError(f"Odds API {resp.status_code} on {path}: {resp.text[:200]}")
        return resp.json()


# ---------------------------------------------------------------- candidates

@dataclass
class Pick:
    sport: str
    event_id: str
    matchup: str
    commence: datetime
    market: str
    selection: str           # "Lakers", "Over", "Under"
    player: str | None
    point: float | None
    book: str
    price: float             # decimal
    fair_prob: float
    n_books: int
    anchor: str              # "Pinnacle" or "consensus"
    side_prices: dict[str, float] = field(default_factory=dict)   # every book's price on this side
    book_fair: dict[str, float] = field(default_factory=dict)     # every book's no-vig prob for this side
    research_adj: float = 0.0                                     # nudge from the news/stats review
    research: dict | None = None                                  # write-up from the news/stats review

    @property
    def edge(self) -> float:
        return self.fair_prob * self.price - 1

    @property
    def kind(self) -> str:
        if self.market == "h2h":
            return "moneyline"
        if self.market == "spreads":
            return "spread"
        if self.market == "totals":
            return "total"
        return "prop"

    @property
    def agreement(self) -> float:
        """Share of books whose own no-vig odds also make this price +EV."""
        if not self.book_fair:
            return 0.0
        return sum(1 for prob in self.book_fair.values() if prob * self.price > 1) / len(self.book_fair)

    @property
    def score(self) -> float:
        """Single strength score: drives the ranking and the grade."""
        s = self.edge * 100
        s += 1.5 if self.anchor == "Pinnacle" else 0
        s += 2 * self.agreement
        s += min(self.n_books, 10) * 0.15
        s += 1.0 if self.market == PRA else 0          # Kelvin's favourite market
        return s + self.research_adj

    @property
    def side_key(self) -> tuple:
        # Identifies the bet regardless of side, so we never send both sides.
        return (self.event_id, self.market, self.player)


def two_way_groups(event: dict) -> dict[tuple, dict[str, dict[str, float]]]:
    """Group outcomes into two-sided markets.

    Returns {(market, player, line_key): {book: {selection: decimal_price}}}.
    For spreads the line_key is the absolute spread so both sides pair up;
    for props it is the player's line; for moneylines it is None.
    """
    groups: dict[tuple, dict[str, dict[str, float]]] = defaultdict(lambda: defaultdict(dict))
    for bm in event.get("bookmakers", []):
        book = bm.get("key")
        for mk in bm.get("markets", []):
            key = mk.get("key")
            for o in mk.get("outcomes", []):
                price = o.get("price")
                if not price or price <= 1:
                    continue
                point = o.get("point")
                if key == "h2h":
                    gk = (key, None, None)
                    sel = o["name"]
                elif key == "spreads":
                    if point is None:
                        continue
                    gk = (key, None, abs(float(point)))
                    sel = f"{o['name']}|{float(point)}"
                elif key == "totals":
                    if point is None:
                        continue
                    gk = (key, None, float(point))
                    sel = o["name"]  # Over / Under
                else:
                    player = o.get("description")
                    if not player or point is None:
                        continue
                    gk = (key, player, float(point))
                    sel = o["name"]  # Over / Under
                groups[gk][book][sel] = float(price)
    return groups


def candidates_from_event(event: dict, sport: str, cfg: Config) -> list[Pick]:
    picks: list[Pick] = []
    matchup = f"{event['away_team']} @ {event['home_team']}"
    commence = datetime.fromisoformat(event["commence_time"].replace("Z", "+00:00"))
    for (market, player, line), books in two_way_groups(event).items():
        # Keep only books quoting exactly two sides that form a pair.
        paired: dict[str, tuple[tuple[str, float], tuple[str, float]]] = {}
        for book, sides in books.items():
            if len(sides) != 2:
                continue
            (s1, p1), (s2, p2) = sorted(sides.items())
            if market == "spreads":
                # Sides must be opposite numbers (e.g. -3.5 / +3.5) on different teams.
                t1, n1 = s1.rsplit("|", 1)
                t2, n2 = s2.rsplit("|", 1)
                if t1 == t2 or float(n1) != -float(n2):
                    continue
            paired[book] = ((s1, p1), (s2, p2))
        if len(paired) < cfg.min_books:
            continue

        sel_names = {s for pair in paired.values() for s, _ in pair}
        if len(sel_names) != 2:
            continue
        sel_a, sel_b = sorted(sel_names)

        probs_a = {}
        for book, ((s1, p1), (s2, p2)) in paired.items():
            pa, pb = no_vig(p1, p2) if s1 == sel_a else no_vig(p2, p1)
            probs_a[book] = pa
        if SHARP_BOOK in probs_a:
            fair_a, anchor = probs_a[SHARP_BOOK], "Pinnacle"
        else:
            fair_a, anchor = statistics.median(probs_a.values()), "consensus"

        for sel, fair in ((sel_a, fair_a), (sel_b, 1 - fair_a)):
            best_book, best_price = None, 0.0
            for book, pair in paired.items():
                if not cfg.can_bet_at(book):
                    continue
                price = dict(pair)[sel]
                if price > best_price:
                    best_book, best_price = book, price
            if not best_book:
                continue
            team, point = sel, None
            if market == "spreads":
                team, num = sel.rsplit("|", 1)
                point = float(num)
            elif market != "h2h":
                point = line  # props and game totals
            is_a = sel == sel_a
            picks.append(Pick(
                sport=sport, event_id=event["id"], matchup=matchup, commence=commence,
                market=market, selection=team, player=player, point=point,
                book=best_book, price=best_price, fair_prob=fair,
                n_books=len(paired), anchor=anchor,
                side_prices={b: dict(pair)[sel] for b, pair in paired.items()},
                book_fair={b: (pa if is_a else 1 - pa) for b, pa in probs_a.items()},
            ))
    return picks


def qualifies(p: Pick, cfg: Config) -> bool:
    am = decimal_to_american(p.price)
    in_range = cfg.min_american <= am <= cfg.max_american
    return in_range and cfg.min_edge <= p.edge <= cfg.max_edge


def choose(picks: list[Pick], cfg: Config, limit: int | None = None) -> list[Pick]:
    """Strongest first, while making sure each bet type is represented when one qualifies.

    Rules: never both sides of a market, at most `max_picks_per_game` per game, and one
    prop per player (PRA and points on the same player are basically the same bet).
    """
    limit = limit or cfg.num_picks
    pool = sorted((p for p in picks if qualifies(p, cfg)), key=lambda p: p.score, reverse=True)
    chosen: list[Pick] = []
    used_sides: set[tuple] = set()
    used_players: set[tuple] = set()
    per_game: dict[str, int] = defaultdict(int)

    def try_add(p: Pick) -> bool:
        player_key = (p.event_id, p.player) if p.player else None
        if (any(c is p for c in chosen) or p.side_key in used_sides
                or (player_key and player_key in used_players)
                or per_game[p.event_id] >= cfg.max_picks_per_game):
            return False
        chosen.append(p)
        used_sides.add(p.side_key)
        if player_key:
            used_players.add(player_key)
        per_game[p.event_id] += 1
        return True

    seeds = (lambda p: p.market == PRA, lambda p: p.kind == "prop", lambda p: p.kind == "spread",
             lambda p: p.kind == "total", lambda p: p.kind == "moneyline")
    for want in seeds:
        for p in pool:
            if want(p) and try_add(p):
                break
    for p in pool:
        if len(chosen) >= limit:
            break
        try_add(p)
    return sorted(chosen, key=lambda p: p.score, reverse=True)[:limit]


# ---------------------------------------------------------------- formatting

BOOK_NAMES = {
    "draftkings": "DraftKings", "fanduel": "FanDuel", "betmgm": "BetMGM",
    "williamhill_us": "Caesars", "betrivers": "BetRivers", "fanatics": "Fanatics",
    "espnbet": "ESPN BET", "hardrockbet": "Hard Rock", "ballybet": "Bally Bet",
    "betparx": "betPARX", "fliff": "Fliff",
}


def describe(p: Pick) -> str:
    if p.market == "h2h":
        return f"{p.selection} ML"
    if p.market == "spreads":
        return f"{p.selection} {p.point:+g}"
    if p.market == "totals":
        return f"Game total {p.selection} {p.point:g}"
    label = MARKET_LABELS.get(p.market, p.market.replace("player_", "").replace("_", " "))
    return f"{p.player} {p.selection} {p.point:g} {label}"


def book_name(key: str) -> str:
    return BOOK_NAMES.get(key, "Pinnacle" if key == SHARP_BOOK else key)


def confidence(p: Pick) -> tuple[str, str]:
    if p.score >= 7:
        return "🟢 Strong", "large edge confirmed across the market"
    if p.score >= 4.5:
        return "🟡 Solid", "clear edge, decent market agreement"
    return "⚪ Lean", "small edge; worth it only at this price"


def stake_pct(p: Pick) -> float:
    """Quarter-Kelly stake as % of bankroll, capped at 2%."""
    kelly = p.edge / (p.price - 1)
    return max(0.25, min(2.0, kelly * 25))


def market_read(p: Pick) -> list[str]:
    implied = 1 / p.price
    lines: list[str] = []
    source = "Pinnacle's no-vig line (the sharpest book)" if p.anchor == "Pinnacle" \
        else f"the no-vig median across {p.n_books} books"
    lines.append(
        f"<b>Price gap:</b> {fmt_american(p.price)} at {book_name(p.book)} needs a {implied:.1%} hit rate "
        f"to break even. {source[0].upper() + source[1:]} puts the true chance at {p.fair_prob:.1%}, "
        f"worth about +${p.edge * 100:.2f} per $100 long-run."
    )
    others = {b: pr for b, pr in p.side_prices.items() if b != p.book}
    if others:
        worse = sum(1 for pr in others.values() if pr < p.price)
        median_price = statistics.median(others.values())
        alt = [(b, pr) for b, pr in others.items() if b in BOOK_NAMES]
        alt_txt = ""
        if alt:
            ob, opr = max(alt, key=lambda x: x[1])
            alt_txt = f" Next best US book: {book_name(ob)} at {fmt_american(opr)}."
        lines.append(
            f"<b>Line shopping:</b> beats {worse} of {len(others)} other books "
            f"(market median {fmt_american(median_price)}).{alt_txt}"
        )
    if p.book_fair:
        positive = sum(1 for prob in p.book_fair.values() if prob * p.price > 1)
        lo, hi = min(p.book_fair.values()), max(p.book_fair.values())
        verdict = "all" if positive == len(p.book_fair) else str(positive)
        lines.append(
            f"<b>Market agreement:</b> {verdict} of {len(p.book_fair)} books' own no-vig odds "
            f"say this price is +EV (their fair range {lo:.1%}–{hi:.1%})."
        )
    return lines


def default_risk(p: Pick) -> str:
    if p.kind == "prop":
        risk = "Props move on lineup news; confirm the player is active and minutes/snaps aren't limited."
    elif p.kind == "spread":
        risk = "Key numbers matter; if the line moves past a half-point, re-check the edge."
    elif p.kind == "total":
        risk = "Totals react to late injury and weather news; re-check if the number moves."
    else:
        risk = "Moneylines lose value as the market corrects; earlier is usually better."
    if p.sport in ("americanfootball_ncaaf", "basketball_ncaab"):
        risk += " College markets are thinner; bet smaller."
    return risk


def kind_label(p: Pick) -> str:
    if p.market == PRA:
        return "Player prop · PRA"
    return {"prop": "Player prop", "spread": "Spread", "total": "Total",
            "moneyline": "Moneyline"}[p.kind]


def format_messages(picks: list[Pick], now_et: datetime, remaining: int | None, used: int,
                    target: int = 10, researched: bool = False) -> list[str]:
    """One summary message, then one detailed message per pick (strongest first)."""
    date = f"{now_et:%a %b} {now_et.day}"
    if not picks:
        return [f"<b>🎯 Daily picks · {date}</b>\n\n"
                "No lines beat fair value by enough today. Sitting out is a pick too."]

    rows = []
    for i, p in enumerate(picks, 1):
        grade = confidence(p)[0].split()[0]
        rows.append(f"{i}. {grade} {escape(describe(p))} <b>{fmt_american(p.price)}</b> "
                    f"{escape(book_name(p.book))}")
    summary = (f"<b>🎯 Daily picks · {date}</b>\n<i>Ranked strongest → weakest</i>\n\n"
               + "\n".join(rows))
    if len(picks) < target:
        summary += f"\n\nOnly {len(picks)} bets cleared the bar today; no filler picks."
    credits = f"Odds API credits this run: {used}" + (f" · left: {remaining}" if remaining is not None else "")
    note = "" if researched else "\nNews/stats research is off (no ANTHROPIC_API_KEY secret)."
    summary += (f"\n\n<i>🟢 Strong · 🟡 Solid · ⚪ Lean. Stakes are ¼-Kelly, % of bankroll. "
                f"Not locks: even strong edges lose often.\n{credits}{note}</i>")

    messages = [summary]
    for i, p in enumerate(picks, 1):
        name, icon = SPORTS[p.sport]
        grade, why = confidence(p)
        start = p.commence.astimezone(ET)
        parts = [
            f"<b>#{i} · {icon} {name} · {kind_label(p)} · {grade}</b>\n"
            f"<b>{escape(describe(p))}</b>  {fmt_american(p.price)} @ {escape(book_name(p.book))}\n"
            f"<i>{escape(p.matchup)} · {start:%-I:%M %p} ET</i>\n"
            f"Fair {fair_to_american(p.fair_prob)} · edge +{p.edge * 100:.1f}% · "
            f"stake {stake_pct(p):.1f}% · {why}"
        ]
        r = p.research or {}
        risk = default_risk(p)
        if r:
            block = ""
            if r.get("headline"):
                block += f"📝 <i>{escape(str(r['headline']))}</i>\n"
            points = [str(x) for x in r.get("points", []) if str(x).strip()]
            if points:
                block += "<b>Research</b>\n" + "\n".join(f"• {escape(x)}" for x in points)
            if r.get("sources"):
                block += "\n<i>Sources: " + escape(", ".join(map(str, r["sources"][:5]))) + "</i>"
            if block:
                parts.append(block.strip())
            if r.get("risk"):
                risk = str(r["risk"])
        parts.append("<b>Market read</b>\n" + "\n".join(f"• {x}" for x in market_read(p)))
        parts.append(f"⚠️ <b>Risk:</b> {escape(risk)}")
        messages.append("\n\n".join(parts))
    return messages


# ---------------------------------------------------------------- research (Claude + web search)

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"

RESEARCH_INSTRUCTIONS = """You are a sharp sports betting analyst. Today is {today} (US Eastern).
Below are candidate bets that already beat the market's no-vig fair odds. Use web search to
research every one of them, then return ONLY a JSON array (no prose before or after).

For player props (especially PRA = points+rebounds+assists): the player's season average and
last 5 and last 10 game numbers for that exact stat, minutes trend, usage changes from
teammates being out, the opponent's defense against that position and its pace, rest or
back-to-back, and current injury/lineup status.
For spreads, totals and moneylines: injuries and lineup news, recent form and ATS/over-under
records, pace and offensive/defensive efficiency, rest and travel, weather for football,
and any notable line movement.

Rules:
- Use real, specific numbers with the timeframe ("27.1 PRA over last 10"). Never invent a
  stat; if you cannot find something, say so.
- verdict "pass" if the player is out/doubtful/on a minutes limit, or news makes the line
  stale or the bet clearly bad. Otherwise "bet".
- adj: +1 if the research clearly supports the bet, 0 if neutral or mixed, -1 if it cuts against it.
- headline: one sentence, max 120 characters, the single best reason (or why to pass).
- points: 3 to 5 bullets, each max 220 characters, the evidence.
- risk: one sentence on what could make it lose.
- sources: short names of the sites you used (e.g. "ESPN", "Basketball Reference").

Output format, one object per candidate, same ids:
[{{"id": 1, "verdict": "bet", "adj": 1, "headline": "...", "points": ["..."], "risk": "...", "sources": ["..."]}}]

Candidates:
{candidates}
"""


def research_payload(picks: list[Pick], now_et: datetime) -> str:
    rows = []
    for i, p in enumerate(picks, 1):
        start = p.commence.astimezone(ET)
        rows.append(
            f"{i}. [{SPORTS[p.sport][0]}] {describe(p)} at {fmt_american(p.price)} ({book_name(p.book)}) | "
            f"{p.matchup}, {start:%a %-I:%M %p} ET | fair win chance {p.fair_prob:.1%}, edge +{p.edge * 100:.1f}%"
        )
    return RESEARCH_INSTRUCTIONS.format(today=f"{now_et:%A %B} {now_et.day}, {now_et.year}",
                                        candidates="\n".join(rows))


def call_claude(api_key: str, prompt: str, model: str, max_searches: int,
                session: requests.Session | None = None) -> str:
    s = session or requests.Session()
    messages: list[dict] = [{"role": "user", "content": prompt}]
    texts: list[str] = []
    for _ in range(6):  # pause_turn continuations
        r = s.post(
            ANTHROPIC_URL,
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": model, "max_tokens": 16000, "messages": messages,
                  "tools": [{"type": "web_search_20250305", "name": "web_search",
                             "max_uses": max_searches}]},
            timeout=600,
        )
        if r.status_code != 200:
            raise RuntimeError(f"Claude API {r.status_code}: {r.text[:200]}")
        data = r.json()
        texts.extend(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        if data.get("stop_reason") != "pause_turn":
            break
        messages.append({"role": "assistant", "content": data["content"]})
    return "".join(texts)


def parse_research(text: str) -> list[dict]:
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end <= start:
        raise ValueError("no JSON array in research reply")
    data = json.loads(text[start:end + 1])
    return [d for d in data if isinstance(d, dict) and "id" in d]


def apply_research(picks: list[Pick], results: list[dict], log: Callable[[str], None] = print) -> list[Pick]:
    by_id = {}
    for d in results:
        try:
            by_id[int(d["id"])] = d
        except (TypeError, ValueError):
            continue
    kept = []
    for i, p in enumerate(picks, 1):
        r = by_id.get(i)
        if not r:
            kept.append(p)
            continue
        if str(r.get("verdict", "bet")).lower() == "pass":
            log(f"research pass: {describe(p)} - {r.get('headline', '')}")
            continue
        try:
            adj = max(-1, min(1, int(r.get("adj", 0))))
        except (TypeError, ValueError):
            adj = 0
        p.research_adj = 1.5 * adj
        p.research = r
        kept.append(p)
    return sorted(kept, key=lambda p: p.score, reverse=True)


# ---------------------------------------------------------------- telegram

def split_chunks(text: str, limit: int = 3900) -> list[str]:
    chunks, current = [], ""
    for block in text.split("\n\n"):
        if current and len(current) + len(block) + 2 > limit:
            chunks.append(current)
            current = block
        else:
            current = f"{current}\n\n{block}" if current else block
    chunks.append(current)
    return chunks


def send_telegram(messages: list[str] | str, token: str, chat_id: str,
                  session: requests.Session | None = None) -> None:
    s = session or requests.Session()
    if isinstance(messages, str):
        messages = [messages]
    for message in messages:
        for chunk in split_chunks(message):
            r = s.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": chunk, "parse_mode": "HTML",
                      "disable_web_page_preview": True},
                timeout=30,
            )
            if r.status_code != 200:
                raise RuntimeError(f"Telegram error {r.status_code}: {r.json().get('description', '')}")


# ---------------------------------------------------------------- main flow

def gather(client: OddsClient, cfg: Config, now: datetime, log: Callable[[str], None] = print) -> list[Pick]:
    start = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    end = (now + timedelta(hours=cfg.hours_ahead)).strftime("%Y-%m-%dT%H:%M:%SZ")
    all_picks: list[Pick] = []
    featured: dict[str, list[dict]] = {}

    for sport in SPORTS:
        try:
            events = client.get(f"/v4/sports/{sport}/odds", {
                "regions": cfg.featured_regions, "markets": "h2h,spreads,totals",
                "oddsFormat": "decimal", "commenceTimeFrom": start, "commenceTimeTo": end,
            })
        except RuntimeError as e:
            log(f"{sport}: {e}")
            continue
        featured[sport] = events
        log(f"{sport}: {len(events)} games in window")
        for ev in events:
            all_picks.extend(candidates_from_event(ev, sport, cfg))

    # Player props: one call per game, so spend on the games with the most books listed.
    for sport, events in featured.items():
        markets = PROP_MARKETS.get(sport)
        if not markets:
            continue
        n_events = PROP_EVENTS_OVERRIDE.get(sport, cfg.prop_events_per_sport) if cfg.prop_events_per_sport else 0
        ranked = sorted(events, key=lambda e: len(e.get("bookmakers", [])), reverse=True)
        for ev in ranked[:n_events]:
            cost = len(markets) * len(cfg.prop_regions.split(","))
            if client.credits_used_this_run + cost > cfg.credit_budget:
                log("Credit budget reached; skipping remaining props.")
                return all_picks
            if client.remaining is not None and client.remaining < cost + 5:
                log("API quota nearly used up; skipping remaining props.")
                return all_picks
            try:
                data = client.get(f"/v4/sports/{sport}/events/{ev['id']}/odds", {
                    "regions": cfg.prop_regions, "markets": ",".join(markets),
                    "oddsFormat": "decimal",
                })
            except RuntimeError as e:
                log(f"props {sport}: {e}")
                continue
            all_picks.extend(candidates_from_event(data, sport, cfg))
    return all_picks


def should_run_now(now_utc: datetime) -> bool:
    """GitHub cron is UTC, so the workflow fires at both 15:00 and 16:00 UTC.
    Only the run that lands in the 11 o'clock ET hour proceeds (handles DST).
    Manual runs (no SCHEDULE) always proceed."""
    schedule = os.environ.get("SCHEDULE", "").strip()
    if not schedule:
        return True
    expected_utc_hour = 15 if now_utc.astimezone(ET).utcoffset() == timedelta(hours=-4) else 16
    return schedule.split()[1] == str(expected_utc_hour)


def main() -> int:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    if not should_run_now(now):
        print("Not the 11 AM ET slot for this time of year; exiting.")
        return 0

    api_key = os.environ.get("ODDS_API_KEY")
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    claude_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    missing = [n for n, v in (("ODDS_API_KEY", api_key), ("TELEGRAM_BOT_TOKEN", token),
                              ("TELEGRAM_CHAT_ID", chat_id)) if not v]
    if missing:
        print(f"Missing secrets: {', '.join(missing)}")
        return 1

    cfg = Config.from_env()
    client = OddsClient(api_key)
    now_et = now.astimezone(ET)
    try:
        candidates = gather(client, cfg, now)
        researched = False
        if claude_key:
            shortlist = choose(candidates, cfg, limit=cfg.num_picks + 6)
            try:
                text = call_claude(claude_key, research_payload(shortlist, now_et),
                                   os.environ.get("RESEARCH_MODEL", "claude-sonnet-5-5"),
                                   env_int("RESEARCH_SEARCHES", 25))
                picks = apply_research(shortlist, parse_research(text))[: cfg.num_picks]
                researched = True
            except Exception as e:  # research is a bonus; fall back to market-only picks
                print(f"Research step failed, sending market-only picks: {e}")
                picks = choose(candidates, cfg)
        else:
            picks = choose(candidates, cfg)
        print(f"{len(candidates)} priced sides checked, {len(picks)} picks chosen; "
              f"credits used {client.credits_used_this_run}, remaining {client.remaining}")
        msgs = format_messages(picks, now_et, client.remaining, client.credits_used_this_run,
                               cfg.num_picks, researched)
    except Exception as e:  # tell the chat something went wrong rather than going silent
        msgs = [f"⚠️ Picker failed today: {escape(str(e)[:300])}"]
        print(msgs[0])
    send_telegram(msgs, token, chat_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
