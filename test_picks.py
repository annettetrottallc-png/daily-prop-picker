"""Offline tests: python -m pytest -q (no network, no keys needed)."""
import json
from datetime import datetime, timezone

import picks
from picks import (PRA, Config, apply_research, call_claude, candidates_from_event, choose,
                   decimal_to_american, format_messages, no_vig, parse_research)

NOW_ET = datetime(2026, 12, 5, 11, tzinfo=picks.ET)


def bm(key, markets):
    return {"key": key, "markets": markets}


def game(eid="g1", books=None, away="Celtics", home="Knicks"):
    return {"id": eid, "away_team": away, "home_team": home,
            "commence_time": "2026-12-06T00:30:00Z", "bookmakers": books or []}


def ml(a, b, away="Celtics", home="Knicks"):
    return {"key": "h2h", "outcomes": [{"name": away, "price": a}, {"name": home, "price": b}]}


def sp(pa, pb, line=3.5, away="Celtics", home="Knicks"):
    return {"key": "spreads", "outcomes": [
        {"name": away, "price": pa, "point": -line},
        {"name": home, "price": pb, "point": line}]}


def tot(over, under, line=224.5):
    return {"key": "totals", "outcomes": [
        {"name": "Over", "price": over, "point": line},
        {"name": "Under", "price": under, "point": line}]}


def prop(over, under, player="Jalen Brunson", line=26.5, market="player_points"):
    return {"key": market, "outcomes": [
        {"name": "Over", "description": player, "price": over, "point": line},
        {"name": "Under", "description": player, "price": under, "point": line}]}


def slate():
    """Three games with an edge on every market type, plus a PRA prop."""
    out = []
    for i, (a, h, pl) in enumerate([("Celtics", "Knicks", "Jalen Brunson"),
                                    ("Lakers", "Suns", "LeBron James"),
                                    ("Heat", "Bulls", "Bam Adebayo")]):
        books = [
            bm("pinnacle", [ml(1.80, 2.10, a, h), sp(1.95, 1.95, away=a, home=h), tot(1.95, 1.95),
                            prop(1.87, 1.95, pl), prop(1.90, 1.92, pl, 38.5, PRA)]),
            bm("draftkings", [ml(1.75, 2.30, a, h), sp(1.91, 2.05, away=a, home=h), tot(2.04, 1.80),
                              prop(2.05, 1.80, pl), prop(2.02, 1.80, pl, 38.5, PRA)]),
            bm("fanduel", [ml(1.78, 2.15, a, h), sp(1.91, 1.91, away=a, home=h), tot(1.91, 1.91),
                           prop(1.87, 1.87, pl), prop(1.91, 1.91, pl, 38.5, PRA)]),
        ]
        out.append(game(f"g{i}", books, a, h))
    return out


def all_candidates(cfg=None):
    cfg = cfg or Config()
    c = []
    for g in slate():
        c += candidates_from_event(g, "basketball_nba", cfg)
    return c


def test_odds_math():
    assert decimal_to_american(2.5) == 150
    assert decimal_to_american(1.5) == -200
    a, b = no_vig(1.91, 1.91)
    assert abs(a - 0.5) < 1e-9 and abs(a + b - 1) < 1e-9


def test_pinnacle_anchor_and_edge():
    ev = game(books=[bm("pinnacle", [ml(1.80, 2.10)]), bm("draftkings", [ml(1.75, 2.30)]),
                     bm("fanduel", [ml(1.78, 2.15)])])
    cands = candidates_from_event(ev, "basketball_nba", Config())
    knicks = [c for c in cands if c.selection == "Knicks"][0]
    assert knicks.anchor == "Pinnacle" and knicks.book == "draftkings"
    fair = (1 / 2.10) / (1 / 1.80 + 1 / 2.10)
    assert abs(knicks.edge - (fair * 2.30 - 1)) < 1e-9
    assert all(c.book != "pinnacle" for c in cands)


def test_spread_pairing_and_min_books():
    ev = game(books=[bm("draftkings", [sp(1.91, 1.91)]), bm("fanduel", [sp(1.87, 1.95)])])
    assert candidates_from_event(ev, "basketball_nba", Config()) == []
    ev["bookmakers"].append(bm("betmgm", [sp(1.83, 2.05)]))
    knicks = [c for c in candidates_from_event(ev, "basketball_nba", Config()) if c.selection == "Knicks"][0]
    assert knicks.point == 3.5 and knicks.book == "betmgm" and knicks.anchor == "consensus"


def test_totals_parsed():
    c = [x for x in all_candidates() if x.kind == "total" and x.selection == "Over"][0]
    assert c.point == 224.5 and c.book == "draftkings" and c.edge > 0
    assert picks.describe(c) == "Game total Over 224.5"


def test_ranked_mix_with_pra():
    cfg = Config()
    chosen = choose(all_candidates(cfg), cfg)
    kinds = {c.kind for c in chosen}
    assert {"prop", "spread", "total", "moneyline"} <= kinds
    assert any(c.market == PRA for c in chosen)
    assert [c.score for c in chosen] == sorted((c.score for c in chosen), reverse=True)
    assert len({c.side_key for c in chosen}) == len(chosen)
    per_game, players = {}, set()
    for c in chosen:
        per_game[c.event_id] = per_game.get(c.event_id, 0) + 1
        if c.player:
            assert (c.event_id, c.player) not in players
            players.add((c.event_id, c.player))
    assert max(per_game.values()) <= cfg.max_picks_per_game


def test_nba_favourite_market_bonuses():
    from dataclasses import replace
    p = [x for x in all_candidates() if x.market == "player_points"][0]
    plain = replace(p, selection="Over").score
    assert abs(replace(p, market=PRA, selection="Under").score - plain - 1.5) < 1e-9
    assert abs(replace(p, market=PRA, selection="Over").score - plain - 0.5) < 1e-9
    assert abs(replace(p, market="player_threes").score - plain - 1.0) < 1e-9


def test_odds_floor_is_minus_195():
    cfg = Config()
    ev = game(books=[bm("pinnacle", [ml(1.40, 3.20)]), bm("draftkings", [ml(1.45, 3.00)]),
                     bm("fanduel", [ml(1.44, 3.05)])])
    fav = [x for x in candidates_from_event(ev, "basketball_nba", cfg) if x.selection == "Celtics"][0]
    assert decimal_to_american(fav.price) < -195 and not picks.qualifies(fav, cfg, -1)


def test_messages_layout():
    cfg = Config()
    chosen = choose(all_candidates(cfg), cfg)
    parlay = picks.build_parlay(chosen, cfg)
    by_cat = {"basketball": chosen}
    msgs = format_messages(by_cat, parlay, NOW_ET, 19000, 99, target=5)
    assert parlay is None  # only 3 games, a 4-leg parlay needs 4
    assert len(msgs) == len(chosen) + 1
    assert "🏀 Basketball" in msgs[0] and "🏈 Football" in msgs[0] and "No qualifying bets" in msgs[0]
    assert msgs[1].startswith("<b>🏀 #1 ·") and "Market read" in msgs[1] and "Risk:" in msgs[1]
    assert all(len(m) < 4096 for m in msgs)


def test_research_apply_drops_pass_and_reranks():
    cfg = Config()
    chosen = choose(all_candidates(cfg), cfg)
    n = len(chosen)
    last = chosen[-1]
    reply = "Here you go:\n" + json.dumps([
        {"id": 1, "verdict": "pass", "headline": "Ruled out"},
        {"id": n, "verdict": "bet", "adj": 1, "headline": "Hot streak <b>",
         "points": ["Averaging 40.2 PRA over last 10"], "risk": "Blowout", "sources": ["ESPN"]},
    ])
    kept = apply_research(chosen, parse_research(reply), log=lambda *_: None)
    assert len(kept) == n - 1 and chosen[0] not in kept
    assert last.research_adj == 1.5 and last.research["points"]
    msgs = format_messages({"basketball": kept}, None, NOW_ET, None, 0, researched=True)
    detail = next(m for m in msgs if "Hot streak" in m)
    assert "Hot streak &lt;b&gt;" in detail and "Sources: ESPN" in detail


def test_call_claude_follows_pause_turn():
    calls = []

    class R:
        status_code = 200

        def __init__(self, d):
            self._d = d

        def json(self):
            return self._d

    class S:
        def post(self, url, headers, json, timeout):
            calls.append(json)
            assert json["tools"][0]["type"] == "web_search_20250305"
            if len(calls) == 1:
                return R({"stop_reason": "pause_turn", "content": [{"type": "text", "text": "[{\"id\""}]})
            return R({"stop_reason": "end_turn", "content": [{"type": "text", "text": ": 1}]"}]})

    out = call_claude("k", "p", "claude-sonnet-5-5", 5, session=S())
    assert parse_research(out) == [{"id": 1}] and len(calls) == 2
    assert calls[1]["messages"][-1]["role"] == "assistant"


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
    monkeypatch.setenv("SCHEDULE", "5 14 * * *")
    assert not picks.should_run_now(datetime(2026, 12, 7, 13, 30, tzinfo=timezone.utc))  # 8:30 ET
    assert picks.should_run_now(datetime(2026, 12, 7, 15, 22, tzinfo=timezone.utc))     # 10:22 ET
    assert picks.should_run_now(datetime(2026, 7, 7, 14, 5, tzinfo=timezone.utc))       # 10:05 EDT
    assert not picks.should_run_now(datetime(2026, 12, 7, 21, 30, tzinfo=timezone.utc))  # 4:30 PM ET
    monkeypatch.delenv("SCHEDULE")
    assert picks.should_run_now(datetime(2026, 12, 7, 3, tzinfo=timezone.utc))


def test_empty_day_message():
    msgs = format_messages({}, None, NOW_ET, None, 16)
    assert len(msgs) == 1 and "Sitting out" in msgs[0]


def test_fill_tier_needs_research_support():
    cfg = Config()
    cands = all_candidates(cfg)
    edge_picks = [c for c in cands if c.edge >= cfg.min_edge]
    assert edge_picks
    shortlist = choose(cands, cfg, limit=24, min_edge=cfg.min_fill_edge, seed_rounds=3)
    assert {"prop", "spread", "total", "moneyline"} <= {c.kind for c in shortlist}
    # Without research, near-fair picks are excluded.
    final = picks.final_selection(shortlist, cfg)
    assert all(c.edge >= cfg.min_edge for c in final)
    # With positive research they can fill.
    for c in shortlist:
        if c.edge < cfg.min_edge:
            c.research, c.research_adj = {"last10": "7/10 over"}, 1.5
    final2 = picks.final_selection(shortlist, cfg)
    assert len(final2) >= len(final)


def test_research_all_maps_batch_ids(monkeypatch):
    cfg = Config()
    shortlist = choose(all_candidates(cfg), cfg, limit=24, min_edge=0.0, seed_rounds=3)

    def fake_call(key, prompt, model, n):
        count = prompt.count("\n", prompt.index("Candidates:"))
        return json.dumps([{"id": i, "verdict": "bet", "adj": 0, "last10": f"l{i}"} for i in range(1, count)])

    monkeypatch.setattr(picks, "call_claude", fake_call)
    res = picks.research_all(shortlist, "k", "m", 5, NOW_ET, batch=4, log=lambda *_: None)
    assert sorted(d["id"] for d in res) == list(range(1, len(shortlist) + 1))
    kept = apply_research(shortlist, res, log=lambda *_: None)
    msgs = format_messages({"basketball": kept[:3]}, None, NOW_ET, None, 0, researched=True)
    assert "Last 10:" in msgs[1]


def soccer_game(eid="s1"):
    def h2h(home, draw, away):
        return {"key": "h2h", "outcomes": [{"name": "Arsenal", "price": home}, {"name": "Draw", "price": draw},
                                           {"name": "Chelsea", "price": away}]}
    books = [bm("pinnacle", [h2h(2.10, 3.50, 3.60), tot(1.95, 1.95, 2.5)]),
             bm("draftkings", [h2h(2.25, 3.40, 3.30), tot(2.02, 1.80, 2.5)]),
             bm("fanduel", [h2h(2.05, 3.60, 3.50), tot(1.91, 1.91, 2.5)])]
    return game(eid, books, "Chelsea", "Arsenal")


def test_soccer_three_way_moneyline():
    cands = candidates_from_event(soccer_game(), "soccer_epl", Config())
    ml = {c.selection: c for c in cands if c.market == "h2h"}
    assert set(ml) == {"Arsenal", "Draw", "Chelsea"}
    assert abs(sum(c.fair_prob for c in ml.values()) - 1) < 1e-9
    assert ml["Arsenal"].book == "draftkings" and ml["Arsenal"].edge > 0.03
    assert picks.describe(ml["Draw"]) == "Draw (3-way ML)"
    assert picks.SPORT_CATEGORY["soccer_epl"] == "soccer"


def test_parlay_one_book_one_leg_per_game():
    cfg = Config(bet_books=frozenset({"draftkings", "fanduel"}))
    pool = all_candidates(cfg) + candidates_from_event(soccer_game(), "soccer_epl", cfg) \
        + candidates_from_event(soccer_game("s2"), "soccer_epl", cfg)
    chosen = choose(pool, cfg, limit=12)
    parlay = picks.build_parlay(chosen, cfg)
    assert parlay and len(parlay["legs"]) == 4
    assert len({p.event_id for p, _ in parlay["legs"]}) == 4
    assert all(p.side_prices[parlay["book"]] == pr for p, pr in parlay["legs"])
    expected = 1.0
    for _, pr in parlay["legs"]:
        expected *= pr
    assert abs(parlay["price"] - expected) < 1e-9
    assert "Pays" in picks.format_parlay(parlay)


def test_call_claude_asks_again_for_json():
    calls = []

    class R:
        status_code = 200

        def __init__(self, d):
            self._d = d

        def json(self):
            return self._d

    class S:
        def post(self, url, headers, json, timeout):
            calls.append(json)
            if len(calls) == 1:
                return R({"stop_reason": "end_turn", "content": [{"type": "text", "text": "Here is my research..."}]})
            assert json["tool_choice"] == {"type": "none"}
            return R({"stop_reason": "end_turn", "content": [{"type": "text", "text": '[{"id": 1, "verdict": "bet"}]'}]})

    out = call_claude("k", "p", "m", 5, session=S())
    assert parse_research(out)[0]["id"] == 1 and len(calls) == 2


def test_flip_switches_to_other_side():
    cfg = Config()
    cands = all_candidates(cfg)
    under = [c for c in cands if c.market == PRA and c.selection == "Under"][0]
    picks.link_opposites([under], cands)
    assert under.opposite and under.opposite.selection == "Over" and under.opposite.point == under.point
    kept = apply_research([under], [{"id": 1, "verdict": "flip", "adj": 1, "last10": "8/10 over"}],
                          log=lambda *_: None)
    assert kept[0] is under.opposite and kept[0].research_adj == 1.5
    assert "other side: " in picks.research_payload([under], NOW_ET)
    assert "edge" not in picks.research_payload([under], NOW_ET).split("Candidates:")[1]


def test_no_flip_for_three_way():
    cands = candidates_from_event(soccer_game(), "soccer_epl", Config())
    ml = [c for c in cands if c.market == "h2h"][0]
    picks.link_opposites([ml], cands)
    assert ml.opposite is None
