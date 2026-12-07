# Daily prop picker

Every morning, usually by about 10–11 AM Eastern (several start times are queued because GitHub starts scheduled runs late; the first one that starts sends, the rest skip), this sends picks to Telegram in three separate categories, **5 per sport, each ranked strongest to weakest**, plus the **best 4-leg parlay**:

- 🏈 **Football:** NFL and college football
- 🏀 **Basketball:** NBA and college basketball (PRA props get priority)
- ⚽ **Soccer:** EPL, La Liga, Serie A, Bundesliga, Ligue 1, Champions League, Europa League

Bets are player props, spreads, game totals and moneylines (3-way for soccer), priced at **DraftKings or FanDuel**, for games starting in the next 24 hours.

## How picks are chosen

1. Pull moneylines, spreads and totals for every game (US + EU books, so Pinnacle is the sharp reference).
2. Pull player props: PRA, points, rebounds, assists and threes for 7 NBA games; PRA, points and rebounds for college basketball; for the NFL, passing yards and TDs, rushing, receiving and rush+rec yards and receptions on every game; yardage props for college football.
3. For each market (2-way, or 3-way for soccer moneylines), remove the vig to get a **fair probability**: Pinnacle's line if available, otherwise the median of at least 3 books.
4. Take the better price between DraftKings and FanDuel and compute **edge = fair probability × decimal price − 1**.
5. Keep bets between −195 and +250 with an edge of 1.5% to 15%. Max 2 per game, one prop per player, never both sides.
6. Score each bet (edge size, Pinnacle-anchored or not, how many books agree, book count) and rank, with a boost for NBA PRA Unders (+1.5), 3-pointers made (+1) and PRA Overs (+0.5).
7. **Last-10 research (needs `ANTHROPIC_API_KEY`):** Claude with web search reviews a shortlist of 9 per sport in parallel batches, built on each team's or player's last 10 games: game-by-game stat lines and hit rate vs the line for props, ATS records and margins for spreads, points for/against and O/U records for totals, records and splits for moneylines, W-D-L, goals and xG for soccer, ESPN BPI rank and matchup projection for college basketball, plus injuries, usage, rotation, matchup, rest and weather. Red flags get dropped.
8. **Final 5 per sport:** bets with a 1.5%+ price edge qualify; "form picks" at standard prices (up to 5% under fair, e.g. −110)  can fill remaining spots only when the last-10 research backs them; they're labelled as such. Ranked strongest to weakest.
9. **Parlay:** the best 4 legs from the day's picks, one per game, all priced at the same book so it's one ticket. Shows the payout, true hit chance and edge.

Telegram gets a summary by sport, then one detailed message per pick, then the parlay. Each pick has: research bullets, sources, market read, risk, and a ¼-Kelly stake suggestion.

## Setup

Secrets (Settings → Secrets and variables → Actions):

| Name | Value |
|---|---|
| `ODDS_API_KEY` | the-odds-api.com key |
| `TELEGRAM_BOT_TOKEN` | from @BotFather |
| `TELEGRAM_CHAT_ID` | your personal ID from @userinfobot |
| `ANTHROPIC_API_KEY` | from console.anthropic.com (optional, turns on research) |

Test with **Actions → Daily picks → Run workflow**.

## Costs

- Odds API: about 150–250 credits a day, capped at 300.
- Claude research: Haiku plus up to 40 web searches across 4 batches, roughly $0.40–0.60 a day (~$15/month). Set `RESEARCH_MODEL` to `claude-sonnet-5-5` and `RESEARCH_SEARCHES` to `20` for deeper write-ups at ~$2–4 a day.

## Optional variables (Variables tab)

| Variable | Default | What it does |
|---|---|---|
| `PICKS_PER_SPORT` | 5 | Picks per category |
| `PARLAY_LEGS` | 4 | Legs in the parlay (1 turns it off) |
| `BET_BOOKS` | `draftkings,fanduel` | Books to recommend |
| `MIN_EDGE` | 0.015 | Minimum edge (0.02 = 2%) |
| `CREDIT_BUDGET` | 250 | Max Odds API credits per run |
| `PROP_EVENTS_PER_SPORT` | 6 | Games per sport for props (NBA uses 10; 0 turns props off) |
| `MIN_FILL_EDGE` | -0.05 | Floor for research-backed fill picks |
| `RESEARCH_MODEL` | `claude-haiku-5-5` | Model for research |
| `RESEARCH_SEARCHES` | 10 | Max web searches per batch of 8 |
| `SHORTLIST_PER_SPORT` | 9 | Bets researched per sport |

## Caveats

These are price edges plus a news check, not locks. Even +5% edges lose 40–50% of the time; profit shows up over hundreds of bets, not every day. Stick to the stake sizes. 1-800-GAMBLER if it stops being fun.
