"""Offline tests: python -m pytest -q (no network, no keys needed)."""
from datetime import datetime, timezone

import picks
from picks import Config, candidates_from_event, choose, format_message, no_vig, decimal_to_american


def bm(key, markets):
    return {"key": key, "markets": markets}


def game(eid="g1", books=None):
    return {"id": eid, "away_team": "Celtics", "home_team": "Knicks",
            "commence_time": "2026-12-06T00:30:00Z", "bookmakers": books or []}


def ml(a, b):
    return {"key": "h2h", "outcomes": [{"name": "Celtics", "price": a}, {"name": "Knicks", "price": b}]}


def sp(pa, pb, line=3.5):
    return {"key": "spreads", "outcomes": [
        {"name": "Celtics", "price": pa, "point": -line},
        {"name": "Knicks", "price": pb, "point": line}]}


def prop(over, under, player="Jalen Brunson", line=26.5):
    return {"key": "player_points", "outcomes": [
        {"name": "Over", "description": player, "price": over, "point": line},
        {"name": "Under", "description": player, "price": under, "point": line}]}


def test_odds_math():
    assert decimal_to_american(2.5) == 150
    assert decimal_to_american(1.5) == -200
    a, b = no_vig(1.91, 1.91)
    assert abs(a - 0.5) < 1e-9 and abs(a + b - 1) < 1e-9


def test_pinnacle_anchor_and_edge():
    ev = game(books=[
        bm("pinnacle", [ml(1.80, 2.10)]),
        bm("draftkings", [ml(1.75, 2.30)]),   # Knicks +130 is the soft price
        bm("fanduel", [ml(1.78, 2.15)]),
    ])
    cands = candidates_from_event(ev, "basketball_nba", Config())
    knicks = [c for c in cands if c.selection == "Knicks"][0]
    assert knicks.anchor == "Pinnacle" and knicks.book == "draftkings"
    fair = (1 / 2.10) / (1 / 1.80 + 1 / 2.10)
    assert abs(knicks.edge - (fair * 2.30 - 1)) < 1e-9 and knicks.edge > 0.05
    assert all(c.book != "pinnacle" for c in cands)  # never recommend reference books


def test_spread_pairing_and_min_books():
    ev = game(books=[bm("draftkings", [sp(1.91, 1.91)]), bm("fanduel", [sp(1.87, 1.95)])])
    assert candidates_from_event(ev, "basketball_nba", Config()) == []  # only 2 books
    ev["bookmakers"].append(bm("betmgm", [sp(1.83, 2.05)]))
    cands = candidates_from_event(ev, "basketball_nba", Config())
    knicks = [c for c in cands if c.selection == "Knicks"][0]
    assert knicks.point == 3.5 and knicks.book == "betmgm" and knicks.anchor == "consensus"


def test_props_and_mix():
    books = [
        bm("pinnacle", [ml(1.80, 2.10), sp(1.95, 1.95), prop(1.87, 1.95)]),
        bm("draftkings", [ml(1.75, 2.30), sp(1.91, 2.05), prop(2.05, 1.80)]),
        bm("fanduel", [ml(1.78, 2.15), sp(1.91, 1.91), prop(1.87, 1.87)]),
    ]
    g1 = game("g1", books)
    g2 = dict(game("g2", books), away_team="Lakers", home_team="Suns")
    g3 = dict(game("g3", books), away_team="Heat", home_team="Bulls")
    cands = []
    for g in (g1, g2, g3):
        cands += candidates_from_event(g, "basketball_nba", Config())
    chosen = choose(cands, Config())
    kinds = {c.kind for c in chosen}
    assert kinds == {"prop", "spread", "moneyline"}
    assert len(chosen) == 5
    per_game = {}
    for c in chosen:
        per_game[c.event_id] = per_game.get(c.event_id, 0) + 1
    assert max(per_game.values()) <= 2
    assert len({c.side_key for c in chosen}) == len(chosen)
    assert [c.edge for c in chosen] == sorted((c.edge for c in chosen), reverse=True)

    msg = format_message(chosen, datetime(2026, 12, 5, 11, tzinfo=picks.ET), 19000, 68)
    assert "Jalen Brunson Over 26.5 pts" in msg and "DraftKings" in msg
    assert msg.count("edge +") == 5


def test_filters_extreme_edges_and_prices():
    ev = game(books=[bm("pinnacle", [ml(1.20, 5.0)]), bm("draftkings", [ml(1.15, 9.0)]),
                     bm("fanduel", [ml(1.18, 5.5)])])
    assert choose(candidates_from_event(ev, "basketball_nba", Config()), Config()) == []


def test_bet_books_filter():
    ev = game(books=[bm("pinnacle", [ml(1.80, 2.10)]), bm("draftkings", [ml(1.75, 2.30)]),
                     bm("fanduel", [ml(1.78, 2.15)])])
    cfg = Config(bet_books=frozenset({"fanduel"}))
    assert {c.book for c in candidates_from_event(ev, "basketball_nba", cfg)} == {"fanduel"}


def test_schedule_gate(monkeypatch):
    winter = datetime(2026, 12, 5, 16, tzinfo=timezone.utc)
    summer = datetime(2026, 7, 5, 15, tzinfo=timezone.utc)
    monkeypatch.setenv("SCHEDULE", "0 16 * * *")
    assert picks.should_run_now(winter) and not picks.should_run_now(summer)
    monkeypatch.setenv("SCHEDULE", "0 15 * * *")
    assert picks.should_run_now(summer) and not picks.should_run_now(winter)
    monkeypatch.delenv("SCHEDULE")
    assert picks.should_run_now(winter)


def test_empty_day_message():
    msg = format_message([], datetime(2026, 12, 5, 11, tzinfo=picks.ET), None, 16)
    assert "Sitting out" in msg
