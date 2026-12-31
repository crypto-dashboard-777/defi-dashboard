# Grokbot: eyes on the real pages

Read-only, watch-only. Never sign, approve, deposit, borrow, repay or send. No keys on that machine.
Addresses (public): EVM `0xe16be042f9433779909a972669be3a2003956348`, Solana `36RwE5mMFqZhkMrC445AYXSQpj8xDtRLC3QfnNx18e1F`.

## How it reads: BY OPENING THE PAGES IN A BROWSER
Every value comes from what the page visibly shows. Do not substitute APIs, subgraphs or on-chain calls; the point is
to see what the UI says so we can compare it with our own data. If a value is not on the page, omit it (do not
back-fill from an API). Add `"source":"browser"` to each reading. For quotes, type the size into the page's own
input and read the rate it displays.

## Bonuses and incentives (Aave especially)
On every lending page read the supply and borrow ROWS (not the header totals). Aave's supply row shows only what Aave
itself pays (e.g. syrupUSDC 1.06%, with a rewards icon), the header "APY 0%" is wrong for us. Hover the icon and record:
`supply_apy` (row, incl. bonus), `supply_incentive_apy`, `borrow_apy` (row, after incentives), `borrow_incentive_apy`
(how much the bonus lowers the borrow rate) and `incentive_note` (token, end date if shown). The monitor adds the
issuer's own yield on top of Aave's supply row to get the loop's real return.

## Euler yzPrime (Yuzu's site is blocked, so Euler's page is the price source)
On the Euler position page record `collateral_usd` AND `collateral_tokens` (the yzPrime count, e.g. 215670 from "~215.67K yzPrime"),
plus `debt_usd`, `net_apy`, `roe`, `health`, `ltv`, `liq_ltv`, `net_value_usd`. The monitor logs USD / tokens as yzPrime's price on every
reading and builds the realised yield from that (needs 3 days).

## Yuzu
`https://app.yuzu.money/rwa/yzprime` (the yzPrime page) is reachable (the marketing site / other URLs may be blocked). On yzPrime's card record `apy` (Est. APY,
7.25 on 29 Nov) and `nav` (Prevailing NAV, 1.03803) under key `yield:yzPrime`.

## Where it writes
HTTP POST to the Railway inbox (`defi-grokbot-inbox`, service `inbox`). URL and secret key are given to Grokbot
directly and are NOT stored in this repo. The monitor pulls `GET /readings` every run (URL+key from env
`INBOX_URL`/`INBOX_KEY` or `~/.defi_inbox`) and saves them to `outputs/monitor/readings/inbox.json`.
Readings merge by `key`, so each job can post only its own keys.

    POST <URL>/ingest   header: x-key: <KEY>   body: {"readings":[{"key","label","url","ts","values":{...}}]}

`ts` = UTC time you read the page, ends in Z. Numbers only. APY/LTV in percent numbers, health plain.
Omit what you cannot see. If a page fails: `"values":{}` plus `"error"`.

## Job 1, every 10 min: positions as the page shows them (key `pos:<slug>`)
**The list of positions is NOT written here any more.** At the start of every cycle fetch

    https://crypto-dashboard-777.github.io/defi-dashboard/grokbot_jobs.json

(the monitor rebuilds it from the wallet every 30 min, so new, resized and closed positions appear there by themselves).
For each entry in `positions`: open `url` in the browser (follow `how` when given), read the `fields`, post under `key`.
- `debt_usd` is ALL debt rows added together. `expect_net_usd` is what the monitor thinks the net value is: if the page
  differs by more than 2%, post what the page says and add `"mismatch": true`.
- When `per_debt` is true (two or more borrowed tokens, e.g. Aave Monad GHO + USDT0) also post
  `"debts": {"GHO": {"amount": 68817.9, "apy": 4.72}, "USDT0": {"amount": 270550, "apy": 5.19}}` and set `borrow_apy`
  to the blended figure the page shows (Aave: "Your Borrows" APY, 5.09 in that example).
- `supply_apy` is the supply ROW (Aave's bonus, e.g. 0.95), never Aave's headline Net APY.
- An entry with an empty `url` has no page to read yet: skip it and post `"values":{}, "error":"no url"`.
- Stop reading any key that is no longer in the list. Never record claimable rewards.
- Job 2's token list is the `yields` array of the same file.

## Job 2, every 30-60 min: collateral tokens at the issuer (key `yield:<symbol>`)
apy, nav, tvl_usd, redemption_queue_usd, queue_growing, market_price, nav_vs_market_pct.
Symbols: mF-ONE, mGLOBAL, yzPrime, ONyc, syrupUSDC, syrupUSDT, sUSDe, sUSDai, reUSD, PRIME, sfrxUSD.

## Job 3, daily: quotes at $250K (key `quote:<chain>-<collateral>-<debt>-250000`, `scan:<protocol>-<chain>`)
Fluid multiply pages: the borrow rate quoted at size, net_apy, leverage. sUSDai/GHO on Plasma, Arbitrum, Ethereum;
sUSDai/USDT0 Plasma; sUSDai/USDC and USDT Arbitrum. Plus the top 10 loop strategies listed on Fluid and Morpho.

## Job 4, watchdog
`python3 outputs/market_monitor.py` runs on the Mac (launchd, every 30 min) and in GitHub Actions.

## Job 5, daily (08:00 Israel time): the full rundown
Fetch `https://crypto-dashboard-777.github.io/defi-dashboard/digest.json` (rebuilt about every 30 min by the monitor).
Send `message` IN FULL, exactly as written: balance and what changed it, what needs attention, every position with its rate and what
it earned over 24 hours, 7 and 30 days, borrow-rate moves, promised vs actual APY, market caps, NAV gaps. Do not shorten it, merge
positions or change numbers. If it does not fit in one message, split it between sections. If `generated` is more than 2 hours old,
say so on the first line.

## Job 7, every 6 hours (02:00, 08:00, 14:00, 20:00 Israel time): borrow rates
Fetch the same `digest.json` and read `rates_6h`. If `changed` is true, send `rates_6h.message` exactly as written. If it is false,
send nothing. "Drastic" is already decided by the monitor: a move of 1 point or more, or of half a point when that is at least a
quarter of the rate.

## Always: is the monitor alive?
When you fetch `digest.json`, compare its `generated` time with now. If it is more than 6 hours old, push once: "The DeFi monitor has
stopped updating since <time>". Do not send an old digest as if it were new.

## Job 6, every 10 min: critical alerts, pushed immediately
Fetch the same `digest.json`. Keep the list of `critical[].key` values you have already pushed. For every critical key you have
not pushed yet, send a push right away (title "CRITICAL", body = its `msg`, in full) and remember the key. Each critical item
carries `since` (when it first appeared; a gap of under 12 hours does not restart it) and `new` (true for its first 25 minutes).
Push only items whose `since` you have not pushed before: an item that drops out and returns with the same `since` is NOT new.
In the same check, read `events[]`: positions the user opened or closed in the last 24 hours. Push each `key` once, with its `msg`,
titled "Position change". Warnings (`warnings[]`) are only included in the daily digest. `context[]` is protocol-wide background (all of a protocol's
products, not the user's token alone): mention it only as "context", never as an alert. `moves` lists what changed in the last
day per position, per token price and per wallet token: use it to explain a change in the total.
The Aave pages (supply bonus, every debt row, health) are read by the cloud job itself every 10 minutes in watch-only mode,
so job 1 no longer needs to read Aave V3 dashboards.
Typical critical items: a token's size falling fast (e.g. reUSD supply -46% in 7d), health factor near liquidation, a borrow-rate jump,
no fresh snapshot for hours (the Mac may be asleep).

## What the monitor now does by itself (no Grokbot needed)
- reads every borrow and supply rate from each protocol's own API every 30 min (Aave V3 and V4, Fluid, Morpho, Curve, Kamino, Loopscale)
  and keeps a permanent log; Grokbot's page readings are the second source and any disagreement is shown under "Data checks".
- tracks every token's size (on-chain supply, issuer page TVL, CoinGecko, DefiLlama) and flags falls over 1, 3, 7, 14 and 30 days.
- keeps a ledger of real dollars earned vs money moved (Ledger page).
