# Daily prop picker

Every day at **11 AM Eastern**, this sends **10 picks ranked strongest to weakest** to Telegram: player props (PRA gets priority), spreads, game totals and moneylines across NBA, NFL, college football and college basketball, priced at **DraftKings or FanDuel**, for games starting in the next 20 hours.

## How picks are chosen

1. Pull moneylines, spreads and totals for every game (US + EU books, so Pinnacle is the sharp reference).
2. Pull player props: PRA, points, rebounds, assists and threes for 7 NBA games; PRA, points and rebounds for college basketball; yardage and receptions for football.
3. For each two-sided market, remove the vig to get a **fair probability**: Pinnacle's line if available, otherwise the median of at least 3 books.
4. Take the better price between DraftKings and FanDuel and compute **edge = fair probability × decimal price − 1**.
5. Keep bets between −250 and +250 with an edge of 1.5% to 15%. Max 2 per game, one prop per player, never both sides.
6. Score each bet (edge size, Pinnacle-anchored or not, how many books agree, book count, +1 for PRA) and rank.
7. **Research (needs `ANTHROPIC_API_KEY`):** Claude with web search reviews the top 16: injuries and lineups, last 5/10 game numbers, minutes and usage, opponent defense and pace, rest, weather, line movement. It drops anything with a red flag (player out, stale line) and nudges the ranking up or down. The best 10 are sent.

Telegram gets a ranked summary, then one detailed message per pick: research bullets, sources, market read, risk, and a ¼-Kelly stake suggestion.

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

- Odds API: about 100 credits a day, capped at 130 (~3,000–3,900/month).
- Claude research: Sonnet plus up to 25 web searches, roughly $0.50–1 a day.

## Optional variables (Variables tab)

| Variable | Default | What it does |
|---|---|---|
| `NUM_PICKS` | 10 | Picks per day |
| `BET_BOOKS` | `draftkings,fanduel` | Books to recommend |
| `MIN_EDGE` | 0.015 | Minimum edge (0.02 = 2%) |
| `CREDIT_BUDGET` | 130 | Max Odds API credits per run |
| `PROP_EVENTS_PER_SPORT` | 4 | Games per sport for props (NBA uses 7; 0 turns props off) |
| `RESEARCH_MODEL` | `claude-sonnet-5-5` | Model for research |
| `RESEARCH_SEARCHES` | 25 | Max web searches per day |

## Caveats

These are price edges plus a news check, not locks. Even +5% edges lose 40–50% of the time; profit shows up over hundreds of bets, not every day. Stick to the stake sizes. 1-800-GAMBLER if it stops being fun.
