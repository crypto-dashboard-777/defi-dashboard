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

## Job 1, every 5-10 min: positions as the page shows them (key `pos:<slug>`)
Fields: net_apy, supply_apy, borrow_apy (row APYs after incentives, NOT Aave's headline Net APY), health, ltv, liq_ltv,
net_value_usd, debt_usd, collateral_usd. Never record claimable rewards.
Keys: pos:aavev3-ethereum-mglobal-rlusd, pos:aavev3-mantle-syrupusdt-gho, pos:aavev3-monad-syrupusdc-usdt0,
pos:aavev3-plasma-susde-usdt0, pos:fluid-ethereum-reusd-gho, pos:fluid-plasma-susdai-gho,
pos:fluid-arbitrum-susdai-gho (https://fluid.io/42161/borrowing/vaults/92/strategies/multiply),
pos:euler-monad-yzprime-usdc, pos:morpho-ethereum-pt-reusd-10dec2026-usdc, pos:morpho-ethereum-prime-pyusd,
pos:morpho-ethereum-mf-one-usdc, pos:curvellamalend-ethereum-sfrxusd-crvusd, pos:kamino-solana-onyc-usdc,
pos:pendlev2-ethereum-pt-reusde-10dec2026 (also pt_price, implied_apy).

## Job 2, every 30-60 min: collateral tokens at the issuer (key `yield:<symbol>`)
apy, nav, tvl_usd, redemption_queue_usd, queue_growing, market_price, nav_vs_market_pct.
Symbols: mF-ONE, mGLOBAL, yzPrime, ONyc, syrupUSDC, syrupUSDT, sUSDe, sUSDai, reUSD, PRIME, sfrxUSD.

## Job 3, daily: quotes at $250K (key `quote:<chain>-<collateral>-<debt>-250000`, `scan:<protocol>-<chain>`)
Fluid multiply pages: the borrow rate quoted at size, net_apy, leverage. sUSDai/GHO on Plasma, Arbitrum, Ethereum;
sUSDai/USDT0 Plasma; sUSDai/USDC and USDT Arbitrum. Plus the top 10 loop strategies listed on Fluid and Morpho.

## Job 4, watchdog
`python3 outputs/market_monitor.py` runs on the Mac (launchd, every 30 min) and in GitHub Actions.
