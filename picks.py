"""Daily prop / spread / moneyline picker.

Pulls lines from The Odds API for NBA, NFL, college football, college
basketball and top European soccer, estimates a no-vig "fair" probability for every market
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
    "americanfootball_nfl": ("NFL", "🏈"),
    "americanfootball_ncaaf": ("CFB", "🏈"),
    "basketball_nba": ("NBA", "🏀"),
    "basketball_ncaab": ("CBB", "🏀"),
    "soccer_epl": ("EPL", "⚽"),
    "soccer_spain_la_liga": ("La Liga", "⚽"),
    "soccer_italy_serie_a": ("Serie A", "⚽"),
    "soccer_germany_bundesliga": ("Bundesliga", "⚽"),
    "soccer_france_ligue_one": ("Ligue 1", "⚽"),
    "soccer_uefa_champs_league": ("UCL", "⚽"),
    "soccer_uefa_europa_league": ("UEL", "⚽"),
}

# Picks are grouped and ranked separately per category.
CATEGORIES = {
    "football": ("🏈 Football", ("americanfootball_nfl", "americanfootball_ncaaf")),
    "basketball": ("🏀 Basketball", ("basketball_nba", "basketball_ncaab")),
    "soccer": ("⚽ Soccer", tuple(k for k in SPORTS if k.startswith("soccer_"))),
}
SPORT_CATEGORY = {s: c for c, (_, sports) in CATEGORIES.items() for s in sports}

PRA = "player_points_rebounds_assists"

PROP_MARKETS = {
    "basketball_nba": [PRA, "player_points", "player_rebounds", "player_assists", "player_threes"],
    "americanfootball_nfl": ["player_pass_yds", "player_pass_tds", "player_rush_yds", "player_reception_yds",
                             "player_receptions", "player_rush_reception_yds"],
    "americanfootball_ncaaf": ["player_pass_yds", "player_rush_yds", "player_reception_yds"],
    "basketball_ncaab": [PRA, "player_points", "player_rebounds"],
}

# NBA gets props pulled for more games than the other sports.
# NBA and NFL get props pulled for (almost) every game; NFL Sundays have ~13 games.
PROP_EVENTS_OVERRIDE = {"basketball_nba": 10, "americanfootball_nfl": 16}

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
    "player_pass_tds": "pass TDs",
    "player_rush_reception_yds": "rush+rec yds",
}

# Books used only as a price reference, never recommended (offshore, sharp or exchange).
REFERENCE_ONLY = {
    "pinnacle", "bovada", "betonlineag", "mybookieag", "lowvig", "betus",
    "betfair_ex_eu", "betfair_ex_uk", "matchbook", "betfair_sb_uk", "onexbet",
    "marathonbet", "unibet_eu", "everygame", "coolbet", "nordicbet", "betsson",
    "williamhill", "sport888", "gtbets", "suprabets", "tipico_de",
}
SHARP_BOOK = "pinnacle"
SLEEP_SCALE = float(os.environ.get("ODDS_SLEEP_SCALE", "1"))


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
    picks_per_sport: int = 5
    parlay_legs: int = 4
    hours_ahead: int = 24
    featured_regions: str = "us,eu"
    prop_regions: str = "us"
    prop_events_per_sport: int = 6
    credit_budget: int = 300
    min_edge: float = 0.015       # 1.5% expected value
    min_fill_edge: float = -0.05  # research-backed "form picks" may be priced up to 5% under fair (standard -110)
    max_edge: float = 0.15        # above this the line is probably stale or an error
    min_books: int = 3
    min_american: int = -195      # no heavier favourites than -195, every sport
    max_american: int = 250
    max_picks_per_game: int = 2
    bet_books: frozenset[str] = frozenset()

    @classmethod
    def from_env(cls) -> "Config":
        books = os.environ.get("BET_BOOKS", "").strip()
        return cls(
            picks_per_sport=env_int("PICKS_PER_SPORT", 5),
            parlay_legs=env_int("PARLAY_LEGS", 4),
            hours_ahead=env_int("HOURS_AHEAD", 24),
            featured_regions=os.environ.get("FEATURED_REGIONS", "us,eu"),
            prop_regions=os.environ.get("PROP_REGIONS", "us"),
            prop_events_per_sport=env_int("PROP_EVENTS_PER_SPORT", 6),
            credit_budget=env_int("CREDIT_BUDGET", 300),
            min_edge=env_float("MIN_EDGE", 0.015),
            min_fill_edge=env_float("MIN_FILL_EDGE", -0.05),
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
        import time
        for attempt in range(4):
            time.sleep((0.6 if attempt == 0 else 2 * attempt) * SLEEP_SCALE)   # stay under the per-second limit
            resp = self.session.get(
                API_HOST + path,
                params=params,
                headers={"x-api-key": self.api_key, "Accept-Encoding": "gzip"},
                timeout=30,
            )
            if resp.status_code != 429:
                break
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
    opposite: "Pick | None" = field(default=None, compare=False, repr=False)  # other side of the same line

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
        # Kelvin's favourite markets: NBA PRA Unders and 3-pointers made.
        if self.market == PRA:
            s += 1.5 if self.selection == "Under" else 0.5
        if self.market == "player_threes":
            s += 1.0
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
    """Price every side of every market. Handles two-way markets and 3-way soccer moneylines."""
    picks: list[Pick] = []
    matchup = f"{event['away_team']} @ {event['home_team']}"
    commence = datetime.fromisoformat(event["commence_time"].replace("Z", "+00:00"))
    for (market, player, line), books in two_way_groups(event).items():
        three_way = market == "h2h" and any("Draw" in sides for sides in books.values())
        n_sides = 3 if three_way else 2
        complete: dict[str, dict[str, float]] = {}
        for book, sides in books.items():
            if len(sides) != n_sides:
                continue
            if three_way and "Draw" not in sides:
                continue
            if market == "spreads":
                # Sides must be opposite numbers (e.g. -3.5 / +3.5) on different teams.
                (s1, _), (s2, _) = sorted(sides.items())
                t1, n1 = s1.rsplit("|", 1)
                t2, n2 = s2.rsplit("|", 1)
                if t1 == t2 or float(n1) != -float(n2):
                    continue
            complete[book] = sides
        if len(complete) < cfg.min_books:
            continue
        sel_names = sorted({s for sides in complete.values() for s in sides})
        if len(sel_names) != n_sides:
            continue

        # Each book's own no-vig probabilities.
        probs: dict[str, dict[str, float]] = {}
        for book, sides in complete.items():
            inv = {s: 1 / sides[s] for s in sel_names}
            total = sum(inv.values())
            probs[book] = {s: v / total for s, v in inv.items()}
        if SHARP_BOOK in probs:
            fair, anchor = probs[SHARP_BOOK], "Pinnacle"
        else:
            med = {s: statistics.median(pb[s] for pb in probs.values()) for s in sel_names}
            total = sum(med.values())
            fair, anchor = {s: v / total for s, v in med.items()}, "consensus"

        for sel in sel_names:
            bettable = [(b, sides[sel]) for b, sides in complete.items() if cfg.can_bet_at(b)]
            if not bettable:
                continue
            best_book, best_price = max(bettable, key=lambda x: x[1])
            team, point = sel, None
            if market == "spreads":
                team, num = sel.rsplit("|", 1)
                point = float(num)
            elif market != "h2h":
                point = line  # props and game totals
            picks.append(Pick(
                sport=sport, event_id=event["id"], matchup=matchup, commence=commence,
                market=market, selection=team, player=player, point=point,
                book=best_book, price=best_price, fair_prob=fair[sel],
                n_books=len(complete), anchor=anchor,
                side_prices={b: sides[sel] for b, sides in complete.items()},
                book_fair={b: pb[sel] for b, pb in probs.items()},
            ))
    return picks


def qualifies(p: Pick, cfg: Config, min_edge: float | None = None) -> bool:
    am = decimal_to_american(p.price)
    in_range = cfg.min_american <= am <= cfg.max_american
    floor = cfg.min_edge if min_edge is None else min_edge
    return in_range and floor <= p.edge <= cfg.max_edge


def choose(picks: list[Pick], cfg: Config, limit: int | None = None,
           min_edge: float | None = None, seed_rounds: int = 1) -> list[Pick]:
    """Strongest first, while making sure each bet type is represented when one qualifies.

    Rules: never both sides of a market, at most `max_picks_per_game` per game, and one
    prop per player (PRA and points on the same player are basically the same bet).
    """
    limit = limit or cfg.picks_per_sport
    pool = sorted((p for p in picks if qualifies(p, cfg, min_edge)), key=lambda p: p.score, reverse=True)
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

    seeds = (lambda p: p.market == PRA and p.selection == "Under",
             lambda p: p.market == "player_threes",
             lambda p: p.market == PRA, lambda p: p.kind == "prop", lambda p: p.kind == "spread",
             lambda p: p.kind == "total", lambda p: p.kind == "moneyline")
    for _ in range(seed_rounds):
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
        return "Draw (3-way ML)" if p.selection == "Draw" else f"{p.selection} ML"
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
    if p.sport.startswith("soccer_"):
        risk += " Soccer lineups drop ~1 hour before kickoff; watch for rotation."
        if p.kind == "moneyline":
            risk += " 3-way moneyline: a draw loses."
    return risk


def kind_label(p: Pick) -> str:
    if p.market == PRA:
        return "Player prop · PRA"
    return {"prop": "Player prop", "spread": "Spread", "total": "Total",
            "moneyline": "Moneyline"}[p.kind]


def tier(p: Pick, min_edge: float) -> str:
    if p.edge >= min_edge:
        return "💲 price edge" + (" + last-10 form" if p.research_adj > 0 else "")
    return "📈 form pick: last-10 backed, standard price (no price edge)"


def pick_detail(p: Pick, label: str, min_edge: float) -> str:
    name, icon = SPORTS[p.sport]
    grade, _ = confidence(p)
    start = p.commence.astimezone(ET)
    parts = [
        f"<b>{label} · {icon} {name} · {kind_label(p)} · {grade}</b>\n"
        f"<b>{escape(describe(p))}</b>  {fmt_american(p.price)} @ {escape(book_name(p.book))}\n"
        f"<i>{escape(p.matchup)} · {start:%a %-I:%M %p} ET</i>\n"
        f"Fair {fair_to_american(p.fair_prob)} · edge {p.edge * 100:+.1f}% · "
        f"stake {stake_pct(p):.1f}% · {tier(p, min_edge)}"
    ]
    r = p.research or {}
    risk = default_risk(p)
    if r:
        block = ""
        if r.get("last10"):
            block += f"📊 <b>Last 10:</b> {escape(str(r['last10']))}\n"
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
    return "\n\n".join(parts)


def format_parlay(parlay: dict) -> str:
    legs = parlay["legs"]
    lines = [f"<b>🎰 Best {len(legs)}-leg parlay · {escape(book_name(parlay['book']))}</b>"]
    for i, (p, price) in enumerate(legs, 1):
        icon = SPORTS[p.sport][1]
        lines.append(f"{i}. {icon} {escape(describe(p))} <b>{fmt_american(price)}</b>\n"
                     f"   <i>{escape(p.matchup)}</i>")
    lines.append(
        f"\n<b>Pays {fmt_american(parlay['price'])}</b> (${(parlay['price'] - 1) * 10:.0f} on a $10 bet) · "
        f"true hit chance about {parlay['prob']:.1%} · "
        f"edge {parlay['edge'] * 100:+.1f}%\n"
        f"Built from today's picks: one leg per game, all legs priced at the same book so it can "
        f"be placed as one ticket. Suggested stake: {parlay['stake']:.2f}% of bankroll.\n"
        f"<i>Parlays multiply both edge and risk; most days it will lose.</i>"
    )
    return "\n".join(lines)


def format_messages(by_cat: dict[str, list[Pick]], parlay: dict | None, now_et: datetime,
                    remaining: int | None, used: int, target: int = 5,
                    researched: bool = False, min_edge: float = 0.015) -> list[str]:
    """Summary, then each sport category's picks (strongest first), then the parlay."""
    date = f"{now_et:%a %b} {now_et.day}"
    if not any(by_cat.values()):
        return [f"<b>🎯 Daily picks · {date}</b>\n\n"
                "No lines beat fair value by enough today. Sitting out is a pick too."]

    sections = []
    for cat, (title, _) in CATEGORIES.items():
        picks = by_cat.get(cat, [])
        if not picks:
            sections.append(f"<b>{title}</b>\n<i>No qualifying bets today.</i>")
            continue
        rows = [f"{i}. {confidence(p)[0].split()[0]} {escape(describe(p))} "
                f"<b>{fmt_american(p.price)}</b> {escape(book_name(p.book))}"
                for i, p in enumerate(picks, 1)]
        if len(picks) < target:
            rows.append(f"<i>Only {len(picks)} cleared the bar; no filler.</i>")
        sections.append(f"<b>{title}</b>\n" + "\n".join(rows))
    if parlay:
        sections.append(f"<b>🎰 Parlay</b> ({len(parlay['legs'])} legs) pays "
                        f"<b>{fmt_american(parlay['price'])}</b> at {escape(book_name(parlay['book']))}")
    credits = f"Odds API credits this run: {used}" + (f" · left: {remaining}" if remaining is not None else "")
    note = "" if researched else "\nNews/stats research is off (no ANTHROPIC_API_KEY secret)."
    summary = (f"<b>🎯 Daily picks · {date}</b>\n<i>Each sport ranked strongest → weakest</i>\n\n"
               + "\n\n".join(sections)
               + f"\n\n<i>🟢 Strong · 🟡 Solid · ⚪ Lean. Stakes are ¼-Kelly, % of bankroll. "
                 f"Not locks: even strong edges lose often.\n{credits}{note}</i>")

    messages = [summary]
    for cat, (title, _) in CATEGORIES.items():
        for i, p in enumerate(by_cat.get(cat, []), 1):
            messages.append(pick_detail(p, f"{title.split()[0]} #{i}", min_edge))
    if parlay:
        messages.append(format_parlay(parlay))
    return messages


# ---------------------------------------------------------------- parlay

def build_parlay(picks: list[Pick], cfg: Config) -> dict | None:
    """Best N-leg parlay from today's picks: one leg per game, every leg priced at one book.

    Legs are ranked by their edge at that book (plus research support), restricted to
    -195..+200 so the ticket has a realistic chance. The book giving the best combined
    expected value wins.
    """
    legs_wanted = cfg.parlay_legs
    books = sorted(cfg.bet_books) or sorted({b for p in picks for b in p.side_prices if cfg.can_bet_at(b)})
    best = None
    for book in books:
        options = []
        for p in picks:
            price = p.side_prices.get(book)
            if not price or not (cfg.min_american <= decimal_to_american(price) <= 200):
                continue
            leg_edge = p.fair_prob * price - 1
            options.append((leg_edge * 100 + p.research_adj + (1 if p.anchor == "Pinnacle" else 0), p, price))
        options.sort(key=lambda x: x[0], reverse=True)
        legs, games = [], set()
        for _, p, price in options:
            if p.event_id in games:
                continue
            legs.append((p, price))
            games.add(p.event_id)
            if len(legs) == legs_wanted:
                break
        if len(legs) < legs_wanted:
            continue
        price = prob = 1.0
        for p, pr in legs:
            price *= pr
            prob *= p.fair_prob
        edge = prob * price - 1
        kelly = max(0.0, edge / (price - 1))
        cand = {"book": book, "legs": legs, "price": price, "prob": prob, "edge": edge,
                "stake": max(0.1, min(0.5, kelly * 25))}
        if best is None or cand["edge"] > best["edge"]:
            best = cand
    return best


# ---------------------------------------------------------------- research (Claude + web search)

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"

RESEARCH_INSTRUCTIONS = """You are a sharp sports betting analyst. Today is {today} (US Eastern).
Below are candidate bets. Pricing is already handled by our odds model, so do NOT judge
the price, odds or edge. Your only job is to judge each bet on the team's or player's LAST 10
GAMES plus current news, and decide which side of the line that evidence supports. Use web
search, then return ONLY a JSON array (no prose before or after).

Required last-10 data (football: last 10 games may span two seasons; say so if fewer):
- Player props (especially PRA = points+rebounds+assists): the player's results for that exact
  stat in each of the last 10 games, the last-10 average, how many of the 10 cleared this line
  (e.g. "7/10 over 38.5"), season average, minutes trend.
- NBA 3-pointers made props: the player's 3PM and 3PA in each of the last 10, hit rate vs the
  line, and the opponent's 3PT% and 3PA allowed. PRA Unders: also check whether minutes or
  usage are dipping, blowout risk, and the opponent's pace and defense.
- College basketball: ALWAYS give both teams' ESPN BPI rank and BPI rating, and ESPN's BPI
  matchup win probability / projected margin for this game (search "ESPN BPI <team>"). Weigh
  it alongside the last 10, and say when BPI disagrees with the bet.
- Spreads: both teams' last-10 straight-up and ATS records and average scoring margin.
- Totals: both teams' last-10 points scored and allowed per game and over/under record.
- Moneylines: both teams' last-10 records, home/away splits, average margin.
- Soccer: both teams' last-10 W-D-L, goals for/against, xG if available, home/away form,
  over 2.5 and both-teams-to-score rates, and injuries/suspensions/rotation risk (e.g. a
  Champions League game midweek). Moneylines here are 3-way, so a draw loses.
Then add context: injuries and lineup news, teammates out (usage), opponent defense vs the
position and pace, rest/back-to-back and travel, weather for football, line movement.

Search budget is tight: aim for about one search per bet. Prefer pages that cover the whole
last 10 at once (ESPN / Basketball Reference / FBref game logs, team schedule-results pages),
and reuse one search for every bet on the same game or team.

Rules:
- Use real, specific numbers with the timeframe ("27.1 PRA over last 10"). Never invent a
  stat; if you cannot find something, say so.
- verdict:
  "bet"  = the last 10 and news support the listed side.
  "flip" = the evidence clearly supports the OTHER side shown ("other side: ...") instead.
  "pass" = red flags (player out/doubtful/minutes limit, QB change, heavy rotation) or the
           evidence doesn't clearly favour either side.
- adj (for the side you're backing, i.e. the other side when you flip): +1 if the last 10
  clearly support it (e.g. 7/10 or better over the line, strong trend), 0 if only mildly.
- last10: one line, max 160 characters, the key last-10 numbers for this exact bet
  (e.g. "Avg 41.3 PRA, 7/10 over 38.5, 36.8 min" or "Knicks 7-3 ATS, +6.1 avg margin; Celtics 4-6 ATS").
- headline: one sentence, max 120 characters, the single best reason (or why to pass).
- points: 3 to 5 bullets, each max 220 characters, the evidence.
- risk: one sentence on what could make it lose.
- sources: short names of the sites you used (e.g. "ESPN", "Basketball Reference").

Output format, one object per candidate, same ids:
[{{"id": 1, "verdict": "bet", "adj": 1, "last10": "...", "headline": "...", "points": ["..."], "risk": "...", "sources": ["..."]}}]

Candidates:
{candidates}
"""


def research_payload(picks: list[Pick], now_et: datetime) -> str:
    rows = []
    for i, p in enumerate(picks, 1):
        start = p.commence.astimezone(ET)
        other = f" | other side: {describe(p.opposite)}" if p.opposite else ""
        rows.append(
            f"{i}. [{SPORTS[p.sport][0]}] {describe(p)} | {p.matchup}, {start:%a %-I:%M %p} ET{other}"
        )
    return RESEARCH_INSTRUCTIONS.format(today=f"{now_et:%A %B} {now_et.day}, {now_et.year}",
                                        candidates="\n".join(rows))


def call_claude(api_key: str, prompt: str, model: str, max_searches: int,
                session: requests.Session | None = None) -> str:
    s = session or requests.Session()
    messages: list[dict] = [{"role": "user", "content": prompt}]
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": max_searches}]

    def post(extra: dict | None = None) -> dict:
        body = {"model": model, "max_tokens": 32000, "messages": messages, "tools": tools}
        body.update(extra or {})
        r = s.post(ANTHROPIC_URL,
                   headers={"x-api-key": api_key, "anthropic-version": "2023-06-01",
                            "content-type": "application/json"},
                   json=body, timeout=600)
        if r.status_code != 200:
            raise RuntimeError(f"Claude API {r.status_code}: {r.text[:200]}")
        return r.json()

    texts: list[str] = []
    data: dict = {}
    for _ in range(6):  # pause_turn continuations
        data = post()
        texts.extend(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        if data.get("stop_reason") != "pause_turn":
            break
        messages.append({"role": "assistant", "content": data["content"]})
    text = "".join(texts)
    try:
        parse_research(text)
        return text
    except (ValueError, json.JSONDecodeError):
        pass
    # The model wrote prose or ran out of searches before the JSON: ask for the JSON only.
    print(f"research reply had no usable JSON (stop: {data.get('stop_reason')}); asking again")
    if data.get("content"):
        messages.append({"role": "assistant", "content": data["content"]})
    messages.append({"role": "user", "content":
                     "Now output ONLY the JSON array for every candidate id, using what you found "
                     "(say 'not found' where data is missing). No other text."})
    data = post({"tool_choice": {"type": "none"}})
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


def research_all(picks: list[Pick], api_key: str, model: str, searches_per_batch: int,
                 now_et: datetime, batch: int = 8, log: Callable[[str], None] = print) -> list[dict]:
    """Research picks in parallel batches; returns results with ids matching the full list."""
    from concurrent.futures import ThreadPoolExecutor

    chunks = [picks[i:i + batch] for i in range(0, len(picks), batch)]

    def run(idx_chunk):
        idx, chunk = idx_chunk
        try:
            text = call_claude(api_key, research_payload(chunk, now_et), model, searches_per_batch)
            out = parse_research(text)
        except Exception as e:
            log(f"research batch {idx + 1} failed: {e}")
            return []
        for d in out:
            try:
                d["id"] = int(d["id"]) + idx * batch
            except (TypeError, ValueError):
                pass
        return out

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = [d for part in pool.map(run, enumerate(chunks)) for d in part]
    if not results:
        raise RuntimeError("all research batches failed")
    return results


def link_opposites(shortlist: list[Pick], candidates: list[Pick]) -> None:
    """Attach the other side of each shortlisted line (not for 3-way soccer moneylines)."""
    index: dict[tuple, list[Pick]] = defaultdict(list)
    for c in candidates:
        index[(c.event_id, c.market, c.player)].append(c)
    for p in shortlist:
        group = index[(p.event_id, p.market, p.player)]
        if p.market == "h2h" and any(c.selection == "Draw" for c in group):
            continue
        for c in group:
            if c.selection == p.selection:
                continue
            if p.market == "spreads" and c.point != -(p.point or 0):
                continue
            if p.market not in ("h2h", "spreads") and c.point != p.point:
                continue
            p.opposite = c
            break


def final_selection(researched: list[Pick], cfg: Config) -> list[Pick]:
    """Price-edge picks always qualify; standard-price picks only when last-10 research backed them."""
    # Research already dropped red flags ("pass"); anything it backed (bet or flip) with
    # neutral-or-better form can fill a spot at a standard price.
    eligible = [p for p in researched
                if p.edge >= cfg.min_edge or (p.research and p.research_adj >= 0)]
    return choose(eligible, cfg, min_edge=cfg.min_fill_edge)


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
        verdict = str(r.get("verdict", "bet")).lower()
        if verdict == "pass":
            log(f"research pass: {describe(p)} - {r.get('headline', '')}")
            continue
        try:
            adj = max(-1, min(1, int(r.get("adj", 0))))
        except (TypeError, ValueError):
            adj = 0
        if verdict == "flip":
            if not p.opposite:
                log(f"research flip without other side: {describe(p)}")
                continue
            log(f"research flip: {describe(p)} -> {describe(p.opposite)}")
            p = p.opposite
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
    """GitHub cron is UTC, so the workflow fires at both 14:20 and 15:20 UTC.
    Only the one that is 10:20 AM ET today proceeds (handles DST).
    Manual runs (no SCHEDULE) always proceed."""
    schedule = os.environ.get("SCHEDULE", "").strip()
    if not schedule:
        return True
    expected_utc_hour = 14 if now_utc.astimezone(ET).utcoffset() == timedelta(hours=-4) else 15
    return schedule.split()[1] == str(expected_utc_hour)


def main() -> int:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    if not should_run_now(now):
        print("Not the 10:20 AM ET slot for this time of year; exiting.")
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
        by_sport_cat: dict[str, list[Pick]] = defaultdict(list)
        for c in candidates:
            by_sport_cat[SPORT_CATEGORY[c.sport]].append(c)
        researched = False
        by_cat: dict[str, list[Pick]] = {}
        if claude_key:
            # Shortlist per sport: price-edge bets plus near-fair bets, each bet type
            # represented, so last-10 research can fill out every category.
            per_cat = env_int("SHORTLIST_PER_SPORT", 9)
            shortlist: list[Pick] = []
            for cat in CATEGORIES:
                shortlist += choose(by_sport_cat[cat], cfg, limit=per_cat,
                                    min_edge=cfg.min_fill_edge, seed_rounds=2)
            print(f"researching {len(shortlist)} candidates")
            try:
                link_opposites(shortlist, candidates)
                results = research_all(shortlist, claude_key,
                                       os.environ.get("RESEARCH_MODEL", "claude-haiku-5-5"),
                                       env_int("RESEARCH_SEARCHES", 10), now_et)
                kept = apply_research(shortlist, results)
                for cat in CATEGORIES:
                    by_cat[cat] = final_selection([p for p in kept if SPORT_CATEGORY[p.sport] == cat], cfg)
                researched = True
            except Exception as e:  # research is a bonus; fall back to market-only picks
                print(f"Research step failed, sending market-only picks: {e}")
        if not researched:
            for cat in CATEGORIES:
                by_cat[cat] = choose(by_sport_cat[cat], cfg)
        all_picks = [p for cat in CATEGORIES for p in by_cat[cat]]
        parlay = build_parlay(all_picks, cfg) if cfg.parlay_legs > 1 else None
        print(f"{len(candidates)} priced sides checked, {len(all_picks)} picks chosen; "
              f"credits used {client.credits_used_this_run}, remaining {client.remaining}")
        msgs = format_messages(by_cat, parlay, now_et, client.remaining, client.credits_used_this_run,
                               cfg.picks_per_sport, researched, cfg.min_edge)
        for cat in CATEGORIES:
            for i, p in enumerate(by_cat[cat], 1):
                print(f"{cat:>10} {i}. {p.score:5.2f} {p.edge * 100:+.1f}% {describe(p)} "
                      f"{fmt_american(p.price)} {p.book}")
        if parlay:
            print(f"parlay {book_name(parlay['book'])} {fmt_american(parlay['price'])} "
                  f"edge {parlay['edge'] * 100:+.1f}%: " + " | ".join(describe(p) for p, _ in parlay["legs"]))
    except Exception as e:  # tell the chat something went wrong rather than going silent
        msgs = [f"⚠️ Picker failed today: {escape(str(e)[:300])}"]
        print(msgs[0])
    send_telegram(msgs, token, chat_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
