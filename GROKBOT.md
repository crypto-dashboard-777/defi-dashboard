# Grokbot jobs (what it adds that code cannot)

Code already pulls from public APIs and on-chain contracts (rates, NAVs for mF-ONE/mGLOBAL/sfrxUSD/PTs, supply/AUM).
Grokbot is the "eyes on the real pages" layer: what the UI actually shows, which is what we trust and compare against.

## Loop 1 - FAST (every 5-10 min): net APY and health of every position, as the page shows it
Open each lending page in watch-only mode and record per position:
`page_net_apy`, `page_supply_apy`, `page_borrow_apy` (after incentives), `health`, `ltv`, `liq_ltv`, `net_value_usd`, `debt_usd`, `collateral_usd`.
Pages: Aave (Ethereum Horizon+Core, Mantle, Monad, Plasma), Fluid (Ethereum, Plasma, Arbitrum), Morpho (3 markets), Euler (Monad), Curve LlamaLend, Kamino, Loopscale.
Key = `pos:<protocol>-<chain>-<collateral>-<debt>`. The monitor shows page vs ours vs yieldz and alerts if they differ by >0.5 points,
and alerts on any health below 1.04.

## Loop 2 - SLOW (every 30-60 min): the collateral token at its issuer
For each collateral token record `nav`, `apy` (the issuer's own yield), `tvl_usd`/AUM, redemption queue and limits.
Midas (mF-ONE, mGLOBAL), Yuzu (yzPrime), OnRe (ONyc - the only token with no NAV source yet), Maple (syrupUSDC/USDT), Ethena (sUSDe),
USD.AI (sUSDai), Re (reUSD), Hastra (PRIME), Frax (sfrxUSD). Key = `yield:<symbol>`.
Flag in the reading if the page's NAV differs from the last reading by more than 0.5%.

## Loop 3 - DAILY: quotes at your size and opportunity scan
On Fluid's Multiply/strategies pages enter the real size ($250K) and record the borrow rate the page QUOTES for that size, not the headline.
Do this for: sUSDai/GHO on Plasma and Arbitrum, sUSDai/USDT0 Plasma, sUSDai/USDC and USDT on Arbitrum, and any position we are considering moving.
Key = `quote:<protocol>-<chain>-<collateral>-<debt>-<size>`. Also record the top 10 net-APY loop strategies the page lists. Key = `scan:<protocol>-<chain>`.

## Loop 4 - WATCHDOG (every 5 min, no browser)
`python outputs/market_monitor.py` (stdlib only) so alerts do not depend on the Mac being awake. It commits its output files.

# Grokbot instructions: browser readings for the DeFi monitor

You run on a timer (every 30 min is enough; every 10 min for the rows marked FAST).
You use a real browser with an **empty wallet** (no funds, no seed phrase of the real wallet,
ever). Connect the empty wallet only if a page insists. Never sign or approve anything.

## What to do each run
1. Open each page in the checklist below.
2. Read the values listed for it, exactly as displayed (numbers only, no `%`/`$`/commas).
3. Write ONE file: `outputs/monitor/readings/grokbot.json` (overwrite it each run):
   ```json
   {"readings":[
     {"key":"yield:syrupUSDC","label":"Maple syrupUSDC","url":"https://app.maple.finance/...",
      "ts":"2026-11-27T14:00:00Z",
      "values":{"apy":5.12,"nav":1.1932,"market_price":1.1930,"nav_vs_market_pct":0.02,
                "redemption_queue_usd":0,"queue_growing":false,"tvl_usd":615000000}}
   ]}
   ```
   - `ts` = the time you read it, UTC ISO-8601 with `Z`.
   - Omit a field you cannot see. Never guess or carry an old number forward.
   - If a page fails to load, still write the reading with `"values":{}` and `"error":"<why>"`.
4. `git pull --rebase`, commit only that file ("grokbot: readings <time>"), `git push`.
   If push is rejected, pull --rebase and push again.

The monitor (GitHub Actions, every 15 min) merges your file, keeps the history, raises
alerts, and updates `docs/monitor.html`. Keys must be exactly as below.

## Checklist (inferred from the portfolio, correct me)
| key | page | read |
|---|---|---|
| `yield:syrupUSDC` | Maple app, syrupUSDC | apy, nav/price, tvl, withdrawal queue |
| `yield:syrupUSDT` | Maple app, syrupUSDT | apy, nav/price, tvl, withdrawal queue |
| `yield:sUSDe` | Ethena, sUSDe | apy, tvl, cooldown days |
| `yield:sUSDai` | USD.AI, sUSDai | apy, nav, tvl, withdrawal queue |
| `yield:reUSD` | Re protocol, reUSD/reUSDe | apy, nav, tvl, redemption queue |
| `yield:mGLOBAL` | Midas, mGLOBAL | apy, nav (redemption price), tvl, instant-redeem limit |
| `yield:mF-ONE` | Midas, mF-ONE | apy, nav, tvl, instant-redeem limit |
| `yield:PRIME` | PRIME issuer page (Hastra?) | apy, nav, tvl |
| `yield:yzPrime` | Yuzu Money, yzPrime | apy, nav, tvl, redemption queue  (FAST: Euler position, health ~1.05) |
| `yield:ONyc` | OnRe, ONyc | apy, nav, tvl  (FAST) |
| `yield:D2` | D2.finance, Alpha fund | apy/return, nav, withdrawal status |
| `pendle:PT-reUSD-10DEC2026` | Pendle, that market | implied_apy, pt_price, liquidity_usd, days_to_maturity |
| `pendle:PT-reUSDe-10DEC2026` | Pendle, that market | implied_apy, pt_price, liquidity_usd, days_to_maturity |
| `euler:monad-yzPrime-USDC` | Euler app, Monad, your yzPrime/USDC market | borrow_apy, supply_apy, utilization, health, ltv, liq_ltv, available_liquidity |
| `fluid:plasma-sUSDai-GHO` | Fluid app, Plasma vault sUSDai/GHO | borrow_apy, borrowable_usd (FAST: rate jumped to ~28%) |

Field names are fixed: `apy`, `nav`, `market_price`, `nav_vs_market_pct`, `tvl_usd`,
`redemption_queue_usd`, `queue_growing`, `implied_apy`, `borrow_apy`, `supply_apy`,
`utilization`, `health`, `ltv`, `liq_ltv`, `available_liquidity`, `borrowable_usd`,
`days_to_maturity`, `pt_price`, `liquidity_usd`. Use percent numbers for APY/utilization (5.12 = 5.12%).

## Watch-only wallet readings (position-level, from the real UIs)
Use watch-only / view-address mode (no connection, no signing) with the PUBLIC addresses:
EVM `0xe16be042f9433779909a972669be3a2003956348`, Solana `36RwE5mMFqZhkMrC445AYXSQpj8xDtRLC3QfnNx18e1F`.
For each position the UI shows, record `health`, `ltv`, `liq_ltv`, `net_apy`, `roe`, `borrow_apy`,
`supply_apy`, `net_value_usd`, `debt_usd`, `collateral_usd`. Do NOT record claimable/available rewards balances (we cannot tell when they accrued). Keys: `pos:aave-eth-mglobal-rlusd`,
`pos:aave-mantle-syrupusdt-gho`, `pos:aave-monad-syrupusdc-usdt0`, `pos:aave-plasma-susde-usdt0`,
`pos:fluid-eth-reusd-gho`, `pos:fluid-plasma-susdai-gho`, `pos:euler-monad-yzprime-usdc`,
`pos:morpho-eth-pt-reusd-usdc`, `pos:morpho-eth-prime-pyusd`, `pos:morpho-eth-mf-one-usdc`,
`pos:curve-eth-sfrxusd-crvusd`, `pos:kamino-sol-onyc-usdc`, `pos:loopscale-sol` (if any).

## Page rules learned from real pages
- Record the APYs in the rows (e.g. Aave's Borrows row: the APY after incentives, 3.48%), not the page's headline "Net APY".
  Aave's Net APY (-36.41%) counts sUSDe's own yield as zero, so it is wrong for these positions. We compute net APY ourselves.
- Always include the collateral token's own yield from its issuer page (it is not shown on the lending page).

## Hard rules
- Read only. No transactions, no signatures, no approvals, no deposits.
- Real wallet seed phrases and keys never go on this machine.
- Do not edit any file except `outputs/monitor/readings/grokbot.json`.
