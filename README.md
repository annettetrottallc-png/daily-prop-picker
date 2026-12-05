# Daily prop picker

Every day at **11 AM Eastern**, this sends 10 picks to Telegram: a mix of player props, spreads and moneylines across NBA, NFL, college football and college basketball, for games starting in the next 20 hours.

## How picks are chosen

1. Pull moneylines and spreads for every game today (US + EU books, so Pinnacle is included as a sharp reference).
2. Pull player props for the 4 busiest games in each sport.
3. For each two-sided market, remove the vig to get a **fair probability**: Pinnacle's line if it has one, otherwise the median across books (at least 3 books required).
4. Find the better price between DraftKings and FanDuel, and compute **edge = fair probability × decimal price − 1**.
5. Keep picks between −250 and +250 with an edge of 1.5% to 15% (bigger edges usually mean a stale line), max 2 per game, never both sides of a bet. At least one prop, one spread and one moneyline make the list when they qualify.

If nothing clears the bar, you get a message saying so instead of forced picks.

## Setup (one time, ~5 minutes)

### 1. Telegram
- Bot token: from @BotFather (`/mybots` → your bot → API Token).
- Chat ID: send your bot any message, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `message.chat.id`.

### 2. GitHub secrets
In this repo: **Settings → Secrets and variables → Actions → New repository secret**. Add:

| Name | Value |
|---|---|
| `ODDS_API_KEY` | your key from the-odds-api.com |
| `TELEGRAM_BOT_TOKEN` | the bot token |
| `TELEGRAM_CHAT_ID` | your chat ID |

### 3. Test it
**Actions → Daily picks → Run workflow.** The picks should land in Telegram within a minute.

## API credits

A typical day uses about 16 credits for game lines plus 2–4 per game for props, capped at **90 per run** (about 2,700 a month). If your plan is the free 500/month one, add an Actions *variable* (same settings page, Variables tab) `CREDIT_BUDGET` = `15` and `PROP_EVENTS_PER_SPORT` = `0`; you'll get spreads and moneylines only. The 20K plan handles the defaults easily.

## Optional variables

| Variable | Default | What it does |
|---|---|---|
| `NUM_PICKS` | 10 | Picks per day |
| `BET_BOOKS` | `draftkings,fanduel` | Only recommend these books, e.g. `draftkings,fanduel` |
| `MIN_EDGE` | 0.015 | Minimum edge (0.02 = 2%) |
| `CREDIT_BUDGET` | 90 | Max API credits per run |
| `PROP_EVENTS_PER_SPORT` | 4 | Games per sport to pull props for |

## Caveats

These are price-based edges against the market, not locks. College props are thin and many days will have none. Bet responsibly; 1-800-GAMBLER if it stops being fun.
