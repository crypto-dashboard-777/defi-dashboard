#!/usr/bin/env python3
"""Market monitor: rates, liquidity, market cap and outflow alerts for the
assets/markets in the latest portfolio snapshot.

Inputs : outputs/snapshots/*.json (what we hold), public protocol APIs,
         CoinGecko, and Grokbot browser readings in outputs/monitor/readings/*.json
Outputs: outputs/monitor/series.jsonl  (append-only, trimmed to 35 days)
         outputs/monitor/alerts.json   (current alerts)
         outputs/monitor/state.json    (notification de-dupe)
         docs/monitor.html             (dashboard page)
Optional push: set NTFY_TOPIC (ntfy.sh) and/or TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID.
Stdlib only. Python 3.9+.
"""
from __future__ import annotations

import glob
import html
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MON = ROOT / "outputs" / "monitor"
SNAPS = ROOT / "outputs" / "snapshots"
READINGS = MON / "readings"
UA = {"User-Agent": "Mozilla/5.0 (market-monitor)"}

AAVE_CHAINS = {"Ethereum": 1, "Monad": 143, "Plasma": 9745, "Mantle": 5000}
FLUID_CHAINS = {"Ethereum": 1, "Plasma": 9745, "Arbitrum": 42161, "Base": 8453}
KAMINO_MARKETS = {"ONyc": "47tfyEG9SsdEnUm9cw5kY9BXngQGqu3LBoop9j5uTAv8"}  # OnRe Market

# symbol -> CoinGecko id. Unlisted assets simply get no market cap.
CG_IDS = {
    "sUSDe": "ethena-staked-usde", "syrupUSDC": "syrupusdc", "syrupUSDT": "syrupusdt",
    "USDG": "global-dollar", "GHO": "gho", "RLUSD": "ripple-usd", "PYUSD": "paypal-usd", "crvUSD": "crvusd",
    "sfrxUSD": "staked-frax-usd", "USDT": "tether", "USDC": "usd-coin", "USDT0": "usdt0",
    "sUSDai": "susdai", "ONyc": "onyc", "mGLOBAL": "midas-fasanara-global-open",
    "syrupUSDG": "syrup-usdg", "reUSD": "re-protocol-reusd", "reUSDe": "re-protocol-reusde", "mF-ONE": "midas-mf-one",
    "PRIME": "hastra-prime", "PST": "payfi-strategy-token-usdc",
}

# alert thresholds
HF_CRIT, HF_WARN = 1.02, 1.04  # the book runs ~90% LTV loops, so 1.02-1.06 is normal
UTIL_CRIT, UTIL_WARN = 0.95, 0.93   # ~90% is the target (kink) on these markets, so 89-92% is normal
UTIL_SUSTAINED, UTIL_SUSTAINED_H = 0.915, 12   # warn below UTIL_WARN only if it has stayed this high this long
PAGE_RATE_MAX_MIN = 180   # a page reading older than this is not used as a live borrow rate
NAV_GAP_CLEAR_RATIO, NAV_FLAT_H = 0.75, 6   # NAV-gap alert clears below 75% of the trigger; a quote flat this long is treated as stale
OUTFLOW_24H, OUTFLOW_7D = -0.10, -0.20
MCAP_24H = -0.10
BORROW_JUMP_REL, BORROW_JUMP_ABS = 0.30, 0.01
READING_STALE_H = 3
NOW = datetime.now(timezone.utc)


def http(url, body=None, timeout=40):
    data = json.dumps(body).encode() if body is not None else None
    h = dict(UA)
    if body is not None:
        h["Content-Type"] = "application/json"
    last = None
    for _ in range(2):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data, h), timeout=timeout) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(8 if "429" in str(e) else 1.5)  # CoinGecko rate limit: back off
    raise last


def f(x, d=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


# ----------------------------------------------------------------- holdings
# ----------------------------------------------------------------- stable position ids
# A position is "protocol|chain|collateral|main debt token". When you rebalance between two debt tokens the biggest one flips,
# which used to rename the position and wipe its history. The id now keeps the token it already had while that token is still owed.
DEBT_PREF = None


def _pref_path():
    return MON / "debt_pref.json"


def _seed_pref():
    cnt = {}
    for fp in sorted(SNAPS.glob("2*.json"))[-700::8]:
        try:
            d = json.load(open(fp))
        except Exception:  # noqa: BLE001
            continue
        for x in d.get("positions", []):
            sup = sorted(x.get("supplied") or [], key=lambda t: -t["usd"])
            bor = sorted(x.get("borrowed") or [], key=lambda t: -t["usd"])
            if not sup or not bor:
                continue
            key = ("%s|%s|%s" % (x["protocol"], x["chain"], sup[0]["token"])).replace(" ", "")
            c = cnt.setdefault(key, {})
            c[bor[0]["token"]] = c.get(bor[0]["token"], 0) + 1
    return {k: [t for t, _n in sorted(v.items(), key=lambda kv: -kv[1])] for k, v in cnt.items()}


def _pref():
    global DEBT_PREF
    if DEBT_PREF is None:
        try:
            DEBT_PREF = json.load(open(_pref_path()))
        except Exception:  # noqa: BLE001
            DEBT_PREF = _seed_pref()
            try:
                MON.mkdir(parents=True, exist_ok=True)
                json.dump(DEBT_PREF, open(_pref_path(), "w"))
            except Exception:  # noqa: BLE001
                pass
    return DEBT_PREF


def pos_id(p, sup, bor, learn=False):
    """(id, key). learn=True records the choice so the next run keeps it."""
    s0 = sup[0]["token"] if sup else "-"
    key = ("%s|%s|%s" % (p["protocol"], p["chain"], s0)).replace(" ", "")
    toks = [t["token"] for t in bor if t["usd"] >= 50] or [t["token"] for t in bor[:1]]
    prefs = _pref().get(key, [])
    tok = next((t for t in prefs if t in toks), bor[0]["token"] if bor else "-")
    if learn and bor and tok not in prefs:
        prefs.append(tok)
        _pref()[key] = prefs
        try:
            json.dump(DEBT_PREF, open(_pref_path(), "w"))
        except Exception:  # noqa: BLE001
            pass
    return ("%s|%s" % (key, tok)).replace(" ", "")


TOKEN_ALIAS = {"USD\u20ae0": "USDT0", "ONYC": "ONyc"}


def _with_wallet(snap):
    """Snapshot positions plus one row for tokens sitting idle in the wallet, so totals include them and
    money moved between the wallet and a position does not look like a gain or a loss."""
    pos = []
    for q in snap.get("positions") or []:      # one name per token, whatever the source calls it
        if any(str(t.get("token")) in TOKEN_ALIAS for k in ("supplied", "borrowed") for t in q.get(k) or []):
            q = dict(q, **{k: [dict(t, token=TOKEN_ALIAS.get(str(t.get("token")), t.get("token"))) for t in q.get(k) or []] for k in ("supplied", "borrowed")})
        pos.append(q)
    w = sum(t.get("usd") or 0 for t in (snap.get("walletTokens") or []))
    if w >= 1000:
        pos.append({"protocol": "Wallet", "chain": "idle", "supplied": [{"token": "cash", "amount": w, "usd": w}], "borrowed": [],
                    "supSum": w, "borSum": 0, "net": w, "healthRate": None, "poolId": "",
                    "description": ", ".join("%s %.0f" % (t.get("token"), t.get("amount") or 0) for t in snap["walletTokens"] if (t.get("usd") or 0) >= 50)})
    return pos


def load_holdings():
    files = sorted(p for p in SNAPS.glob("2*.json"))
    snap = json.load(open(files[-1]))
    out = []
    for p in _with_wallet(snap):
        if p.get("protocol") == "Merkl" or (p.get("net") or 0) < 1000:
            continue
        sup = sorted(p.get("supplied") or [], key=lambda t: -t["usd"])
        bor = sorted(p.get("borrowed") or [], key=lambda t: -t["usd"])
        # Rabby mislabels the Euler Monad collateral (really Yuzu yzPrime) as USDC.
        if p["protocol"] == "Euler" and p["chain"] == "Monad" and sup and sup[0]["token"] == "USDC":
            sup[0] = dict(sup[0], token="yzPrime")
        out.append({
            "id": pos_id(p, sup, bor, learn=True),
            "protocol": p["protocol"], "chain": p["chain"], "poolId": p.get("poolId", ""), "market": p.get("market"), "ptype": "%s %s" % (p.get("type") or "", p.get("rabbyType") or ""),
            "sup": sup[0]["token"] if sup else None, "bor": (pos_id(p, sup, bor).split("|")[3] if bor else None),
            "bors": [(t["token"], t["amount"]) for t in bor if t["usd"] >= 50],
            "sup_amt": sup[0]["amount"] if sup else None,
            "sup_usd": p.get("supSum"), "bor_usd": p.get("borSum"), "net": p.get("net"),
            "health": p.get("healthRate"), "desc": p.get("description", ""),
        })
    return out, snap["capturedAt"], files[-1].name


# ----------------------------------------------------------------- fetchers
def pct(x):  # fraction -> fraction
    return f(x)


def fetch_aave(holds):
    obs = {}
    chains = sorted({AAVE_CHAINS[h["chain"]] for h in holds if h["protocol"] == "Aave V3" and h["chain"] in AAVE_CHAINS})
    if not chains:
        return obs
    q = ("query{markets(request:{chainIds:%s}){name chain{chainId} reserves{underlyingToken{symbol address} "
         "supplyInfo{apy{value} total{value}} borrowInfo{apy{value} utilizationRate{value} availableLiquidity{usd} total{usd}}}}}"
         % json.dumps(chains))
    try:
        ms = http("https://api.v3.aave.com/graphql", {"query": q})["data"]["markets"]
    except Exception as e:  # noqa: BLE001
        print("aave fetch failed:", e, file=sys.stderr)
        return obs
    for h in holds:
        if h["protocol"] != "Aave V3":
            continue
        cid = AAVE_CHAINS.get(h["chain"])
        cand = [m for m in ms if m["chain"]["chainId"] == cid]
        best = None
        for m in cand:
            r = {x["underlyingToken"]["symbol"]: x for x in m["reserves"]}
            if (h["bor"] is None or h["bor"] in r) and h["sup"] in r:
                best = (m, r)
                break
        if not best:  # collateral symbol can differ; fall back to the market that has the debt token
            for m in cand:
                r = {x["underlyingToken"]["symbol"]: x for x in m["reserves"]}
                if h["bor"] in r:
                    best = (m, r)
                    break
        if not best:
            continue
        m, r = best
        o = {"market": m["name"]}
        if h["sup"] in r:
            o["supply_apy"] = f(r[h["sup"]]["supplyInfo"]["apy"]["value"])
            o["sup_addr"] = (r[h["sup"]]["underlyingToken"] or {}).get("address")
        if h["bor"] and h["bor"] in r:
            b = r[h["bor"]]["borrowInfo"]
            o["borrow_apy"] = f(b["apy"]["value"])
            o["utilization"] = f(b["utilizationRate"]["value"])
            o["liquidity_usd"] = f(b["availableLiquidity"]["usd"])
            o["market_debt_usd"] = f((b.get("total") or {}).get("usd"))
            parts = [(amt, f(r[sym]["borrowInfo"]["apy"]["value"]), sym) for sym, amt in (h.get("bors") or []) if sym in r]
            if len(parts) > 1 and all(x[1] is not None for x in parts):
                o["borrow_apy_main"] = o["borrow_apy"]
                o["borrow_apy"] = sum(a * x for a, x, _ in parts) / sum(a for a, _, _ in parts)
                o["borrow_mix"] = ", ".join("%s %.2f%%" % (sy, x * 100) for _, x, sy in parts)
        if h["sup"] in r:
            o["market_supply_usd"] = f(((r[h["sup"]]["supplyInfo"].get("total") or {}).get("value")))
        obs[h["id"]] = o
    return obs


def fetch_fluid(holds):
    obs = {}
    cache = {}
    for h in holds:
        if h["protocol"] != "Fluid" or h["chain"] not in FLUID_CHAINS:
            continue
        cid = FLUID_CHAINS[h["chain"]]
        try:
            vs = cache.setdefault(cid, http(f"https://api.fluid.instadapp.io/v2/{cid}/vaults"))
        except Exception as e:  # noqa: BLE001
            print("fluid fetch failed:", e, file=sys.stderr)
            continue
        best = None
        for v in vs:
            try:
                if v["supplyToken"]["token0"]["symbol"] == h["sup"] and usdt(v["borrowToken"]["token0"]["symbol"]) == usdt(h["bor"]):
                    if f(v["borrowRate"]["vault"]["rate"], 0) <= 0:
                        continue      # smart-collateral/debt rows report rate 0 and odd units: not our plain vault
                    sz = f(v["totalBorrow"], 0) / 10 ** int(v["borrowToken"]["token0"]["decimals"])
                    if best is None or sz > best[0]:
                        best = (sz, v)
            except (KeyError, TypeError):
                continue
        if not best:
            continue
        v = best[1]
        bt = v["borrowToken"]["token0"]
        dec, px = int(bt["decimals"]), f(bt.get("price"), 1.0)
        st = v["supplyToken"]["token0"]
        sdec, spx = int(st["decimals"]), f(st.get("price"), 1.0)
        tot_b, lim = f(v["totalBorrow"], 0), f(v["borrowLimit"], 0)
        obs[h["id"]] = {
            "market": "vault " + v["address"][:8],
            "borrow_apy": f(v["borrowRate"]["vault"]["rate"], 0) / 10000.0,
            "supply_apy": f(v["supplyRate"]["vault"]["rate"], 0) / 10000.0,
            "utilization": (tot_b / lim) if lim and tot_b <= 1.5 * lim else None,  # a cap cut far below the debt means new borrowing is closed, not that the pool is full
             # share of the vault borrow cap used
            "liquidity_usd": f(v["borrowable"], 0) / 10 ** dec * px,  # what can still be borrowed
            "market_debt_usd": tot_b / 10 ** dec * px,
            "market_supply_usd": f(v["totalSupply"], 0) / 10 ** sdec * spx,
            "max_ltv": f(v["collateralFactor"], 0) / 10000.0,
            "liq_threshold": f(v["liquidationThreshold"], 0) / 10000.0,
        }
    return obs


def _morpho_wallet_markets():
    """The markets our wallet is actually in (collateral or debt > 0), straight from Morpho."""
    q = ('{marketPositions(first:100,where:{userAddress_in:["%s"]}){items{market{marketId lltv collateralAsset{symbol chain{network}} loanAsset{symbol} '
         'state{borrowApy netBorrowApy supplyApy utilization liquidityAssetsUsd supplyAssetsUsd borrowAssetsUsd rewards{asset{symbol} borrowApr}}} state{borrowAssets collateral}}}}' % "0xe16be042f9433779909a972669be3a2003956348")
    out = []
    try:
        for it in http("https://api.morpho.org/graphql", {"query": q})["data"]["marketPositions"]["items"]:
            if f(it["state"].get("borrowAssets"), 0) > 0 or f(it["state"].get("collateral"), 0) > 0:
                out.append(it["market"])
    except Exception as e:  # noqa: BLE001
        print("morpho positions failed:", str(e)[:80], file=sys.stderr)
    return out


def fetch_morpho(holds):
    obs = {}
    mine = None
    for h in holds:
        if h["protocol"] != "Morpho" or not h["sup"] or not h["bor"]:
            continue
        if mine is None:
            mine = _morpho_wallet_markets()
        def _net(i):
            return str(((i.get("collateralAsset") or {}).get("chain") or {}).get("network") or "").lower()
        c = [i for i in mine if i["collateralAsset"] and i["loanAsset"]
             and i["collateralAsset"]["symbol"] == h["sup"] and i["loanAsset"]["symbol"] == h["bor"]
             and (not _net(i) or _net(i).split()[0] == str(h["chain"]).lower().split()[0])]
        if not c and h["chain"] != "Ethereum":
            continue    # never borrow a rate from another chain's market: no rate is better than a wrong one
        if not c:   # fall back to a search by collateral symbol (largest market of that pair)
            q = ('{markets(first:50,where:{chainId_in:[1],search:"%s"}){items{marketId lltv collateralAsset{symbol} loanAsset{symbol} '
                 'state{borrowApy supplyApy utilization liquidityAssetsUsd supplyAssetsUsd borrowAssetsUsd}}}}' % h["sup"])
            try:
                items = http("https://api.morpho.org/graphql", {"query": q})["data"]["markets"]["items"]
            except Exception as e:  # noqa: BLE001
                print("morpho fetch failed:", e, file=sys.stderr)
                continue
            c = [i for i in items if i["collateralAsset"] and i["loanAsset"]
                 and i["collateralAsset"]["symbol"] == h["sup"] and i["loanAsset"]["symbol"] == h["bor"]]
        if not c:
            continue
        m = max(c, key=lambda i: f(i["state"].get("borrowAssetsUsd"), 0))
        s_ = m["state"]
        obs[h["id"]] = {
            "market": m["marketId"][:10], "borrow_apy": f(s_["borrowApy"]), "supply_apy": f(s_["supplyApy"]),
            "utilization": f(s_["utilization"]), "liquidity_usd": f(s_["liquidityAssetsUsd"]),
            "market_supply_usd": f(s_["supplyAssetsUsd"]), "market_debt_usd": f(s_["borrowAssetsUsd"]),
            "liq_threshold": f(m["lltv"], 0) / 1e18,
        }
        rw = sum(f(r_.get("borrowApr"), 0) or 0 for r_ in (s_.get("rewards") or []))
        if rw > 0 and f(s_.get("netBorrowApy")) is not None:
            obs[h["id"]]["borrow_reward_apr"] = rw
            obs[h["id"]]["net_borrow_apy"] = f(s_["netBorrowApy"])
            obs[h["id"]]["borrow_reward_token"] = ", ".join(sorted({(r_.get("asset") or {}).get("symbol") or "?" for r_ in s_["rewards"] if f(r_.get("borrowApr"), 0)}))
    return obs


def fetch_aave_v4(holds):
    """Aave V4: the wallet's own borrows and supplies straight from Aave's API (exact reserves and rates)."""
    obs = {}
    v4 = [h for h in holds if h["protocol"] == "Aave V4"]
    if not v4:
        return obs
    W_ = "0xe16be042f9433779909a972669be3a2003956348"
    q = ('{b:userBorrows(request:{query:{userChains:{user:"%s",chainIds:[1]}},orderBy:{amount:DESC},includeZeroBalances:false}){reserve{asset{underlying{info{symbol}}} summary{borrowApy{value}}} debt{amount{value}}} '
         's:userSupplies(request:{query:{userChains:{user:"%s",chainIds:[1]}},orderBy:{amount:DESC},includeZeroBalances:false}){reserve{asset{underlying{info{symbol}}} summary{supplyApy{value} underlyingApy{value}}} balance{amount{value}}}}' % (W_, W_))
    try:
        d = http("https://api.aave.com/graphql", {"query": q})["data"]
    except Exception as e:  # noqa: BLE001
        print("aave v4 fetch failed:", str(e)[:80], file=sys.stderr)
        return obs
    pool = [(x["reserve"]["asset"]["underlying"]["info"]["symbol"], f(x["debt"]["amount"]["value"], 0), f(x["reserve"]["summary"]["borrowApy"]["value"], 0)) for x in d.get("b") or []]
    sup = {x["reserve"]["asset"]["underlying"]["info"]["symbol"]: x for x in d.get("s") or []}
    for h in v4:
        parts = []
        for sym, amt in (h.get("bors") or []):
            c = [x for x in pool if x[0] == sym]
            if c:
                m = min(c, key=lambda x: abs(x[1] - amt))
                pool.remove(m)
                parts.append((amt, m[2], sym))
        if not parts:
            continue
        o = {"market": "Aave V4", "borrow_apy": sum(a * r for a, r, _ in parts) / sum(a for a, _, _ in parts),
             "borrow_mix": ", ".join("%s %.2f%%" % (sy, r * 100) for _, r, sy in parts)}
        sx = sup.get(h["sup"])
        if sx:
            o["supply_apy"] = f(sx["reserve"]["summary"]["supplyApy"]["value"], 0)
            o["underlying_apy"] = f(sx["reserve"]["summary"]["underlyingApy"]["value"], 0)
        obs[h["id"]] = o
    return obs


def fetch_pendle_implied():
    """{"PT-reUSD-20MAY2027": implied APY in %} for every active Pendle market on Ethereum: the fixed yield a PT earns to maturity."""
    out = {}
    try:
        for m_ in http("https://api-v2.pendle.finance/core/v1/1/markets/active", timeout=60).get("markets", []):
            ex = datetime.fromisoformat(m_["expiry"].replace("Z", "+00:00"))
            sym = "PT-%s-%s" % (m_["name"], ex.strftime("%d%b%Y").upper())
            if (m_.get("details") or {}).get("impliedApy") is not None:
                out[sym] = m_["details"]["impliedApy"] * 100
    except Exception as e:  # noqa: BLE001
        print("pendle implied failed:", str(e)[:80], file=sys.stderr)
    return out


def fetch_loopscale(holds):
    """Loopscale: the loan's own APY, loan-to-value limits and end time from its API."""
    obs = {}
    hs = [h for h in holds if h["protocol"] == "Loopscale"]
    if not hs:
        return obs
    try:
        r = http("https://tars.loopscale.com/v1/markets/loans/info", {"borrowers": ["36RwE5mMFqZhkMrC445AYXSQpj8xDtRLC3QfnNx18e1F"], "page": 0, "pageSize": 20})
    except Exception as e:  # noqa: BLE001
        print("loopscale fetch failed:", str(e)[:80], file=sys.stderr)
        return obs
    loans = [x for x in r.get("items", []) if not (x.get("loan") or {}).get("closed") and x.get("ledgers")]
    for h in hs:
        amt = dict(h.get("bors") or []).get(h["bor"]) or 0
        best = None
        for x in loans:
            led = x["ledgers"][0]
            due = f(led.get("principalDue"), 0) / 1e6
            if best is None or abs(due - amt) < abs(best[0] - amt):
                best = (due, led, x)
        if not best:
            continue
        led = best[1]
        obs[h["id"]] = {"market": "loan " + best[2]["loan"]["address"][:8], "borrow_apy": f(led.get("apy"), 0) / 1e6,
                        "max_ltv": f((led.get("ltvRatios") or [0])[0], 0) / 1e6, "liq_threshold": f((led.get("lqtRatios") or [0])[0], 0) / 1e6,
                        "loan_end": led.get("endTime")}
    return obs


WALLET = "0xe16be042f9433779909a972669be3a2003956348"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from bonuses import Bonuses, usdt  # noqa: E402
BONUS = Bonuses(MON, WALLET)
CURVE_POS = {}   # {position id: Curve's own health / band numbers}


def fetch_curve(holds):
    obs = {}
    want = [h for h in holds if h["protocol"] == "Curve LlamaLend"]
    if not want:
        return obs
    try:
        ms = http("https://prices.curve.finance/v1/lending/markets/ethereum?per_page=500")["data"]
    except Exception as e:  # noqa: BLE001
        print("curve fetch failed:", e, file=sys.stderr)
        return obs
    for h in want:
        pid = (h["poolId"] or "").lower()
        m = next((x for x in ms if x["controller"].lower() == pid), None)
        if not m:
            continue
        ta, td = f(m["total_assets_usd"], 0), f(m["total_debt_usd"], 0)
        obs[h["id"]] = {
            "market": m["name"], "borrow_apy": f(m["borrow_apy"], 0) / 100.0, "supply_apy": f(m["lend_apy"], 0) / 100.0,
            "utilization": (td / ta) if ta else None, "liquidity_usd": max(ta - td, 0),
            "market_supply_usd": ta, "market_debt_usd": td,
        }
        try:
            u = http(f"https://prices.curve.finance/v1/lending/users/ethereum/{WALLET}/{m['controller']}/stats")
            if u.get("health_full") is not None:
                op, top = f(u.get("oracle_price")), f(u.get("price_high"))
                CURVE_POS[h["id"]] = {"health_pct": f(u["health_full"]), "oracle": op, "band_top": top, "band_low": f(u.get("price_low")),
                                      "dist_pct": (op / top - 1) * 100 if op and top else None, "soft_liq": bool(u.get("soft_liquidation")),
                                      "collateral": f(u.get("collateral")), "debt": f(u.get("debt"))}
        except Exception as e:  # noqa: BLE001
            print("curve user stats failed:", e, file=sys.stderr)
    return obs


def fetch_kamino(holds):
    obs = {}
    for h in holds:
        if h["protocol"] != "Kamino":
            continue
        mk = h.get("market") or KAMINO_MARKETS.get(h["sup"])      # the market this loan is in, from Kamino itself
        if not mk:
            continue
        try:
            rs = http(f"https://api.kamino.finance/kamino-market/{mk}/reserves/metrics?env=mainnet-beta")
        except Exception as e:  # noqa: BLE001
            print("kamino fetch failed:", e, file=sys.stderr)
            continue

        def pick(sym):
            c = [r for r in rs if r["liquidityToken"] == sym]
            return max(c, key=lambda r: f(r["totalSupplyUsd"], 0)) if c else None
        s, b = pick(h["sup"]), pick(h["bor"])
        o = {"market": "Kamino " + mk[:8]}
        if s:
            o["supply_apy"] = f(s["supplyApy"])
            o["market_supply_usd"] = f(s["totalSupplyUsd"])
            o["max_ltv"] = f(s.get("maxLtv"))
        if b:
            o["borrow_apy"] = f(b["borrowApy"])
            ts, tb = f(b["totalSupplyUsd"], 0), f(b["totalBorrowUsd"], 0)
            o["utilization"] = (tb / ts) if ts > 1000 else None
            o["liquidity_usd"] = max(ts - tb, 0)
            o["market_debt_usd"] = tb
        owed = [(a, pick(t)) for t, a in h.get("bors") or []]
        if len(owed) > 1 and all(r for _a, r in owed):        # several debts: the rate blended over what is owed
            o["borrow_apy"] = sum(a * (f(r["borrowApy"]) or 0) for a, r in owed) / sum(a for a, _r in owed)
            o["borrow_mix"] = ", ".join("%s %.2f%%" % (t, (f(r["borrowApy"]) or 0) * 100) for (t, _a), (_b, r) in zip(h["bors"], owed))
        obs[h["id"]] = o
    return obs


def fetch_coins(holds):
    syms = set()
    for h in holds:
        syms.update(s for s in (h["sup"], h["bor"]) if s)
    try:        # tokens idle in the wallet stay watched too
        syms.update(TOKEN_ALIAS.get(t.get("token"), t.get("token")) for t in json.load(open(sorted(SNAPS.glob("2*.json"))[-1])).get("walletTokens") or [] if (t.get("usd") or 0) >= 500)
    except Exception:  # noqa: BLE001
        pass
    ids = {s: CG_IDS[s] for s in syms if s in CG_IDS}
    out = {}
    if ids:
        try:
            g = http("https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&per_page=100"
                     "&price_change_percentage=24h,7d&ids=" + ",".join(sorted(set(ids.values()))))
            byid = {x["id"]: x for x in g}
            for s, i in ids.items():
                x = byid.get(i)
                if x:
                    out[s] = {"price": x["current_price"], "mcap": x["market_cap"],
                              "ch24": f(x.get("price_change_percentage_24h_in_currency")),
                              "ch7d": f(x.get("price_change_percentage_7d_in_currency")),
                              "supply": x.get("circulating_supply")}
        except Exception as e:  # noqa: BLE001
            print("coingecko fetch failed:", e, file=sys.stderr)
    for s in syms - set(out):
        out[s] = None  # unlisted/unknown
    return out


CG_PLATFORM = {"Ethereum": "ethereum", "Mantle": "mantle", "Plasma": "plasma", "Monad": "monad", "Solana": "solana", "Base": "base"}


YIELD_PAGE_MAX_H = 48      # an issuer-page reading older than this is history, not a live yield


def fresh_yield(readings, sym):
    r = readings.get("yield:" + str(sym)) or {}
    try:
        if (NOW - datetime.fromisoformat(r["ts"].replace("Z", "+00:00"))).total_seconds() <= YIELD_PAGE_MAX_H * 3600:
            return f((r.get("values") or {}).get("apy"))
    except Exception:  # noqa: BLE001
        pass
    return None


def token_growth(syms, days=45):
    """{token: (yearly % its price really grew, days measured)} from our own snapshots: median price of the first and the last day held."""
    px = {}
    for fp in sorted(SNAPS.glob("2*.json")):
        try:
            t = datetime.strptime(fp.name[:19], "%Y-%m-%dT%H-%M-%S").replace(tzinfo=timezone.utc)
            if (NOW - t).days > days:
                continue
            for q in _with_wallet(json.load(open(fp))):
                for x in q.get("supplied") or []:
                    if x.get("token") in syms and x.get("amount") and (x.get("usd") or 0) > 500:
                        px.setdefault(x["token"], []).append((t, x["usd"] / x["amount"]))
        except Exception:  # noqa: BLE001
            continue
    out = {}
    for sym, v in px.items():
        a = sorted(p for t, p in v if (t - v[0][0]).total_seconds() < 86400)
        b = sorted(p for t, p in v if (v[-1][0] - t).total_seconds() < 86400)
        d = (v[-1][0] - v[0][0]).total_seconds() / 86400 - 1
        if d >= 14:
            out[sym] = (((b[len(b) // 2] / a[len(a) // 2]) ** (365.0 / d) - 1) * 100, d)
    return out


def live_yields(holds, obs, yz, readings):
    """{token: (yearly %, where from)}: a page read in the last 2 days, else Aave's API, else yieldz, else the growth we measured."""
    out, grow = {}, token_growth({h["sup"] for h in holds if h.get("bor") and h["sup"]})
    for sy in VAULT_NAV:        # the vault's own on-chain rate over the last 7 days
        v = _vnav_cached(sy)
        a = [x for x in v if v[-1][0] - x[0] >= 6.5 * 86400] if v else []
        if a and NOW.timestamp() - v[-1][0] < 3 * 86400:
            grow[sy] = (((v[-1][1] / a[-1][1]) ** (365.0 * 86400 / (v[-1][0] - a[-1][0])) - 1) * 100, (v[-1][0] - a[-1][0]) / 86400)
    CTX["growth"] = grow
    for h in holds:
        sy = h["sup"]
        if not h.get("bor") or not sy or sy in out or sy.startswith("PT-"):
            continue
        same = [k["id"] for k in holds if k["sup"] == sy]
        page = fresh_yield(readings, sy)
        aave = next((f(obs[i]["underlying_apy"]) for i in same if (obs.get(i) or {}).get("underlying_apy")), None)
        yzv = next(((yz[i]["supply_apy"] or 0) for i in same if ((yz.get(i) or {}).get("supply_apy") or 0) > 0.001), None)
        if page is not None:
            out[sy] = (page, "issuer page")
        elif aave:
            out[sy] = (aave * 100, "Aave's API, live")
        elif yzv:
            out[sy] = (yzv * 100, "yieldz, live")
        elif sy in grow:
            out[sy] = (grow[sy][0], "how much its price really grew over the last %.0f days" % grow[sy][1])
    return out


def flat_yields(holds, readings):
    """{position id: (yearly % or None, note)} for deposits without a loan."""
    out = {}
    for h in holds:
        if h.get("bor") or h["protocol"] == "Wallet":
            continue
        desc, pool = str(h.get("desc") or ""), str(h.get("poolId") or "").lower()
        if "redeem" in desc.lower():
            out[h["id"]] = (0.0, "waiting to be redeemed")
            continue
        page, man = fresh_yield(readings, h["protocol"]), load_manual().get(h["protocol"]) or {}
        if page is not None:
            out[h["id"]] = (page, "%s, from its own page; gains are booked when its trading period ends" % (desc or h["protocol"]))
            continue
        if man.get("apy") is not None:
            out[h["id"]] = (f(man["apy"]), "%s, as read on %s" % (desc or h["protocol"], man.get("asof")))
            continue
        for sy, addr in VAULT_NAV.items():
            if pool.startswith(addr.lower()[:12]):
                v = _vnav_cached(sy) or vault_nav_series(sy)
                a = [x for x in v if v[-1][0] - x[0] >= 6.5 * 86400]
                if a:
                    out[h["id"]] = (((v[-1][1] / a[-1][1]) ** (365.0 * 86400 / (v[-1][0] - a[-1][0])) - 1) * 100, "%s, its on-chain rate over the last 7 days" % sy)
    return out


def watch_wallet_tokens(coins):
    """(wallet tokens, {token: NAV}, {token: own yield %}) for tokens idle in the wallet, so they stay watched when they leave a position."""
    try:
        wal = [dict(t, token=TOKEN_ALIAS.get(t.get("token"), t.get("token"))) for t in json.load(open(sorted(SNAPS.glob("2*.json"))[-1])).get("walletTokens") or []]
    except Exception:  # noqa: BLE001
        return [], {}, {}
    navs, ys = {}, {}
    for t in wal:
        sym, addr, plat = t.get("token"), str(t.get("id") or ""), CG_PLATFORM.get(t.get("chain"))
        if (t.get("usd") or 0) < 500 or sym in STABLE_DEBT or not addr.startswith("0x"):
            continue
        if not coins.get(sym) and plat:
            try:
                md = (http(f"https://api.coingecko.com/api/v3/coins/{plat}/contract/{addr}", timeout=25).get("market_data")) or {}
                if (md.get("current_price") or {}).get("usd"):
                    coins[sym] = {"price": md["current_price"]["usd"], "mcap": (md.get("market_cap") or {}).get("usd") or 0, "ch24": md.get("price_change_percentage_24h"),
                                  "ch7d": md.get("price_change_percentage_7d"), "supply": md.get("circulating_supply"), "src": "coingecko-contract"}
            except Exception as e:  # noqa: BLE001
                print("wallet token price failed", sym, str(e)[:80], file=sys.stderr)
        try:
            pts = http(YZ + "/intrinsic-apy/intraday?asset_address=%s&asset_symbol=%s" % (addr, urllib.request.quote(sym)))["data"]
            if pts:
                navs[sym], ys[sym] = pts[-1].get("exchange_rate"), pts[-1].get("intrinsic_apy")
        except Exception as e:  # noqa: BLE001
            print("wallet token NAV failed", sym, str(e)[:80], file=sys.stderr)
    return wal, navs, ys


def coins_by_contract(holds, yz, coins):
    """CoinGecko lookup by contract for collateral tokens the id map does not cover."""
    for h in holds:
        sym = h["sup"]
        if not sym or coins.get(sym):
            continue
        addr = (yz.get(h["id"]) or {}).get("supply_addr")
        plat = CG_PLATFORM.get(h["chain"])
        if not addr or not plat:
            continue
        try:
            x = http(f"https://api.coingecko.com/api/v3/coins/{plat}/contract/{addr}", timeout=25)
            md = x.get("market_data") or {}
            if md.get("market_cap", {}).get("usd") or md.get("current_price", {}).get("usd"):
                coins[sym] = {"price": md["current_price"]["usd"], "mcap": md["market_cap"].get("usd") or 0,
                              "ch24": md.get("price_change_percentage_24h"), "ch7d": md.get("price_change_percentage_7d"),
                              "supply": md.get("circulating_supply"), "src": "coingecko-contract"}
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.2)
    return coins


def pull_inbox():
    """Fetch Grokbot readings from the Railway inbox into readings/inbox.json (no secret is stored in the repo).
    URL+key come from env INBOX_URL/INBOX_KEY or the file ~/.defi_inbox (two lines: url, key)."""
    url, key = os.environ.get("INBOX_URL", ""), os.environ.get("INBOX_KEY", "")
    if not (url and key):
        try:
            ln = open(os.path.expanduser("~/.defi_inbox")).read().split()
            url, key = ln[0], ln[1]
        except Exception:  # noqa: BLE001
            return
    try:
        req = urllib.request.Request(url.rstrip("/") + "/readings", headers={"x-key": key})
        d = json.load(urllib.request.urlopen(req, timeout=20))
        out = []
        for r in d.get("readings", []):
            if r.get("key") and not str(r["key"]).startswith("test:"):
                r.pop("received", None) if not r.get("ts") else None
                out.append(r)
        if out:
            READINGS.mkdir(parents=True, exist_ok=True)
            (READINGS / "inbox.json").write_text(json.dumps({"readings": out}))
    except Exception as ex:  # noqa: BLE001
        print("inbox pull failed:", ex)


def load_readings():
    """Newest reading per key from Grokbot files. Each file: {"readings":[{key,label,url,ts,values:{...}}]}"""
    pull_inbox()
    best = {}
    for p in sorted(glob.glob(str(READINGS / "*.json"))):
        try:
            d = json.load(open(p))
        except Exception:  # noqa: BLE001
            continue
        for r in d.get("readings", []):
            k = r.get("key")
            if k and (k not in best or r.get("ts", "") >= best[k].get("ts", "")):
                best[k] = r
    return best


# ----------------------------------------------------------------- returns (from snapshot history)
WINDOWS = [1, 6, 12, 18, 24, 48, 72, 168]      # trailing hours for returns
POINTS = [0, 6, 12, 18, 24, 48, 72, 168]            # hours ago for point-in-time values


def _norm_pos(p):
    """(id, col_amt, col_px, debt_amt, debt_px) for one snapshot position; same id as load_holdings."""
    sup = sorted(p.get("supplied") or [], key=lambda t: -t["usd"])
    bor = sorted(p.get("borrowed") or [], key=lambda t: -t["usd"])
    if p["protocol"] == "Euler" and p["chain"] == "Monad" and sup and sup[0]["token"] == "USDC":
        sup[0] = dict(sup[0], token="yzPrime")
    pid = pos_id(p, sup, bor)
    ca = sup[0]["amount"] if sup else 0.0
    cp = (sup[0]["usd"] / ca) if sup and ca else 0.0
    da = bor[0]["amount"] if bor else 0.0
    dp = (bor[0]["usd"] / da) if bor and da else 0.0
    if len(bor) > 1 and all(t["token"] in STABLE_DEBT for t in bor):
        # several stablecoin debts in one position (e.g. USDT0 + GHO): count all of them, not just the largest
        da = sum(t["amount"] for t in bor)
        dp = (sum(t["usd"] for t in bor) / da) if da else 0.0
    return pid, ca, cp, da, dp


REPORTED = []
GLITCHES = []      # snapshot times dropped by load_hist as single-snapshot glitches


def reported_at(t):
    """Rabby's own reportedTotal (includes wallet balances) nearest to t, within 90 min."""
    if not REPORTED:
        return None
    best = min(REPORTED, key=lambda r: abs((r[0] - t).total_seconds()))
    tol = 5400 if abs((NOW - t).total_seconds()) < 36 * 3600 else 8 * 3600     # snapshots have gaps when the Mac sleeps
    return best[1] if abs((best[0] - t).total_seconds()) <= tol else None


def load_hist(days=8):
    """[(datetime, {id: {net, health, ca, cp, da, dp, sup, bor}})] oldest -> newest."""
    out = []
    REPORTED.clear()
    cutoff = NOW - timedelta(days=days, hours=2)
    for p in sorted(SNAPS.glob("2*.json")):
        try:
            t = datetime.strptime(p.name[:19], "%Y-%m-%dT%H-%M-%S").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if t < cutoff:
            continue
        try:
            d = json.load(open(p))
        except Exception:  # noqa: BLE001
            continue
        m = {}
        if d.get("reportedTotal"):
            REPORTED.append((t, d["reportedTotal"]))
        for x in _with_wallet(d):
            if x.get("protocol") == "Merkl" or (x.get("net") or 0) < 1000:
                continue
            pid, ca, cp, da, dp = _norm_pos(x)
            _sup = sorted(x.get("supplied") or [], key=lambda t_: -t_["usd"])
            m[pid] = {"net": x.get("net") or 0.0, "health": x.get("healthRate"), "ca": ca, "cp": cp, "da": da, "dp": dp,
                      "xs": sum(t_["usd"] for t_ in _sup[1:]),      # other supplied tokens in the same position, in dollars
                      "sup": x.get("supSum"), "bor": x.get("borSum")}
        out.append((t, m))
    tot = [(dict(REPORTED).get(t) or sum(x["net"] for x in m.values())) for t, m in out]
    bad = set()
    for i in range(1, len(out) - 1):
        a, b, c = tot[i - 1], tot[i], tot[i + 1]
        if a and abs(b - a) > max(5000.0, 0.01 * a) and abs(c - a) < 0.25 * abs(b - a):
            bad.add(out[i][0])       # taken mid-move, or a failed data call: not a real change
    if bad:
        GLITCHES[:] = sorted(bad)
        out = [x for x in out if x[0] not in bad]
        REPORTED[:] = [r for r in REPORTED if r[0] not in bad]
    return out


def _at(hist, t, tol_h=None):
    """Snapshot nearest to t within a tolerance that grows with distance from the anchor."""
    if not hist:
        return None
    anchor = hist[-1][0]
    if tol_h is None:
        tol_h = max(1.5, 0.25 * (anchor - t).total_seconds() / 3600)
    best = min(hist, key=lambda s: abs((s[0] - t).total_seconds()))
    return best if abs((best[0] - t).total_seconds()) <= tol_h * 3600 else None


def realized(hist, pid, hours):
    """Deposit-adjusted P&L and annualized return on equity over the trailing window.
    A step whose token amounts jump >0.3% is treated as a deposit/withdraw/borrow/repay:
    P&L for that step is price movement on the old quantities only."""
    T0 = hist[-1][0]
    s1 = hist[-1]
    s0 = _at(hist, T0 - timedelta(hours=hours))
    if not s1 or not s0 or pid not in s1[1] or pid not in s0[1]:
        return None
    seq = [s for s in hist if s0[0] <= s[0] <= s1[0] and pid in s[1]]
    if len(seq) < 2:
        return None
    span = (seq[-1][0] - seq[0][0]).total_seconds() / 3600
    if span < hours * 0.7:
        return None
    pnl, eq = 0.0, []
    for a, b in zip(seq, seq[1:]):
        x0, x1 = a[1][pid], b[1][pid]
        eq.append(x0["net"])
        flow = False
        if x0["ca"] and abs(x1["ca"] / x0["ca"] - 1) > 0.003:
            flow = True
        if x0["da"] and abs(x1["da"] / x0["da"] - 1) > 0.003:
            flow = True
        if flow:
            pnl += x0["ca"] * (x1["cp"] - x0["cp"]) - x0["da"] * (x1["dp"] - x0["dp"])
        else:
            pnl += x1["net"] - x0["net"]
    avg = sum(eq) / len(eq)
    if avg <= 0:
        return None
    return {"pnl": pnl, "roe": pnl / avg * (8760.0 / span), "span": span}


def returns_table(hist, holds):
    rows, tot = [], {w: {"pnl": 0.0, "eqw": 0.0, "n": 0} for w in WINDOWS}
    for h in holds:
        cells = {}
        for w in WINDOWS:
            r = realized(hist, h["id"], w)
            cells[w] = r
            if r:
                tot[w]["pnl"] += r["pnl"]
                tot[w]["eqw"] += h["net"] or 0
                tot[w]["n"] += 1
        rows.append((h, cells))
    totals = {w: ({"pnl": t["pnl"], "roe": (t["pnl"] / t["eqw"]) * (8760.0 / w)} if t["eqw"] > 0 and t["n"] else None)
              for w, t in tot.items()}
    return rows, totals


def points_table(hist, holds, series):
    rows = []
    for h in holds:
        cells = {}
        for hrs in POINTS:
            s = _at(hist, NOW - timedelta(hours=hrs))
            x = s[1].get(h["id"]) if s else None
            bapy = None
            ser = nearest_before(series, hrs) if hrs else None
            if hrs == 0:
                bapy = "live"
            elif ser:
                bapy = (ser.get("obs", {}).get(h["id"], {}) or {}).get("borrow_apy")
            cells[hrs] = (x, bapy)
        rows.append((h, cells))
    return rows


# ----------------------------------------------------------------- series
def load_series():
    p = MON / "series.jsonl"
    rows = []
    if p.exists():
        for line in open(p):
            try:
                rows.append(json.loads(line))
            except Exception:  # noqa: BLE001
                pass
    return rows


def nearest_before(rows, hours):
    target = NOW - timedelta(hours=hours)
    best = None
    for r in rows:
        t = datetime.fromisoformat(r["ts"])
        if t <= target:
            best = r
    return best


# ----------------------------------------------------------------- alerts
def evaluate(holds, obs, coins, readings, series):
    alerts = []

    def add(sev, key, msg):
        alerts.append({"sev": sev, "key": key, "msg": msg})

    p24, p7 = nearest_before(series, 24), nearest_before(series, 24 * 7)
    for h in holds:
        o = obs.get(h["id"], {})
        name = f'{h["protocol"]} {h["chain"]} {h["sup"]}/{h["bor"] or "-"}'
        hf = h.get("health")
        cp = CURVE_POS.get(h["id"])
        if cp:
            hf = None   # Rabby's figure is not Curve's; use the band distance instead
            if cp["soft_liq"]:
                add("critical", h["id"] + ":hf", f"{name}: IN SOFT LIQUIDATION (Curve)")
            elif cp["dist_pct"] is not None and cp["dist_pct"] < 1.0:
                add("warn", h["id"] + ":hf", f"{name}: {cp['dist_pct']:.2f}% from the top of the liquidation band (Curve)")
        if hf and hf < HF_CRIT:
            add("critical", h["id"] + ":hf", f"{name}: health {hf:.3f} (< {HF_CRIT})")
        elif hf and hf < HF_WARN:
            add("warn", h["id"] + ":hf", f"{name}: health {hf:.3f} (< {HF_WARN})")
        u = o.get("utilization")
        if u is not None and u >= UTIL_CRIT:
            add("critical", h["id"] + ":util", f"{name}: utilization {u:.0%} - exits may be blocked")
        elif u is not None and u >= UTIL_WARN:
            add("warn", h["id"] + ":util", f"{name}: utilization {u:.1%} (target is about 90%)")
        elif u is not None and u >= UTIL_SUSTAINED and _util_sustained(series, h["id"]):
            add("warn", h["id"] + ":util", f"{name}: utilization {u:.1%}, above {UTIL_SUSTAINED:.1%} for {UTIL_SUSTAINED_H}h or more")
        ba, sa = o.get("borrow_apy"), o.get("supply_apy")
        for lbl, prev in (("24h", p24),):
            po = (prev or {}).get("obs", {}).get(h["id"], {})
            pb = po.get("borrow_apy")
            if ba is not None and pb is not None and ba - pb > BORROW_JUMP_ABS and (pb == 0 or ba / pb - 1 > BORROW_JUMP_REL):
                add("warn", h["id"] + ":bjump", f"{name}: borrow APY {pb:.2%} -> {ba:.2%} in {lbl}")
            ms, pms = o.get("market_supply_usd"), po.get("market_supply_usd")
            if ms and pms and pms > 50000 and ms / pms - 1 <= OUTFLOW_24H:
                add("critical", h["id"] + ":out24", f"{name}: market deposits {pms/1e6:.2f}M -> {ms/1e6:.2f}M ({ms/pms-1:+.0%}) in 24h - OUTFLOW")
        if p7:
            po = p7.get("obs", {}).get(h["id"], {})
            ms, pms = o.get("market_supply_usd"), po.get("market_supply_usd")
            if ms and pms and pms > 50000 and ms / pms - 1 <= OUTFLOW_7D:
                add("warn", h["id"] + ":out7", f"{name}: market deposits {ms/pms-1:+.0%} over 7d - outflow")
        # negative carry using a browser-read collateral yield (if Grokbot supplied one)
        cy = ((CTX.get("yl") or {}).get(h["sup"]) or (None,))[0]
        mk = BONUS.rate(h["id"])
        day = [((r_.get("obs") or {}).get(h["id"]) or {}).get("borrow_apy") for r_ in series if (NOW - datetime.fromisoformat(r_["ts"])).total_seconds() <= 86400]
        day = [x for x in day if x is not None]
        if cy is not None and len(day) >= 6:
            b_, y_ = sum(day) / len(day) * 100 - mk["bor"], cy + mk["sup"]
            if b_ > y_ + 0.25:
                add("warn", h["id"] + ":carry", f"{name}: costs more than it earns; over the last 24h it borrowed at {b_:.1f}% against a {y_:.1f}% yield, bonuses included")
        # pendle-style expiry inside token symbol
        for tok in (h["sup"], h["bor"]):
            m = re.search(r"(\d{1,2})([A-Z]{3})(20\d\d)", tok or "")
            if m:
                try:
                    exp = datetime.strptime("".join(m.groups()), "%d%b%Y").replace(tzinfo=timezone.utc)
                    d = (exp - NOW).days
                    if d <= 21:
                        add("warn" if d > 7 else "critical", h["id"] + ":exp", f"{name}: {tok} matures in {d} days")
                except ValueError:
                    pass
    for s, c in coins.items():
        if c and c.get("ch24") is not None and c["ch24"] / 100 <= MCAP_24H:
            add("critical", "coin:" + s, f"{s}: price {c['ch24']:+.1f}% in 24h")
        if c and c.get("mcap") and p24:
            pm = ((p24.get("coins") or {}).get(s) or {}).get("mcap")
            if pm and c["mcap"] / pm - 1 <= MCAP_24H:
                add("critical", "mcap:" + s, f"{s}: market cap {c['mcap']/1e6:.0f}M ({c['mcap']/pm-1:+.0%} in 24h)")
        if c and c.get("price") and s in ("USDC", "USDT", "GHO", "RLUSD", "PYUSD", "crvUSD", "USDT0") and abs(c["price"] - 1) > 0.01:
            add("critical", "peg:" + s, f"{s}: off peg at ${c['price']:.4f}")
    for k, r in readings.items():
        try:
            age = (NOW - datetime.fromisoformat(r["ts"].replace("Z", "+00:00"))).total_seconds() / 3600
        except Exception:  # noqa: BLE001
            continue
        if k.startswith("pos:") and k not in {"pos:" + slug(h_["id"]) for h_ in holds}:
            continue      # a page of a position that is no longer held
        if READING_STALE_H < age <= 24 * 7:
            add("warn", "stale:" + k, f"Grokbot reading '{k}' is {age:.1f}h old")
        v = r.get("values") or {}
        if f(v.get("nav_vs_market_pct")) is not None and abs(f(v["nav_vs_market_pct"])) > 1.0:
            add("critical", "navgap:" + k, f"{k}: NAV vs market gap {v['nav_vs_market_pct']}%")
        if f(v.get("redemption_queue_usd"), 0) > 0 and v.get("queue_growing"):
            add("warn", "queue:" + k, f"{k}: redemption queue growing ({v.get('redemption_queue_usd')})")
    order = {"critical": 0, "warn": 1}
    return sorted(alerts, key=lambda a: order[a["sev"]])


def _util_sustained(series, pid):
    """True if every utilization reading of this pool over the last UTIL_SUSTAINED_H hours was at or above UTIL_SUSTAINED."""
    pts = []
    for r in series or []:
        try:
            t = datetime.fromisoformat(r["ts"])
        except Exception:  # noqa: BLE001
            continue
        u = ((r.get("obs") or {}).get(pid) or {}).get("utilization")
        if u is not None and (NOW - t).total_seconds() <= UTIL_SUSTAINED_H * 3600:
            pts.append((t, u))
    if len(pts) < 6 or (NOW - min(t for t, _ in pts)).total_seconds() < (UTIL_SUSTAINED_H - 2) * 3600:
        return False
    return all(u >= UTIL_SUSTAINED for _, u in pts)


# ----------------------------------------------------------------- notify
def notify(alerts):
    sp = MON / "state.json"
    state = json.load(open(sp)) if sp.exists() else {}
    fresh = []
    for a in alerts:
        last = state.get(a["key"])
        gap = 6 * 3600 if a["sev"] == "critical" else 24 * 3600
        if last is None or time.time() - last > gap:
            fresh.append(a)
            state[a["key"]] = time.time()
    active = {a["key"] for a in alerts}
    state = {k: v for k, v in state.items() if k in active or time.time() - v < 24 * 3600}
    json.dump(state, open(sp, "w"))
    if not fresh:
        return
    text = "\n".join(("[CRIT] " if a["sev"] == "critical" else "[warn] ") + a["msg"] for a in fresh)
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        try:
            urllib.request.urlopen(urllib.request.Request(
                "https://ntfy.sh/" + topic, text.encode(), {"Title": "DeFi monitor", "Priority": "high" if any(a["sev"] == "critical" for a in fresh) else "default"}), timeout=15)
        except Exception as e:  # noqa: BLE001
            print("ntfy failed:", e, file=sys.stderr)
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if tok and chat:
        try:
            http(f"https://api.telegram.org/bot{tok}/sendMessage", {"chat_id": chat, "text": text})
        except Exception as e:  # noqa: BLE001
            print("telegram failed:", e, file=sys.stderr)


# ----------------------------------------------------------------- render
def fp(x, d=2):
    return "-" if x is None else f"{x*100:.{d}f}%"


def fm(x):
    if x is None:
        return "-"
    return f"${x/1e6:.2f}M" if abs(x) >= 1e6 else f"${x/1e3:.0f}K" if abs(x) >= 1e3 else f"${x:.0f}"


def spark(vals, w=110, h=26):
    vals = [v for v in vals if v is not None]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) or 1.0
    pts = " ".join(f"{i*(w-2)/(len(vals)-1)+1:.1f},{h-2-(v-lo)/rng*(h-4):.1f}" for i, v in enumerate(vals))
    col = "var(--ok)" if vals[-1] >= vals[0] else "var(--crit)"
    return f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}"><polyline fill="none" stroke="{col}" stroke-width="1.5" points="{pts}"/></svg>'


def value_sections(hist, holds, series):
    """Top-of-page: value of each position now and N hours ago, plus deposit-adjusted returns."""
    def money(x):
        return "-" if x is None else f"${x:,.0f}"

    def delta(now, then):
        if now is None or then is None or then == 0:
            return ""
        d = now / then - 1
        c = "ok" if d >= 0 else "crit"
        return f'<br><span class="d {c}">{d:+.2%}</span>'
    hdr = "".join(f"<th>{'Now' if p == 0 else f'-{p}h' if p < 168 else '-7d'}</th>" for p in POINTS)
    body, tot = [], {p: 0.0 for p in POINTS}
    totn = {p: 0 for p in POINTS}
    day_start = (hist[-1][0] if hist else NOW) - timedelta(days=7)
    for h in holds:
        cells, vals7 = [], []
        for p in POINTS:
            s = _at(hist, hist[-1][0] - timedelta(hours=p)) if hist else None
            x = s[1].get(h["id"]) if s else None
            v = x["net"] if x else None
            if v is not None:
                tot[p] += v
                totn[p] += 1
            cells.append((p, v))
        now_v = h["net"]
        tds = "".join(f"<td>{money(v)}{'' if p == 0 else delta(now_v, v)}</td>" for p, v in cells)
        vals7 = [s[1][h["id"]]["net"] for s in hist if s[0] >= day_start and h["id"] in s[1]]
        body.append(f'<tr><td>{html.escape(h["protocol"])} {html.escape(h["chain"])}<br><span class="mut">{html.escape(str(h["sup"]))}/{html.escape(str(h["bor"] or "-"))}</span></td>{tds}<td>{spark(vals7)}</td></tr>')
    trow = "".join(
        f"<td><b>{money(tot[p]) if totn[p] else '-'}</b>{'' if p == 0 or not totn[p] or not totn[0] else delta(tot[0], tot[p])}</td>" for p in POINTS)
    age = (f'{(NOW - hist[-1][0]).total_seconds()/3600:.1f}h old') if hist else 'none'
    t1 = (f'<h2>Position value over time</h2><p class="mut">Net value at fund NAV (what you would get redeeming today, no haircut), from snapshots ({age}). Positions without a trusted NAV fall back to the market mark. Change shown vs now; '
          f'includes any deposits or withdrawals. A dash means no snapshot near that time.</p><table><tr><th>Position</th>{hdr}<th>7d</th></tr>{"".join(body)}'
          f'<tr><td><b>Total</b></td>{trow}<td></td></tr></table>')
    rrows, totals = returns_table(hist, holds)

    def rc(r):
        if not r:
            return '<td class="mut">-</td>'
        c = "ok" if r["roe"] >= 0 else "crit"
        return f'<td><span class="{c}">{r["roe"]*100:+.1f}%</span><br><span class="d mut">{r["pnl"]:+,.0f}</span></td>'
    rh = "".join(f"<th>{w}h</th>" if w < 168 else "<th>7d</th>" for w in WINDOWS)
    rb = "".join(f'<tr><td>{html.escape(h["protocol"])} {html.escape(h["chain"])}<br><span class="mut">{html.escape(str(h["sup"]))}/{html.escape(str(h["bor"] or "-"))}</span></td>'
                 + "".join(rc(c[w]) for w in WINDOWS) + "</tr>" for h, c in rrows)
    rt = "<td><b>Total</b></td>" + "".join(rc(totals[w]) for w in WINDOWS)
    t2 = (f'<h2>Returns, trailing windows (annualized, deposits excluded)</h2><p class="mut">Each cell: annualized return on equity over '
          f'the last N hours, and the $ gained or lost. Short windows are noisy (prices move between snapshots).</p>'
          f'<table><tr><th>Position</th>{rh}</tr>{rb}<tr>{rt}</tr></table>')
    return t1 + t2


def render(holds, obs, coins, readings, alerts, snap_ts, hist=None, series=None):
    e = html.escape
    vs = value_sections(hist or [], holds, series or [])
    rows = []
    for h in holds:
        o = obs.get(h["id"], {})
        hf = h.get("health")
        cls = "crit" if hf and hf < HF_CRIT else "warn" if hf and hf < HF_WARN else ""
        rows.append(
            f'<tr><td>{e(h["protocol"])} {e(h["chain"])}</td><td>{e(str(h["sup"]))}/{e(str(h["bor"] or "-"))}</td>'
            f'<td>{fm(h["net"])}</td><td class="{cls}">{hf if hf else "-"}</td><td>{fp(o.get("borrow_apy"))}</td>'
            f'<td>{fp(o.get("supply_apy"))}</td><td>{fp(o.get("utilization"), 1)}</td><td>{fm(o.get("liquidity_usd"))}</td>'
            f'<td>{fm(o.get("market_supply_usd"))}</td><td class="mut">{e(o.get("market", "grokbot / n.a."))}</td></tr>')
    crows = []
    for s, c in sorted(coins.items()):
        if c:
            crows.append(f'<tr><td>{e(s)}</td><td>${c["price"]:.4f}</td><td>{fm(c["mcap"])}</td>'
                         f'<td>{c["ch24"]:+.2f}%</td><td>{(c["ch7d"] if c["ch7d"] is not None else float("nan")):+.2f}%</td></tr>')
        else:
            crows.append(f'<tr><td>{e(s)}</td><td colspan=4 class="mut">not on CoinGecko</td></tr>')
    rrows = "".join(
        f'<tr><td>{e(k)}</td><td>{e(r.get("ts", ""))}</td><td class="mut">{e(json.dumps(r.get("values", {})))}</td></tr>'
        for k, r in sorted(readings.items())) or '<tr><td colspan=3 class="mut">No Grokbot readings yet</td></tr>'
    arows = "".join(f'<li class="{a["sev"]}">{e(a["msg"])}</li>' for a in alerts) or '<li class="ok">No active alerts</li>'
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DeFi Monitor</title><style>
:root{{--bg:#0b1220;--fg:#e6edf6;--mut:#8aa0b8;--line:#1f2b3d;--crit:#ff6b6b;--warn:#ffc857;--ok:#4cd7a1}}
@media (prefers-color-scheme: light){{:root{{--bg:#fff;--fg:#14202e;--mut:#5b6b7c;--line:#dde4ec}}}}
body{{background:var(--bg);color:var(--fg);font:14px -apple-system,Segoe UI,sans-serif;margin:0;padding:16px;max-width:1200px;margin:auto}}
h1{{font-size:20px}}h2{{font-size:15px;margin:22px 0 8px}}.mut{{color:var(--mut)}}
table{{border-collapse:collapse;width:100%;display:block;overflow-x:auto}}th,td{{padding:6px 10px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}}
ul{{padding-left:18px}}li.crit,.crit{{color:var(--crit)}}.ok{{color:var(--ok)}}.d{{font-size:11px}}li.warn{{color:var(--warn)}}li.ok{{color:var(--ok)}}td.crit{{color:var(--crit);font-weight:600}}td.warn{{color:var(--warn);font-weight:600}}
</style></head><body><h1>DeFi Monitor</h1>
<p class="mut">Updated {NOW.strftime("%Y-%m-%d %H:%M UTC")} · holdings from snapshot {e(snap_ts)}</p>
<h2>Alerts</h2><ul>{arows}</ul>
{vs}
<h2>Live rates and liquidity</h2><table><tr><th>Protocol</th><th>Pair</th><th>Net</th><th>Health</th><th>Borrow APY</th><th>Supply APY</th><th>Util</th><th>Liquidity</th><th>Market deposits</th><th>Source</th></tr>{"".join(rows)}</table>
<h2>Coins</h2><table><tr><th>Asset</th><th>Price</th><th>Market cap</th><th>24h</th><th>7d</th></tr>{"".join(crows)}</table>
<h2>Browser readings (Grokbot)</h2><table><tr><th>Key</th><th>Time</th><th>Values</th></tr>{rrows}</table>
</body></html>"""
    (ROOT / "docs" / "monitor.html").write_text(page)


# ================================================================= v2: yields + pages
import math

RET_WINDOWS = [6, 12, 18, 24, 72, 168, 336]       # hours, for realized borrow APR / net APY
VAL_POINTS = [0, 6, 12, 18, 24, 48, 72, 168, 336]  # hours ago, for value table


def _indices(hist, pid):
    """Flow-adjusted log indices for collateral growth and debt growth."""
    rows = [(t, x[pid]) for t, x in hist if pid in x]
    if len(rows) < 3:
        return None
    T, C, D = [rows[0][0]], [0.0], [0.0]
    ci = di = 0.0
    for (t0, x0), (t1, x1) in zip(rows, rows[1:]):
        fc = bool(x0["ca"]) and abs(x1["ca"] / x0["ca"] - 1) > 0.003
        fd = bool(x0["da"]) and abs(x1["da"] / x0["da"] - 1) > 0.003
        if x0["cp"] and x1["cp"]:
            ci += math.log(x1["cp"] / x0["cp"])
        if not fc and x0["ca"] and x1["ca"]:
            ci += math.log(x1["ca"] / x0["ca"])
        if not fd and x0["da"] and x1["da"]:
            di += math.log(x1["da"] / x0["da"])
        T.append(t1)
        C.append(ci)
        D.append(di)
    return T, C, D


def _slope_per_year(T, V):
    n = len(T)
    if n < 3:
        return None
    t0 = T[0]
    xs = [(t - t0).total_seconds() / 3600.0 for t in T]
    mx, my = sum(xs) / n, sum(V) / n
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return None
    return (sum((x - mx) * (y - my) for x, y in zip(xs, V)) / den) * 8760.0


def _apy(lograte):
    return None if lograte is None else math.exp(lograte) - 1


def load_manual():
    """outputs/monitor/yields_manual.json: {"syrupUSDT": {"apy": 4.8, "asof": "2026-11-28"}} typed by hand
    from the fund page; used until a fresh Grokbot reading exists."""
    pth = MON / "yields_manual.json"
    try:
        return json.load(open(pth))
    except Exception:  # noqa: BLE001
        return {}


def compute_yields(hist, holds, obs, readings):
    out = {}
    for h in holds:
        pid = h["id"]
        idx = _indices(hist, pid)
        net, sup = h.get("net") or 0, h.get("sup_usd") or 0
        L = (sup / net) if net > 0 and h.get("bor") else 1.0
        r = {"L": L, "cy": None, "cy_src": None, "by_live": (obs.get(pid) or {}).get("borrow_apy"), "by_win": {}, "roe_win": {}}
        if idx:
            T, C, D = idx
            end = T[-1]
            # collateral yield: regression over the last 14d (needs >= 2d of data)
            sel = [i for i, t in enumerate(T) if (end - t).total_seconds() <= 14 * 86400]
            if sel and (T[sel[-1]] - T[sel[0]]).total_seconds() >= 2 * 86400:
                sl = _slope_per_year([T[i] for i in sel], [C[i] for i in sel])
                pass  # price-trend yield removed: only sourced numbers are shown
            # realized borrow APR per window (debt amount accrual, exact)
            for w in RET_WINDOWS:
                tgt = end - timedelta(hours=w)
                j = min(range(len(T)), key=lambda k: abs((T[k] - tgt).total_seconds()))
                span = (end - T[j]).total_seconds() / 3600.0
                if h.get("bor") and span >= w * 0.7 and abs((T[j] - tgt).total_seconds()) <= max(1.5, 0.25 * w) * 3600:
                    r["by_win"][w] = _apy((D[-1] - D[j]) / span * 8760.0)
        # Grokbot / fund-page yield overrides the implied one when fresh
        rd = readings.get("yield:" + str(h.get("sup"))) or readings.get("pendle:" + str(h.get("sup")))
        if rd:
            _v = rd.get("values") or {}
            a = f(_v.get("apy")) if f(_v.get("apy")) is not None else f(_v.get("implied_apy"))
            try:
                age = (NOW - datetime.fromisoformat(rd["ts"].replace("Z", "+00:00"))).total_seconds() / 3600
            except Exception:  # noqa: BLE001
                age = 99
            if a is not None and age <= READING_STALE_H:
                r["cy"], r["cy_src"] = a / 100.0, "fund page"
        man = load_manual().get(str(h.get("sup")))
        if man and r["cy_src"] != "fund page":
            r["cy"], r["cy_src"] = f(man.get("apy")) / 100.0, "manual " + str(man.get("asof", ""))
        cy = r["cy"]
        by_now = r["by_live"] if r["by_live"] is not None else (r["by_win"].get(24) or r["by_win"].get(6))
        r["by_now"] = by_now if h.get("bor") else 0.0
        if cy is not None and r["by_now"] is not None:
            r["roe_now"] = L * cy - (L - 1) * r["by_now"]
            r["spread"] = cy - r["by_now"] if h.get("bor") else cy
        else:
            r["roe_now"] = r["spread"] = None
        for w, byw in r["by_win"].items():
            r["roe_win"][w] = (L * cy - (L - 1) * byw) if (cy is not None and byw is not None) else None
        out[pid] = r
    return out


# ---- html helpers
CSS = """
:root{--bg:#0a0f1a;--card:#111a2b;--fg:#e8eef7;--mut:#8da0b8;--line:#1e2b42;--up:#34d399;--dn:#f87171;--warn:#fbbf24;--acc:#60a5fa}
@media (prefers-color-scheme: light){:root{--bg:#f4f6fa;--card:#fff;--fg:#14202e;--mut:#5d6e82;--line:#dfe5ee;--up:#059669;--dn:#dc2626;--warn:#b45309;--acc:#2563eb}}
*{box-sizing:border-box}body{background:var(--bg);color:var(--fg);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;margin:0}
.wrap{max-width:1180px;margin:auto;padding:0 16px 40px}
nav{position:sticky;top:0;background:var(--bg);border-bottom:1px solid var(--line);z-index:5;margin-bottom:18px}
nav .wrap{display:flex;gap:6px;align-items:center;padding-top:10px;padding-bottom:10px;overflow-x:auto}
nav b{margin-right:12px;white-space:nowrap}nav a{color:var(--mut);text-decoration:none;padding:6px 12px;border-radius:8px;white-space:nowrap}
nav a.on{background:var(--card);color:var(--fg);border:1px solid var(--line)}
h1{font-size:22px;margin:4px 0 2px}h2{font-size:15px;margin:26px 0 10px}.sub{color:var(--mut);margin:0 0 16px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.tile,.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px}
.tile .k{color:var(--mut);font-size:12px}.tile .v{font-size:22px;font-weight:650;margin-top:2px;font-variant-numeric:tabular-nums}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.tblw{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:12px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}details{margin:10px 0}summary{cursor:pointer;padding:8px 2px}
th{color:var(--mut);font-weight:500;font-size:12px;text-align:right;padding:9px 12px;border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:9px 12px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
tr:last-child td{border-bottom:0}th:first-child,td:first-child{text-align:left;position:sticky;left:0;background:var(--card)}
.mut{color:var(--mut)}.up{color:var(--up)}.dn{color:var(--dn)}.warn{color:var(--warn)}.s{font-size:11px}
.chip{display:inline-block;padding:2px 8px;border-radius:99px;font-size:12px;border:1px solid var(--line)}
.chip.crit{color:var(--dn);border-color:var(--dn)}.chip.warn{color:var(--warn);border-color:var(--warn)}
.alerts{list-style:none;padding:0;margin:0;display:grid;gap:6px}.alerts li{padding:9px 12px;border-radius:10px;background:var(--card);border:1px solid var(--line)}
.alerts li.crit{border-left:3px solid var(--dn)}.alerts li.warn{border-left:3px solid var(--warn)}.alerts li.ok{border-left:3px solid var(--up)}
.note{color:var(--mut);font-size:12px;margin:8px 2px}
"""
PAGES = [("index.html", "Main page"), ("monitor.html", "All positions"), ("ledger.html", "Ledger"), ("details.html", "Details"), ("value.html", "Value over time"), ("returns.html", "Returns"), ("collateral.html", "Collateral"), ("snapshots.html", "Snapshots"), ("markets.html", "Markets"), ("reconcile.html", "Reconcile"), ("alerts.html", "Alerts")]


def _page(fname, title, body, snap_ts, age_h):
    e = html.escape
    nav = "".join(f'<a class="{"on" if f_ == fname else ""}" href="{f_}">{t}</a>' for f_, t in PAGES)
    stale = f' · <span class="warn">snapshot {age_h:.1f}h old</span>' if age_h and age_h > 1.5 else ""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(title)} · DeFi Monitor</title><style>{CSS}</style></head><body><nav><div class="wrap"><b>DeFi Monitor</b>{nav}</div></nav>'
            f'<div class="wrap"><h1>{e(title)}</h1><p class="sub">Updated {NOW.strftime("%Y-%m-%d %H:%M UTC")} · holdings from snapshot {e(snap_ts)}{stale}</p>{body}</div></body></html>')


def _usd(x):
    return "-" if x is None else (f"-${abs(x):,.0f}" if x < 0 else f"${x:,.0f}")


def _pc(x, d=1, sign=True):
    if x is None:
        return '<span class="mut">-</span>'
    c = "up" if x >= 0 else "dn"
    return f'<span class="{c}">{x*100:{"+" if sign else ""}.{d}f}%</span>'


def _chart(series_pts, w=300, h=70, label=True):
    """series_pts: [(datetime, value)] -> inline SVG area/line chart with min/max labels."""
    pts = [(t, v) for t, v in series_pts if v is not None]
    if len(pts) < 2:
        return '<div class="mut s">not enough history</div>'
    t0, t1 = pts[0][0], pts[-1][0]
    span = max((t1 - t0).total_seconds(), 1)
    lo, hi = min(v for _, v in pts), max(v for _, v in pts)
    rng = (hi - lo) or max(abs(hi) * 0.001, 1.0)
    X = lambda t: 2 + (t - t0).total_seconds() / span * (w - 4)
    Y = lambda v: h - 4 - (v - lo) / rng * (h - 10)
    line = " ".join(f"{X(t):.1f},{Y(v):.1f}" for t, v in pts)
    col = "var(--up)" if pts[-1][1] >= pts[0][1] else "var(--dn)"
    area = f"{X(pts[0][0]):.1f},{h-2} {line} {X(pts[-1][0]):.1f},{h-2}"
    lab = (f'<text x="3" y="10" font-size="10" fill="var(--mut)">{_usd(hi)}</text>'
           f'<text x="3" y="{h-5}" font-size="10" fill="var(--mut)">{_usd(lo)}</text>') if label else ""
    return (f'<svg width="100%" viewBox="0 0 {w} {h}" preserveAspectRatio="none" style="display:block">'
            f'<polygon points="{area}" fill="{col}" opacity=".12"/><polyline points="{line}" fill="none" stroke="{col}" stroke-width="1.6" vector-effect="non-scaling-stroke"/>{lab}</svg>')


def _val_at(hist, pid, hrs):
    if not hist:
        return None
    s = _at(hist, hist[-1][0] - timedelta(hours=hrs))
    x = s[1].get(pid) if s else None
    return x["net"] if x else None


def write_pages(holds, obs, coins, readings, alerts, snap_ts, hist, series, dual=None, mx='', holds_all=None, div=None):
    dual = dual or {}
    holds_all = holds_all or holds
    e = html.escape
    docs = ROOT / "docs"
    age_h = (NOW - hist[-1][0]).total_seconds() / 3600.0 if hist else None
    Y = compute_yields(hist, holds, obs, readings)
    ids = [h["id"] for h in holds_all]

    # ---- totals over time
    def tot_at(hrs):
        vals = [_val_at(hist, i, hrs) for i in ids]
        pres = [v for v in vals if v is not None]
        return sum(pres) if pres else None
    tot_now = sum(h["net"] or 0 for h in holds)
    tot_series = [(t, sum(m[i]["net"] for i in ids if i in m)) for t, m in hist if any(i in m for i in ids)]
    def d(hrs):
        # change in the reported grand total (Rabby EVM incl. idle wallet tokens + Solana), so money parked in the
        # wallet or mid-transfer between positions is not shown as a gain or a loss
        t0 = hist[-1][0] if hist else NOW
        a_, b_ = reported_at(t0), reported_at(t0 - timedelta(hours=hrs))
        if a_ and b_:
            return a_ / b_ - 1
        return None
    wsum = sum((h["net"] or 0) for h in holds if Y[h["id"]]["roe_now"] is not None)
    w_roe = (sum((h["net"] or 0) * Y[h["id"]]["roe_now"] for h in holds if Y[h["id"]]["roe_now"] is not None) / wsum) if wsum else None
    ncrit = sum(1 for a in alerts if a["sev"] == "critical")
    nwarn = sum(1 for a in alerts if a["sev"] == "warn")
    tiles = (f'<div class="tiles">'
             f'<div class="tile"><div class="k">Total net value (positions at issuer NAV + idle wallet)</div><div class="v">{_usd(tot_now)}</div></div>'
             f'<div class="tile"><div class="k">Rabby total (what its app shows, plus Solana)</div><div class="v">{_usd(reported_at(hist[-1][0]) if hist else None)}</div></div>'
             + _chg_tile("24h", 1, d(24), hist) + _chg_tile("7d", 7, d(168), hist) +
             f'<div class="tile"><div class="k">Net APY now (weighted)</div><div class="v">{_pc(w_roe, 1)}</div></div>'
             f'<div class="tile"><div class="k">Alerts</div><div class="v"><span class="dn">{ncrit}</span> <span class="mut">/</span> <span class="warn">{nwarn}</span></div></div></div>')
    arows = "".join(f'<li class="{a["sev"]}">{e(a["msg"])}</li>' for a in alerts) or '<li class="ok">No active alerts</li>'

    # ---- Overview
    rows = []
    for h in holds:
        y, o = Y[h["id"]], obs.get(h["id"], {})
        hf = h.get("health")
        hc = "dn" if hf and hf < HF_CRIT else "warn" if hf and hf < HF_WARN else ""
        d24 = (h["net"] / _val_at(hist, h["id"], 24) - 1) if _val_at(hist, h["id"], 24) else None
        rows.append(f'<tr><td>{e(h["protocol"])} {e(h["chain"])}<div class="mut s">{e(str(h["sup"]))} / {e(str(h["bor"] or "-"))}</div></td>'
                    f'<td>{_usd(h["net"])}</td><td>{_pc(d24, 2)}</td><td class="{hc}">{hf if hf else "-"}</td><td>{y["L"]:.1f}x</td>'
                    f'<td>{_pc(y["roe_now"], 1)}</td><td>{fp(o.get("borrow_apy"))}</td><td>{fp(o.get("utilization"), 0)}</td></tr>')
    drows, dsum = [], 0.0
    for h in holds:
        d = (div or {}).get(h["id"]) or {}
        gap, diff = d.get("gap"), d.get("diff")
        if diff is not None:
            dsum += diff
        cls = "dn" if gap is not None and abs(gap) > 0.02 else "warn" if gap is not None and abs(gap) > 0.005 else ""
        drows.append("<tr><td>%s %s<div class=\"mut s\">%s</div></td><td>%s</td><td>%s</td><td class=\"%s\">%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            html.escape(h["protocol"]), html.escape(h["chain"]), html.escape(str(h["sup"])),
            "-" if d.get("nav_px") is None else "%.4f" % d["nav_px"], "-" if d.get("rabby_px") is None else "%.4f" % d["rabby_px"],
            cls, "no NAV source yet" if gap is None else "%+.2f%%" % (gap * 100), _usd(d.get("net_nav")), _usd(d.get("net_rabby")), "-" if diff is None else "{:+,.0f}".format(diff)))
    dv = ('<h2>Rabby vs NAV (how far Rabby\'s numbers are from the issuer value)</h2><div class="tblw"><table><tr><th>Position</th><th>NAV price</th><th>Rabby price</th><th>Rabby vs NAV</th><th>Net at NAV</th><th>Net at Rabby</th><th>Rabby overstates by</th></tr>'
          + "".join(drows) + '<tr><td><b>Total</b></td><td></td><td></td><td></td><td></td><td></td><td><b>' + "{:+,.0f}".format(dsum) + '</b></td></tr></table></div>'
          + '<p class="note">We value positions at NAV (what the issuer or protocol would redeem). Rabby\'s own price is tracked next to it on every run and logged; a gap over 0.5% warns and over 2% is critical.</p>')
    ov = tiles + page_table(holds, readings, dual, Y) + mx + dv
    (docs / "details.html").write_text(_page("details.html", "Details", ov, snap_ts, age_h))
    reconcile_page(holds, hist, snap_ts, age_h)
    dashboard_page(holds, hist, readings, coins, tiles, snap_ts, age_h)
    (docs / "alerts.html").write_text(_page("alerts.html", "Alerts", tiles + f'<h2>Alerts</h2><ul class="alerts">{arows}</ul>', snap_ts, age_h))

    # ---- Value over time
    cards = []
    for h in holds_all:
        pts = [(t, m[h["id"]]["net"]) for t, m in hist if h["id"] in m]
        cards.append(f'<div class="card"><div style="display:flex;justify-content:space-between"><b>{e(h["protocol"])} {e(h["chain"])}</b><b>{_usd(h["net"])}</b></div>'
                     f'<div class="mut s" style="margin-bottom:6px">{e(str(h["sup"]))} / {e(str(h["bor"] or "-"))} · 14d {_pc((h["net"]/pts[0][1]-1) if pts and pts[0][1] else None, 2)}</div>{_chart(pts, h=64)}</div>')
    hdr = "".join(f"<th>{'Now' if p == 0 else (str(p)+'h ago' if p < 168 else ('7d ago' if p == 168 else '14d ago'))}</th>" for p in VAL_POINTS)
    vrows = []
    for h in holds_all:
        cells = []
        for p in VAL_POINTS:
            v = _val_at(hist, h["id"], p) if p else h["net"]
            chg = "" if p == 0 or not v else f'<div class="s">{_pc(h["net"] / v - 1, 2)}</div>'
            cells.append(f"<td>{_usd(v)}{chg}</td>")
        vrows.append(f'<tr><td>{e(h["protocol"])} {e(h["chain"])}<div class="mut s">{e(str(h["sup"]))} / {e(str(h["bor"] or "-"))}</div></td>{"".join(cells)}</tr>')
    tcells = []
    for p in VAL_POINTS:
        tv = tot_now if p == 0 else tot_at(p)
        chg = "" if p == 0 or not tv else '<div class="s">' + _pc(tot_now / tv - 1, 2) + "</div>"
        tcells.append(f"<td><b>{_usd(tv)}</b>{chg}</td>")
    trow = "".join(tcells)
    val = (f'<div class="card"><b>Total net value, 14 days</b>{_chart(tot_series, w=1000, h=130)}</div>'
           f'<h2>Each position</h2><div class="grid">{"".join(cards)}</div>'
           f'<h2>Value at each point in time</h2><div class="tblw"><table><tr><th>Position</th>{hdr}</tr>{"".join(vrows)}<tr><td><b>Total</b></td>{trow}</tr></table></div>'
           f'<p class="note">Net value = collateral minus debt, from portfolio snapshots. Percent is the change from that time to now and includes deposits or withdrawals. A dash means no snapshot near that time.</p>')
    (docs / "value.html").write_text(_page("value.html", "Value over time", val, snap_ts, age_h))

    # ---- Returns
    wh = "".join(f"<th>{w}h</th>" if w < 72 else f"<th>{w//24}d</th>" for w in RET_WINDOWS)
    rrows = []
    for h in holds:
        y = Y[h["id"]]
        src = f'<div class="mut s">{y["cy_src"] or "no collateral yield yet"}</div>'
        dash = '<span class="mut">-</span>'
        bw = "".join("<td>" + (_pc(y["by_win"].get(w), 1, False) if h.get("bor") else dash) + "</td>" for w in RET_WINDOWS)
        nw = "".join(f"<td>{_pc(y['roe_win'].get(w), 1)}</td>" for w in RET_WINDOWS)
        rrows.append((h, y, src, bw, nw))
    def two(a, b, d=2):
        fa = '<span class="mut">n/a</span>' if a is None else f"{a*100:.{d}f}%"
        fb = '<span class="mut">n/a</span>' if b is None else f"{b*100:.{d}f}%"
        gap = ""
        if a is not None and b is not None and abs(a - b) > 0.005:
            gap = ' <span class="warn" title="sources differ by more than 0.5 points">!</span>'
        return f'<div>{fa}</div><div class="s mut">yz {fb}{gap}</div>'
    top = ""
    for h, y, src, bw, nw in rrows:
        dd = dual.get(h["id"], {})
        srcl = f'<div class="s mut">{e(str(dd.get("ours_sup_src") or "no fund-page yield yet"))}</div>'
        redeem = dd.get("redeem_net")
        mark = dd.get("mark_net")
        rv = (('<span class="warn">NAV conflict</span><div class="s mut">' + dd["nav_conflict"] + "</div>") if dd.get("nav_conflict") else "-" if redeem is None else _usd(redeem) + '<div class="s">' + _pc((redeem / mark - 1) if mark else None, 2) + " vs mark</div>")
        top += (f'<tr><td>{e(h["protocol"])} {e(h["chain"])}<div class="mut s">{e(str(h["sup"]))} / {e(str(h["bor"] or "-"))}</div></td>'
                f'<td>{y["L"]:.2f}x</td><td>{two(dd.get("ours_sup"), dd.get("yz_sup"))}{srcl}</td>'
                f'<td>{two(dd.get("ours_bor"), dd.get("yz_bor")) if h.get("bor") else "-"}</td>'
                f'<td><b>{two(dd.get("ours_net"), dd.get("yz_net"), 1)}</b></td><td>{rv}</td></tr>')
    t_borrow = "".join(f'<tr><td>{e(h["protocol"])} {e(h["chain"])}<div class="mut s">{e(str(h["sup"]))} / {e(str(h["bor"] or "-"))}</div></td>{bw}</tr>' for h, y, src, bw, nw in rrows if h.get("bor"))
    t_net = "".join(f'<tr><td>{e(h["protocol"])} {e(h["chain"])}<div class="mut s">{e(str(h["sup"]))} / {e(str(h["bor"] or "-"))}</div></td>{nw}</tr>' for h, y, src, bw, nw in rrows)
    ret = (f'<h2>Net APY now</h2><div class="tblw"><table><tr><th>Position</th><th>Leverage</th><th>Supply APY (ours / yieldz)</th><th>Borrow APY (ours / yieldz)</th><th>Net APY (ours / yieldz)</th><th>Redeem value (fund NAV)</th></tr>{top}</table></div>'
           f'<p class="note">Net APY = leverage × collateral yield − (leverage − 1) × borrow APY. "Ours" supply APY comes only from a fund page or a value you entered (n/a until then). "yz" is the yieldz.io number, including incentives (rewards) it reports. A ! marks a gap over 0.5 points. Redeem value uses the issuer exchange rate (NAV) with no haircut; where no NAV is known it shows a dash.</p>'
           f'<h2>Realized borrow APR, trailing</h2><div class="tblw"><table><tr><th>Position</th>{wh}</tr>{t_borrow}</table></div>'
           f'<p class="note">Measured from how fast your debt amount grew over each window (exact, no price noise). Deposits and repayments are excluded.</p>'
           f'<h2>Net APY at each window</h2><div class="tblw"><table><tr><th>Position</th>{wh}</tr>{t_net}</table></div>'
           f'<p class="note">Same formula using that window\'s realized borrow APR and the current collateral yield and leverage.</p>')
    (docs / "returns.html").write_text(_page("returns.html", "Returns", ret, snap_ts, age_h))

    # ---- Markets
    mrows = []
    for h in holds:
        o = obs.get(h["id"], {})
        mrows.append(f'<tr><td>{e(h["protocol"])} {e(h["chain"])}<div class="mut s">{e(str(h["sup"]))} / {e(str(h["bor"] or "-"))}</div></td>'
                     f'<td>{fp(o.get("borrow_apy"))}</td><td>{fp(o.get("supply_apy"))}</td><td>{fp(o.get("utilization"), 1)}</td>'
                     f'<td>{fm(o.get("liquidity_usd"))}</td><td>{fm(o.get("market_supply_usd"))}</td><td class="mut">{e(o.get("market", "-"))}</td></tr>')
    crows = []
    for sy, c in sorted(coins.items()):
        if c:
            crows.append(f'<tr><td>{e(sy)}</td><td>${c["price"]:.4f}</td><td>{fm(c["mcap"])}</td><td>{_pc((c["ch24"] or 0)/100, 2)}</td><td>{_pc((c["ch7d"] or 0)/100, 2)}</td></tr>')
        else:
            crows.append(f'<tr><td>{e(sy)}</td><td colspan="4" class="mut">not on CoinGecko</td></tr>')
    rd = "".join(f'<tr><td>{e(k)}</td><td>{e(r.get("ts", ""))}</td><td class="mut" style="white-space:normal;text-align:left">{e(json.dumps(r.get("values", {})))}</td></tr>'
                 for k, r in sorted(readings.items())) or '<tr><td colspan="3" class="mut">No Grokbot readings yet</td></tr>'
    srows = []
    for sy in sorted(STABLE_DEBT):
        c = coins.get(sy)
        if not c:
            continue
        par = c["price"] >= 0.9975
        srows.append("<tr><td>%s</td><td>$%.4f</td><td>%s</td></tr>" % (e(sy), c["price"],
                     '<span class="up">valued at $1.00</span>' if par else '<span class="dn">valued at market $%.4f (below 0.9975)</span>' % c["price"]))
    stab = ('<h2>Stablecoin check (debt tokens, live)</h2><div class="tblw"><table><tr><th>Token</th><th>Market price</th><th>How debt is valued</th></tr>'
            + "".join(srows) + "</table></div><p class=\"note\">Rule: at or above $0.9975 counts as $1.00; below that, the market price (CoinGecko).</p>")
    mk = (f'<h2>Lending markets</h2><div class="tblw"><table><tr><th>Position</th><th>Borrow APY</th><th>Supply APY</th><th>Utilization</th><th>Available liquidity</th><th>Market deposits</th><th>Market</th></tr>{"".join(mrows)}</table></div>'
          f'<h2>Coins</h2><div class="tblw"><table><tr><th>Asset</th><th>Price</th><th>Market cap</th><th>24h</th><th>7d</th></tr>{"".join(crows)}</table></div>'
          + stab + f'<h2>Grokbot readings</h2><div class="tblw"><table><tr><th>Key</th><th>Time</th><th>Values</th></tr>{rd}</table></div>')
    (docs / "markets.html").write_text(_page("markets.html", "Markets", mk, snap_ts, age_h))
    return Y


# ================================================================= yieldz source (independent of ours)
YZ = "https://yieldz.io/api"
YZ_PROTO = {"Aave V3": "aave_v3", "Morpho": "morpho", "Fluid": "fluid", "Euler": "euler",
            "Curve LlamaLend": "llamalend", "Kamino": "kamino"}


MATCH_ISSUES = []   # [(position id, message)] filled while matching data sources to our exact pools


def _our_market(c, h):
    """The market that is our pool (by controller / vault / market id), never just the biggest with the same tokens.
    Only if our pool id is unknown and there is a single candidate do we fall back to it."""
    pid = (h.get("poolId") or "").lower()
    if pid:
        for m in c:
            pd = m.get("protocol_data") or {}
            keys = {str(m.get("id") or "").lower()} | {str(pd.get(k) or "").lower() for k in ("controller", "vault", "llamma", "market_id", "vault_address")}
            if pid in keys:
                return m
        return None if len(c) > 1 else c[0]
    return c[0] if len(c) == 1 else max(c, key=lambda x: x.get("total_borrow_usd") or 0)


def fetch_yieldz(holds):
    """Per position: yieldz borrow/supply APY, collateral intrinsic APY (+rewards) and the issuer exchange rate (NAV)."""
    out = {}
    try:
        mk = http(YZ + "/markets", timeout=90)["data"]
    except Exception as e:  # noqa: BLE001
        print("yieldz markets failed:", e, file=sys.stderr)
        return out

    dep = {}
    for m in mk:
        a = m.get("collateral_asset") or (m.get("loan_asset") if m["protocol"] == "aave_v3" else None)
        if a:
            dep[a["symbol"]] = dep.get(a["symbol"], 0.0) + (m.get("total_supply_usd") or 0.0)
    out["__dep__"] = dep

    def asset_addr(sym, chain):
        for m in mk:
            if m["chain_name"] != chain:
                continue
            for k in ("collateral_asset", "loan_asset"):
                a = m.get(k)
                if a and a["symbol"] == sym:
                    return a["address"]
        return None

    for h in holds:
        proto = YZ_PROTO.get(h["protocol"])
        if not proto or not h["sup"]:
            continue
        ch = h["chain"]
        o = {}
        if proto == "aave_v3":
            bm = [m for m in mk if m["protocol"] == proto and m["chain_name"] == ch and (m["loan_asset"] or {}).get("symbol") == h["bor"]]
            if bm:
                o["market_id"], o["chain_id"], o["proto"] = str(bm[0]["id"]), bm[0]["chain_id"], proto
                o["borrow_apy"] = bm[0]["borrow_apy"] / 100.0
                o["borrow_reward"] = sum((r_.get("borrow_apr") or 0.0) for r_ in (bm[0].get("rewards") or []))
                o["util"] = bm[0]["utilization"]
                o["liquidity_usd"] = bm[0]["liquidity_usd"]
            sup_addr = asset_addr(h["sup"], ch)
        else:
            c = [m for m in mk if m["protocol"] == proto and m["chain_name"] == ch
                 and (m.get("collateral_asset") or {}).get("symbol") == h["sup"] and (m.get("loan_asset") or {}).get("symbol") == h["bor"]]
            if not c:
                continue
            m = _our_market(c, h)
            if m is None:
                MATCH_ISSUES.append((h["id"], "yieldz has %d %s/%s markets on %s but none is our pool %s; borrow rate not taken from yieldz" % (
                    len(c), h["sup"], h["bor"], ch, (h.get("poolId") or "?")[:10])))
                continue
            o["borrow_apy"] = m["borrow_apy"] / 100.0
            o["borrow_reward"] = sum((r_.get("borrow_apr") or 0.0) for r_ in (m.get("rewards") or []))
            o["market_supply_apy"] = m["supply_apy"] / 100.0
            o["util"] = m["utilization"]
            o["liquidity_usd"] = m["liquidity_usd"]
            o["market_id"], o["chain_id"], o["proto"] = str(m["id"]), m["chain_id"], proto
            o["oracle"] = m.get("oracle_address")
            o["col_dec"], o["loan_dec"] = m["collateral_asset"]["decimals"], m["loan_asset"]["decimals"]
            sup_addr = m["collateral_asset"]["address"]
            ci = (m.get("protocol_data") or {}).get("collateral_intrinsic_apy_percent")
            if ci is not None:
                o["supply_apy"] = ci / 100.0
        if sup_addr:
            o["supply_addr"] = sup_addr
            try:
                q = "asset_address=%s&asset_symbol=%s" % (sup_addr, urllib.request.quote(h["sup"]))
                pts = http(YZ + "/intrinsic-apy/intraday?" + q)["data"]
                if pts:
                    last = pts[-1]
                    o["supply_apy"] = last["intrinsic_apy"] / 100.0
                    o["supply_reward_apy"] = (last.get("reward_apy") or 0) / 100.0
                    o["exchange_rate"] = last.get("exchange_rate")
                if h["sup"] in ONCHAIN_NAV:
                    _oc = onchain_nav_series(h["sup"])
                    if _oc:
                        o["exchange_rate"] = _oc[-1][1]
            except Exception as e:  # noqa: BLE001
                print("yieldz intrinsic failed", h["sup"], e, file=sys.stderr)
        out[h["id"]] = o
    return out


def net_apy(L, sup, bor):
    if sup is None or bor is None:
        return None
    return L * sup - (L - 1) * bor


def build_dual(holds, obs, yz, Y, hist):
    """Returns {id: {...ours/yieldz supply, borrow, net; redeem value}} and the log rows."""
    last = hist[-1][1] if hist else {}
    dual = {}
    for h in holds:
        pid = h["id"]
        y, z, o = Y.get(pid, {}), yz.get(pid, {}), obs.get(pid, {})
        L = y.get("L", 1.0)
        has_debt = bool(h.get("bor"))
        ours_sup = y.get("cy")                       # fund page / manual only (never guessed)
        ours_bor = o.get("borrow_apy") if has_debt else 0.0
        yz_sup = z.get("supply_apy")
        if yz_sup is not None:
            yz_sup = yz_sup + (z.get("supply_reward_apy") or 0.0)           # collateral incentives
        yz_bor = ((z.get("borrow_apy") - (z.get("borrow_reward") or 0.0)) if (has_debt and z.get("borrow_apy") is not None) else (0.0 if not has_debt else None))  # borrow incentives reduce cost
        xr = z.get("exchange_rate")
        x = last.get(pid) or {}
        ca = x.get("ca") or 0.0
        mark_net = h["net"] or 0.0
        redeem_net = None
        conflict = False
        mark_px = ((h.get("sup_usd") or 0) / ca) if ca else None
        if xr and ca and mark_px and h["sup"] not in ONCHAIN_NAV and abs(xr / mark_px - 1) > 0.03:
            conflict = True  # issuer rate and market mark disagree by >3%: do not trust either silently
        elif xr and ca:
            redeem_net = ca * xr - (h["bor_usd"] or 0.0)  # underlying ~ $1 stable
        dual[pid] = {
            "L": L, "ours_sup": ours_sup, "ours_sup_src": y.get("cy_src"), "ours_bor": ours_bor,
            "ours_net": net_apy(L, ours_sup, ours_bor), "yz_sup": yz_sup, "yz_bor": yz_bor, "yz_net": net_apy(L, yz_sup, yz_bor),
            "yz_sup_reward": z.get("supply_reward_apy"), "exchange_rate": xr, "mark_net": mark_net, "redeem_net": redeem_net,
            "nav_conflict": (f"yz NAV {xr:.4f} vs mark {mark_px:.4f}" if conflict else None),
        }
    return dual


def write_logs(holds, dual, obs, yz, div=None):
    div = div or {}
    """Permanent append-only logs, one file per month per source. Never trimmed."""
    d = MON / "log"
    d.mkdir(parents=True, exist_ok=True)
    ym = NOW.strftime("%Y-%m")
    ts = NOW.isoformat(timespec="seconds")

    def rnd(v):
        return round(v, 6) if isinstance(v, float) else v
    ours, yzr = {}, {}
    for h in holds:
        pid = h["id"]
        dd = dual[pid]
        ours[pid] = {k: rnd(v) for k, v in {"supply_apy": dd["ours_sup"], "supply_src": dd["ours_sup_src"], "borrow_apy": dd["ours_bor"],
                                             "net_apy": dd["ours_net"], "leverage": dd["L"], "mark_net_usd": dd["mark_net"],
                                             "redeem_net_usd": dd["redeem_net"], "health": h.get("health"),
                                             "nav_px": (div.get(pid) or {}).get("nav_px"), "rabby_px": (div.get(pid) or {}).get("rabby_px"),
                                             "rabby_vs_nav": (div.get(pid) or {}).get("gap"), "rabby_net_usd": (div.get(pid) or {}).get("net_rabby"),
                                             "util": (obs.get(pid) or {}).get("utilization")}.items() if v is not None}
        z = yz.get(pid) or {}
        yzr[pid] = {k: rnd(v) for k, v in {"supply_apy": dd["yz_sup"], "supply_reward_apy": dd["yz_sup_reward"], "borrow_apy": dd["yz_bor"],
                                           "net_apy": dd["yz_net"], "leverage": dd["L"], "exchange_rate": dd["exchange_rate"],
                                           "util": z.get("util"), "liquidity_usd": z.get("liquidity_usd")}.items() if v is not None}
    for name, rows in (("ours", ours), ("yieldz", yzr)):
        with open(d / f"{name}-{ym}.jsonl", "a") as fh:
            fh.write(json.dumps({"ts": ts, "positions": rows}, separators=(",", ":")) + "\n")


COL_PRICE_24H, COL_MCAP_6H, COL_MCAP_24H, COL_DEP_6H, COL_DEP_24H, NAV_GAP = -0.02, -0.04, -0.08, -0.05, -0.10, 0.02


def _ago(series, hrs):
    return nearest_before(series, hrs)


def collateral_alerts(holds, coins, yz, series):
    al = []
    dep = yz.get("__dep__") or {}
    for sym in sorted({h["sup"] for h in holds if h["sup"]}):
        c = coins.get(sym)
        if c and c.get("ch24") is not None and c["ch24"] / 100 <= COL_PRICE_24H:
            al.append({"sev": "critical", "key": "colpx:" + sym, "msg": f"{sym}: price {c['ch24']:+.1f}% in 24h (collateral) - consider leaving"})
        for hrs, thr in ((6, COL_MCAP_6H), (24, COL_MCAP_24H)):
            pr = _ago(series, hrs)
            pm = (((pr or {}).get("coins") or {}).get(sym) or {}).get("mcap")
            if c and c.get("mcap") and pm:
                chg = c["mcap"] / pm - 1
                if chg <= thr:
                    al.append({"sev": "critical", "key": f"colmc{hrs}:{sym}", "msg": f"{sym}: market cap {chg:+.1%} in {hrs}h (falling)"})
                elif chg >= -thr:
                    al.append({"sev": "warn", "key": f"colmcup{hrs}:{sym}", "msg": f"{sym}: market cap {chg:+.1%} in {hrs}h (big jump)"})
        for hrs, thr in ((6, COL_DEP_6H), (24, COL_DEP_24H)):
            pr = _ago(series, hrs)
            pd_ = ((pr or {}).get("dep") or {}).get(sym)
            if dep.get(sym) and pd_ and pd_ > 100000 and dep[sym] / pd_ - 1 <= thr:
                al.append({"sev": "critical", "key": f"coldep{hrs}:{sym}", "msg": f"{sym}: deposits across lending markets {dep[sym]/pd_-1:+.1%} in {hrs}h - money leaving"})
    # market price vs NAV. Sticky: once on, it stays on until the gap is measured below 75% of the trigger, so a quote
    # that comes and goes does not make the alert flap. A quote that has not moved for hours is a thin/stale quote: warn only.
    gp = MON / "nav_gap.json"
    try:
        gs = json.load(open(gp))
    except Exception:  # noqa: BLE001
        gs = {}
    now_ts = time.time()
    xrs = {}
    for h in holds:
        xr = (yz.get(h["id"]) or {}).get("exchange_rate")
        if xr and xr > 0.5:
            xrs.setdefault(str(h["sup"]), xr)
    for sym in sorted({str(h["sup"]) for h in holds if h["sup"]}):
        c, xr, g = coins.get(sym), xrs.get(sym), gs.get(sym) or {}
        if c and xr and c.get("price"):
            px = round(c["price"], 4)
            if g.get("px") != px:
                g["px"], g["px_since"] = px, now_ts
            g["gap"], g["xr"], g["seen"] = c["price"] / xr - 1, xr, now_ts
            if abs(g["gap"]) > NAV_GAP:
                g["active"] = True
                g.setdefault("since", now_ts)
            elif abs(g["gap"]) < NAV_GAP * NAV_GAP_CLEAR_RATIO:
                g["active"] = False
                g.pop("since", None)
        elif g.get("active") and now_ts - g.get("seen", 0) > 24 * 3600:
            g["active"] = False       # no quote at all for a day
            g.pop("since", None)
        if g:
            gs[sym] = g
        if g.get("active"):
            flat_h = (now_ts - g.get("px_since", now_ts)) / 3600
            seen_h = (now_ts - g.get("seen", now_ts)) / 3600
            stale = flat_h >= NAV_FLAT_H or seen_h >= 2
            msg = f"{sym}: market price ${g['px']:.4f} is {g['gap']:+.2%} vs NAV {g['xr']:.4f} (more than {NAV_GAP:.0%} away) for {(now_ts - g['since']) / 3600:.0f}h"
            if stale:
                msg += f"; the quote has not moved for {flat_h:.0f}h (thin market, may be stale)" if seen_h < 2 else f"; no fresh quote for {seen_h:.0f}h"
            al.append({"sev": "warn" if stale else "critical", "key": "nav:" + sym, "msg": msg})
    try:
        json.dump(gs, open(gp, "w"))
    except Exception:  # noqa: BLE001
        pass
    return al


def collateral_page(holds, coins, yz, series, snap_ts, age_h, aum=None):
    aum = aum or {}
    e = html.escape
    dep = yz.get("__dep__") or {}
    rows = []
    for sym in sorted({h["sup"] for h in holds if h["sup"]}):
        c = coins.get(sym)
        z = next((yz.get(h["id"]) for h in holds if h["sup"] == sym and yz.get(h["id"])), {}) or {}
        xr = z.get("exchange_rate")

        def dl(cur, key, hrs, sub):
            pr = _ago(series, hrs)
            pv = (((pr or {}).get(sub) or {}).get(sym) if sub == "dep" else (((pr or {}).get("coins") or {}).get(sym) or {}).get("mcap"))
            return _pc((cur / pv - 1) if cur and pv else None, 1)
        mc = c["mcap"] if c and c.get("mcap") else None
        gap = (c["price"] / xr - 1) if c and xr and c.get("price") and xr > 0.5 else None
        mcs = "".join(f"<td>{dl(mc, 'mcap', hrs, 'coins')}</td>" for hrs in (6, 12, 24, 72))
        au = (aum.get(sym) or {}).get("usd")

        def adl(hrs):
            pr = _ago(series, hrs)
            pv = ((pr or {}).get("aum") or {}).get(sym)
            return _pc((au / pv - 1) if au and pv else None, 1)
        aus = "<td>" + fm(au) + "</td>" + "".join("<td>" + adl(hrs) + "</td>" for hrs in (6, 12, 24, 72))
        dps = "".join(f"<td>{dl(dep.get(sym), 'dep', hrs, 'dep')}</td>" for hrs in (6, 12, 24, 72))
        px = f"${c['price']:.4f}" if c else "-"
        nolist = "" if c else '<div class="s mut">not on CoinGecko</div>'
        ch24 = _pc((c["ch24"] or 0) / 100 if c and c.get("ch24") is not None else None, 2)
        ch7d = _pc((c["ch7d"] or 0) / 100 if c and c.get("ch7d") is not None else None, 2)
        xrs = ("%.4f" % xr) if xr else "-"
        rows.append("<tr><td><b>" + e(sym) + "</b>" + nolist + "</td><td>" + px + "</td><td>" + ch24 + "</td><td>" + ch7d + "</td><td>" + fm(mc) + "</td>"
                    + mcs + aus + "<td>" + fm(dep.get(sym)) + "</td>" + dps + "<td>" + xrs + "</td><td>" + _pc(gap, 2) + "</td></tr>")
    body = ("<p class=\"sub\">Every collateral coin you hold. Red flags: price down fast, market cap shrinking, deposits leaving lending markets, "
            "or market price falling below NAV. Change columns fill in as history accrues (history starts today).</p>"
            '<div class="tblw"><table><tr><th>Collateral</th><th>Price</th><th>24h</th><th>7d</th><th>Market cap</th>'
            "<th>Cap 6h</th><th>12h</th><th>24h</th><th>72h</th><th>AUM (supply x NAV)</th><th>AUM 6h</th><th>12h</th><th>24h</th><th>72h</th><th>Lending deposits</th><th>Dep 6h</th><th>12h</th><th>24h</th><th>72h</th><th>NAV</th><th>Price vs NAV</th></tr>"
            + "".join(rows) + "</table></div>"
            '<p class="note">Market cap from CoinGecko where the token is listed (by id, or by contract address). "Lending deposits" is the total of that coin deposited across all markets on yieldz, a proxy for demand when no market cap exists. NAV is the issuer exchange rate from yieldz.</p>')
    (ROOT / "docs" / "collateral.html").write_text(_page("collateral.html", "Collateral", body, snap_ts, age_h))


# ================================================================= on-chain NAV feeds (authoritative; no guard, no Rabby)
ETH_RPC = "https://ethereum-rpc.publicnode.com"
ONCHAIN_NAV = {  # symbol -> (rpc, price feed). Midas token NAVs are published on-chain by Midas.
    "mF-ONE": (ETH_RPC, "0x8D51DBC85cEef637c97D02bdaAbb5E274850e68C"),   # Midas mF-ONE/USD = the redemption NAV. (0x4386.. is the "Discounted" feed Morpho uses for liquidation)
}


VAULT_NAV = {  # ERC-4626 vaults whose real redemption rate is on-chain; Rabby's mark for these is rounded/stale
    "syrupUSDT": "0x356B8d89c1e1239Cbbb9dE4815c39A1474d5BA7D",
    "syrupUSDC": "0x80ac24aA929eaF5013f6436cdA2a7ba190f5Cc0b",
    "syrupUSDG": "0x87b65c4aaffa76881f9e96f3e7ed945ddfc3cd7a",
    "sfrxUSD": "0xcf62F905562626CfcDD2261162a51fd02Fc9c5b6",    # Rabby's mark flickers by $0.004 and back, about $800 on the Curve loop
    "sUSDe": "0x9D39A5DE30e57443BfF2A8307A4256c8797A3497",
}
ARCHIVE_RPC = "https://eth.drpc.org"
ARCHIVE_RPCS = ["https://eth.drpc.org", "https://rpc.mevblocker.io", "https://eth-mainnet.public.blastapi.io"]   # all serve historical state; rotate on rate limits
_ARCH_I = [0]


def archive_call(to, data, blk, tries=6):
    """eth_call at a past block, rotating across archive nodes and backing off when one rate-limits."""
    last = None
    for k in range(tries):
        rpc = ARCHIVE_RPCS[(_ARCH_I[0] + k) % len(ARCHIVE_RPCS)]
        try:
            r = http(rpc, {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": to, "data": data}, hex(blk)]}, timeout=40)
            if r.get("result") and r["result"] != "0x":
                _ARCH_I[0] = (_ARCH_I[0] + k) % len(ARCHIVE_RPCS)
                return int(r["result"], 16)
            last = str(r.get("error"))[:60]
        except Exception as e:  # noqa: BLE001
            last = str(e)[:60]
        time.sleep(1.0 + k)
    raise RuntimeError("archive call failed: %s" % last)


def vault_nav_series(sym, days=16):
    """[(unix_ts, usd per token)] = vault.convertToAssets(1 share) sampled every 12h, cached on disk (only new points are fetched)."""
    addr = VAULT_NAV[sym]
    cdir = MON / "cache"
    cdir.mkdir(parents=True, exist_ok=True)
    cp = cdir / ("vnav_%s.json" % sym)
    cache = {}
    try:
        cache = {int(k): v for k, v in json.load(open(cp)).items()}
    except Exception:  # noqa: BLE001
        pass
    dec = 6
    now = int(NOW.timestamp())
    want = [now - h * 3600 for h in range(0, days * 24 + 1, 24)]   # daily points keep us under the free RPC rate limits
    new = 0
    for ts in want:
        key = (ts // 86400) * 86400
        if key in cache and ts != now:
            continue
        time.sleep(1.5)
        try:
            if ts == now:
                v = int(_eth_call(ETH_RPC, addr, "07a2d13a" + hex(10 ** dec)[2:].rjust(64, "0")), 16) / 10 ** dec
                cache[key] = v
            else:
                blk = http("https://coins.llama.fi/block/ethereum/%d" % ts, timeout=20)["height"]
                r = archive_call(addr, "0x07a2d13a" + hex(10 ** dec)[2:].rjust(64, "0"), blk)      # rotates between archive nodes
                if r:
                    cache[key] = r / 10 ** dec
            new += 1
        except Exception as e:  # noqa: BLE001
            print("vault nav", sym, ts, str(e)[:60], file=sys.stderr)
            if new == 0 and ts != now:
                break
        if new >= 40:
            break
    json.dump({str(k): v for k, v in cache.items()}, open(cp, "w"))
    return sorted((float(k), v) for k, v in cache.items())


def _eth_call(rpc, to, data):
    body = {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": to, "data": "0x" + data}, "latest"]}
    return http(rpc, body, timeout=40).get("result")


def _round(h):
    h = h[2:]
    w = [int(h[i:i + 64], 16) for i in range(0, 320, 64)]
    if w[1] >= 2 ** 255:
        w[1] -= 2 ** 256
    return w[0], w[1], w[3]  # roundId, answer, updatedAt


def onchain_nav_series(sym):
    """[(unix_ts, nav)] from the Midas feed, cached on disk; fetches only new rounds."""
    if sym not in ONCHAIN_NAV:
        return []
    rpc, feed = ONCHAIN_NAV[sym]
    cdir = MON / "cache"
    cdir.mkdir(parents=True, exist_ok=True)
    cp = cdir / ("nav_%s.json" % sym)
    cache = {}
    try:
        cache = {int(k): v for k, v in json.load(open(cp)).items()}
    except Exception:  # noqa: BLE001
        pass
    try:
        dec = int(_eth_call(rpc, feed, "313ce567"), 16)
        rid, ans, upd = _round(_eth_call(rpc, feed, "feaf968c"))
        cache[rid] = [upd, ans / 10 ** dec]
        lo = max(rid - 70, 1) if not cache else max(min(rid - 70, rid), 1)
        for i in range(rid - 1, max(rid - 70, 0), -1):
            if i in cache:
                continue
            r = _eth_call(rpc, feed, "9a6fc8f5" + hex(i)[2:].rjust(64, "0"))
            if r and r != "0x":
                a, b, d = _round(r)
                cache[a] = [d, b / 10 ** dec]
        json.dump({str(k): v for k, v in cache.items()}, open(cp, "w"))
    except Exception as e:  # noqa: BLE001
        print("onchain nav failed", sym, e, file=sys.stderr)
    return sorted((v[0], v[1]) for v in cache.values())


# ================================================================= per-token NAV, current value straight from the source
MONAD_RPC = "https://rpc.monad.xyz"


def fetch_nav_now(holds, yz):
    """{symbol: usd price per token} from the issuer / protocol oracle. History is approximated by scaling Rabby's
    mark by (source / mark now); only used where no on-chain history is read."""
    out = {}
    W = "0xe16be042f9433779909a972669be3a2003956348"
    one = hex(10 ** 18)[2:].rjust(64, "0")
    syms = {h["sup"] for h in holds if h["sup"]}
    if "sfrxUSD" in syms:   # Frax ERC-4626 vault rate (frxUSD ~ $1)
        try:
            out["sfrxUSD"] = int(_eth_call(ETH_RPC, "0xcf62F905562626CfcDD2261162a51fd02Fc9c5b6", "07a2d13a" + one), 16) / 1e18
        except Exception as e:  # noqa: BLE001
            print("nav sfrxUSD failed", e, file=sys.stderr)
    for _vs in VAULT_NAV:
        if _vs in syms:
            try:
                out[_vs] = int(_eth_call(ETH_RPC, VAULT_NAV[_vs], "07a2d13a" + hex(10 ** 6)[2:].rjust(64, "0")), 16) / 1e6
            except Exception as e:  # noqa: BLE001
                print("nav", _vs, "failed", e, file=sys.stderr)
    # yzPrime: Rabby's "amount" for the Euler collateral is already USD (223,773), matching Euler's page ($223.67K for
    # 215.67K yzPrime at 1.0371 vs Yuzu vault rate 1.0379), so its USD value is used as is.
    if "mGLOBAL" in syms:   # Aave Horizon oracle (Midas NAV feed)
        try:
            r = http("https://api.v3.aave.com/graphql", {"query": '{markets(request:{chainIds:[1]}){reserves{underlyingToken{symbol} usdExchangeRate}}}'})
            for mk in r["data"]["markets"]:
                for rs in mk["reserves"]:
                    if rs["underlyingToken"]["symbol"] == "mGLOBAL":
                        out["mGLOBAL"] = float(rs["usdExchangeRate"])
        except Exception as e:  # noqa: BLE001
            print("nav mGLOBAL failed", e, file=sys.stderr)
    for h in holds:         # Pendle PTs: Morpho oracle (market price of the PT), else Pendle's own position valuation
        sym = h["sup"] or ""
        if not sym.startswith("PT-") or sym in out:
            continue
        z = yz.get(h["id"]) or {}
        try:
            if z.get("oracle"):
                px = int(_eth_call(ETH_RPC, z["oracle"], "a035b1fe"), 16) / 1e36 * 10 ** (z["col_dec"] - z["loan_dec"])
                out[sym] = px * 1.0   # loan token ~ $1
        except Exception as e:  # noqa: BLE001
            print("nav", sym, "failed", e, file=sys.stderr)
    try:
        d = http(f"https://api-v2.pendle.finance/core/v1/dashboard/positions/database/{W}")
        for ch in d.get("positions", []):
            for o in ch.get("openPositions", []):
                pt = o.get("pt") or {}
                if pt.get("balance") and pt.get("valuation") and int(ch.get("chainId", 0)) == 1:
                    for h in holds:
                        if (h["sup"] or "").startswith("PT-") and h["protocol"] == "Pendle V2":
                            out[h["sup"]] = float(pt["valuation"]) / (float(pt["balance"]) / 1e18)
    except Exception as e:  # noqa: BLE001
        print("pendle valuation failed", e, file=sys.stderr)
    return out


# ================================================================= AUM (on-chain totalSupply x NAV) = real withdrawals signal
CHAIN_RPC = {"Ethereum": ETH_RPC, "Monad": MONAD_RPC, "Plasma": "https://rpc.plasma.to", "Mantle": "https://rpc.mantle.xyz"}


SOL_MINTS = {"ONyc": None, "PRIME": "3b8X44fLF9ooXaUm3hhSgjpmVs6rZZ3pPoGnGahc3Uu7"}


def fetch_aum(holds, yz, nav_now, coins, obs=None):
    """{symbol: {"supply": tokens, "usd": size}} from each token's own contract. Shrinking supply = redemptions/withdrawals.
    The price is NAV, else CoinGecko, else the mark of our own position, so a size is never silently 0."""
    out = {}
    obs = obs or {}
    dec = None
    for h in holds:
        dec = None
        sym, z = h["sup"], yz.get(h["id"]) or {}
        if not sym or sym in out or sym.startswith("PT-") or h["protocol"] == "Wallet":
            continue
        addr = z.get("supply_addr") or (obs.get(h["id"]) or {}).get("sup_addr")
        rpc = CHAIN_RPC.get(h["chain"])
        try:
            if h["chain"] == "Solana" and sym in SOL_MINTS:
                mint = SOL_MINTS[sym]
                if mint is None:
                    ks = http("https://api.kamino.finance/kamino-market/47tfyEG9SsdEnUm9cw5kY9BXngQGqu3LBoop9j5uTAv8/reserves/metrics?env=mainnet-beta")
                    mint = next(x["liquidityTokenMint"] for x in ks if x["liquidityToken"] == sym)
                r = http("https://api.mainnet-beta.solana.com", {"jsonrpc": "2.0", "id": 1, "method": "getTokenSupply", "params": [mint]})
                supply = float(r["result"]["value"]["uiAmountString"])
            elif addr and rpc:
                dec = int(_eth_call(rpc, addr, "313ce567"), 16)
                supply = int(_eth_call(rpc, addr, "18160ddd"), 16) / 10 ** dec
            else:
                continue
        except Exception as e:  # noqa: BLE001
            print("aum", sym, "failed:", str(e)[:80], file=sys.stderr)
            continue
        px = nav_now.get(sym) or (((yz.get(h["id"]) or {}).get("exchange_rate")) if sym in ONCHAIN_NAV else None) or ((coins.get(sym) or {}).get("price"))
        if not px and h.get("sup_usd") and h.get("sup_amt"):
            px = h["sup_usd"] / h["sup_amt"]          # the mark of our own position
        out[sym] = {"supply": supply, "px": px, "usd": (supply * px) if px else None,
                    "addr": addr if (addr and h["chain"] == "Ethereum") else None, "dec": dec if (addr and rpc) else None}
        time.sleep(0.3)
    return out


def divergence(holds_nav, holds, hist):
    """Per position: Rabby's price/net vs NAV price/net, so any gap is visible and logged."""
    last = hist[-1][1] if hist else {}
    rab = {h["id"]: h for h in holds}
    out = {}
    for g in holds_nav:
        pid = g["id"]
        x = last.get(pid) or {}
        if not x.get("nav") or not x.get("ca"):
            out[pid] = {"nav_px": None, "rabby_px": x.get("cp"), "gap": None, "net_nav": g["net"], "net_rabby": (rab.get(pid) or {}).get("net"), "diff": None}
            continue
        nav_px = (g["sup_usd"] - x.get("xs", 0.0)) / x["ca"]      # main collateral only: other supplied tokens are not part of its price
        rpx = x["cp"]
        nr = (rab.get(pid) or {}).get("net")
        out[pid] = {"nav_px": nav_px, "rabby_px": rpx, "gap": rpx / nav_px - 1, "net_nav": g["net"], "net_rabby": nr, "diff": (nr - g["net"]) if nr is not None else None}
    return out


DIV_WARN, DIV_CRIT = 0.005, 0.02
AUM_6H, AUM_24H = -0.03, -0.08


def divergence_alerts(holds_nav, div):
    al = []
    for g in holds_nav:
        d = div.get(g["id"]) or {}
        gap = d.get("gap")
        if gap is None:
            continue
        nm = f"{g['protocol']} {g['chain']} {g['sup']}"
        if abs(gap) > DIV_CRIT:
            al.append({"sev": "critical", "key": "div:" + g["id"], "msg": f"{nm}: Rabby prices it {gap:+.1%} vs NAV (Rabby ${d['rabby_px']:.4f}, NAV ${d['nav_px']:.4f}); position is ${d['diff']:+,.0f} different"})
        elif abs(gap) > DIV_WARN:
            al.append({"sev": "warn", "key": "div:" + g["id"], "msg": f"{nm}: Rabby vs NAV gap {gap:+.2%}"})
    return al


# ================================================================= size watch: how big is each token, from several sources, over several horizons
# Protocol-wide TVL (DefiLlama) covers every product of the issuer, so it is labelled as such and is NOT the token's own size.
LLAMA_SLUG = {"reUSD": "re", "reUSDe": "re", "sreUSD": "re", "syrupUSDC": "maple", "syrupUSDT": "maple", "syrupUSDG": "maple",
              "sUSDe": "ethena-usde", "sfrxUSD": "frax-usd", "yzPrime": "yuzu-money"}
SIZE_THR = {1: (-0.05, -0.10), 3: (-0.08, -0.15), 7: (-0.10, -0.20), 14: (-0.15, -0.30), 30: (-0.25, -0.40)}   # (warn, crit) change
SIZE_SKIP = {"USDC", "USDT", "USDT0", "GHO", "cash", "USDai", "-", "None"}
SIZE_MIN_USD = 2e6
SIZE = {}


def supply_hist(sym, addr, dec, new_cap=14):
    """[(unix_day, total supply)] for the last 30 days from an archive node, cached on disk. Blocks are estimated at 12 s,
    which is close enough for daily points. The horizons that drive alerts (1, 3, 7, 14, 30 days) are filled first."""
    cdir = MON / "cache"
    cdir.mkdir(parents=True, exist_ok=True)
    cp = cdir / ("supply_%s.json" % sym)
    cache = {}
    try:
        cache = {int(k): v for k, v in json.load(open(cp)).items()}
    except Exception:  # noqa: BLE001
        pass
    now = int(NOW.timestamp())
    new = 0
    try:
        latest = int(http(ETH_RPC, {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}, timeout=20)["result"], 16)
        for d_ in (1, 3, 7, 14, 30, 2, 5, 10, 21, 4, 6, 8, 12, 17, 25, 9, 11, 13, 15, 19, 23, 27, 16, 18, 20, 22, 24, 26, 28, 29):
            key = ((now - d_ * 86400) // 86400) * 86400
            if key in cache:
                continue
            blk = latest - int((now - key) / 12.0)
            cache[key] = archive_call(addr, "0x18160ddd", blk) / 10 ** dec
            new += 1
            time.sleep(0.4)
            if new >= new_cap:
                break
    except Exception as e:  # noqa: BLE001
        print("supply history", sym, str(e)[:70], file=sys.stderr)
    if new:
        json.dump({str(k): v for k, v in cache.items()}, open(cp, "w"))
    return sorted(cache.items())


def size_sym(sym):
    t = str(sym or "")
    if t.startswith("PT-"):
        t = t[3:].split("-")[0]          # PT-reUSD-20MAY2027 -> reUSD
    return t


def fetch_size(holds, aum, readings, coins):
    """{token: {"src": {source name: usd}, "llama_chg": {days: change}}} for every collateral token we hold."""
    out = {}
    syms = sorted({size_sym(h["sup"]) for h in holds if h.get("sup") and h["protocol"] != "Wallet"} - SIZE_SKIP)
    lp = {}
    try:
        lp = {p["slug"]: p for p in http("https://api.llama.fi/protocols", timeout=60)}
    except Exception as e:  # noqa: BLE001
        print("llama protocols failed:", str(e)[:80], file=sys.stderr)
    for sy in syms:
        src, chg = {}, {}
        a = (aum or {}).get(sy) or {}
        if a.get("usd"):
            src["on-chain supply x price"] = a["usd"]
        pv = ((readings.get("yield:" + sy) or {}).get("values") or {})
        if f(pv.get("tvl_usd")):
            src["issuer page TVL"] = f(pv["tvl_usd"])
        c = coins.get(sy)
        if c and c.get("mcap"):
            src["CoinGecko market cap"] = c["mcap"]
        slug = LLAMA_SLUG.get(sy)
        p = lp.get(slug) if slug else None
        if p and p.get("tvl"):
            src["DefiLlama %s protocol TVL (all its products)" % slug] = p["tvl"]
            for d_, k in ((1, "change_1d"), (7, "change_7d"), (30, "change_1m")):
                if p.get(k) is not None:
                    chg[d_] = p[k] / 100.0
        out[sy] = {"src": src, "llama_chg": chg, "supply_now": a.get("supply"), "supply_hist": []}
        if a.get("addr") and a.get("dec") is not None and a.get("usd"):
            out[sy]["supply_hist"] = supply_hist(sy, a["addr"], a["dec"])
    SIZE.clear()
    SIZE.update(out)
    return out


def _size_prev(series, sym, src, days):
    r = nearest_before(series, days * 24)
    if not r:
        return None
    if (NOW - datetime.fromisoformat(r["ts"])).total_seconds() > (days * 24 + 36) * 3600:
        return None
    return (((r.get("size") or {}).get(sym) or {}).get(src))


def size_eval(size, series):
    """{token: {source: {days: (change, prev_usd, now_usd)}}} using our own history and DefiLlama's own change fields."""
    res = {}
    for sy, v in (size or {}).items():
        for src, cur in v["src"].items():
            row = {}
            for d_ in SIZE_THR:
                if "DefiLlama" in src and d_ in v["llama_chg"]:
                    ch = v["llama_chg"][d_]
                    row[d_] = (ch, cur / (1 + ch) if ch > -0.99 else None, cur)
                    continue
                if src.startswith("on-chain") and v.get("supply_hist") and v.get("supply_now"):
                    tgt = NOW.timestamp() - d_ * 86400
                    c_ = [x for x in v["supply_hist"] if x[0] <= tgt and tgt - x[0] <= 2 * 86400 and x[1] > 0]
                    if c_:
                        ch = v["supply_now"] / c_[-1][1] - 1
                        row[d_] = (ch, cur / (1 + ch) if ch > -0.99 else None, cur)
                        continue
                pv = _size_prev(series, sy, src, d_)
                if pv and pv > 0:
                    row[d_] = (cur / pv - 1, pv, cur)
            res.setdefault(sy, {})[src] = row
    return res


def size_alerts(size, series):
    al = []
    llama_seen = {}
    for sy, srcs in size_eval(size, series).items():
        for src, row in srcs.items():
            worst = None
            for d_, (ch, pv, cur) in row.items():
                if not pv or max(pv, cur) < SIZE_MIN_USD:
                    continue
                warn, crit = SIZE_THR[d_]
                sev = "critical" if ch <= crit else ("warn" if ch <= warn else None)
                if sev and (worst is None or (sev == "critical", -ch) > (worst[0] == "critical", -worst[1])):
                    worst = (sev, ch, d_, pv, cur)
            if worst and "DefiLlama" in src:
                sev, ch, d_, pv, cur = worst
                k_ = src
                if k_ in llama_seen:
                    llama_seen[k_]["toks"].append(sy)
                else:
                    llama_seen[k_] = {"toks": [sy], "ch": ch, "d": d_, "pv": pv, "cur": cur}
                continue
            if worst:
                sev, ch, d_, pv, cur = worst
                w7 = row.get(7)
                if sev == "critical" and d_ >= 14 and w7 and w7[0] > SIZE_THR[7][0]:
                    al.append({"sev": "warn", "key": "size:%s:%s" % (sy, src[:12]), "msg": "%s: %s %+.0f%% in %dd ($%.0fM -> $%.0fM), but only %+.0f%% in the last 7 days" % (sy, src, ch * 100, d_, pv / 1e6, cur / 1e6, w7[0] * 100)})
                    continue
                al.append({"sev": sev, "key": "size:%s:%s" % (sy, src[:12]),
                           "msg": "%s: %s %+.0f%% in %dd ($%.0fM -> $%.0fM)%s" % (sy, src, ch * 100, d_, pv / 1e6, cur / 1e6, " - money leaving" if sev == "critical" else "")})
    for src, x in llama_seen.items():
        al.append({"sev": "warn", "key": "size:llama:" + src[10:20],
                   "msg": "%s (our tokens: %s) %+.0f%% in %dd ($%.0fM -> $%.0fM): protocol-wide context, check the token's own size" % (
                       src, ", ".join(sorted(x["toks"])), x["ch"] * 100, x["d"], x["pv"] / 1e6, x["cur"] / 1e6)})
    return al


def size_table_html(size, series):
    e = html.escape
    ev = size_eval(size, series)
    money = lambda x: "-" if x is None else ("$%.2fB" % (x / 1e9) if x >= 1e9 else "$%.0fM" % (x / 1e6) if x >= 1e6 else "$%.0fK" % (x / 1e3))

    def best(sy, d_):
        # the token's own size first (on-chain, then issuer page, then market cap); protocol-wide TVL only as a last resort
        for pref in ("on-chain", "issuer page", "CoinGecko", "DefiLlama"):
            for src, row in ev.get(sy, {}).items():
                if src.startswith(pref) and d_ in row:
                    return row[d_][0], src
        return None, None
    rows = []
    for sy, v in sorted(size.items(), key=lambda kv: -max(list(kv[1]["src"].values()) or [0])):
        cells = ""
        for pref in ("on-chain", "issuer page", "CoinGecko", "DefiLlama"):
            sv = [(n, x) for n, x in v["src"].items() if n.startswith(pref)]
            cells += "<td>%s</td>" % (money(sv[0][1]) if sv else "-")
        chg = ""
        for d_ in (1, 3, 7, 14, 30):
            ch, src = best(sy, d_)
            cls = "" if ch is None else ("dn" if ch <= SIZE_THR[d_][0] else "")
            chg += '<td class="%s">%s</td>' % (cls, "-" if ch is None else "%+.0f%%" % (ch * 100))
        flag = [a for a in size_alerts({sy: v}, series) if a["key"].startswith("size:%s:" % sy)]
        n = len(v["src"])
        st = ('<span class="dn">%s</span>' % ("LEAVING" if any(a["sev"] == "critical" for a in flag) else "falling")) if flag else \
            ('<span class="warn">%d source%s only</span>' % (n, "" if n == 1 else "s") if n < 2 else "ok")
        rows.append("<tr><td><b>%s</b></td>%s%s<td>%s</td></tr>" % (e(sy), cells, chg, st))
    return ('<h2>Size watch: how big is each token you hold</h2><div class="tblw"><table><tr><th>Token</th><th>On-chain supply x price</th><th>Issuer page TVL</th>'
            '<th>CoinGecko mcap</th><th>Protocol TVL (DefiLlama, all products)</th><th>1d</th><th>3d</th><th>7d</th><th>14d</th><th>30d</th><th>Status</th></tr>'
            + "".join(rows) + '</table></div><p class="note">Changes are of the token\'s own size (on-chain first). Flags: 1d -5%/-10%, 3d -8%/-15%, 7d -10%/-20%, 14d -15%/-30%, 30d -25%/-40% (warn/critical). '
            'DefiLlama\'s figure covers every product of the issuer, so it is shown for context only.</p>')


def aum_alerts(aum, series):
    al = []
    for sym, a in (aum or {}).items():
        for hrs, thr in ((6, AUM_6H), (24, AUM_24H)):
            pr = nearest_before(series, hrs)
            pa = (((pr or {}).get("aum") or {}).get(sym) or None)
            if a.get("usd") and pa and pa > 100000:
                chg = a["usd"] / pa - 1
                if chg <= thr:
                    al.append({"sev": "critical", "key": f"aum{hrs}:{sym}", "msg": f"{sym}: supply x NAV {chg:+.1%} in {hrs}h (${pa/1e6:.1f}M -> ${a['usd']/1e6:.1f}M) - redemptions/withdrawals"})
                elif chg >= -thr:
                    al.append({"sev": "warn", "key": f"aumup{hrs}:{sym}", "msg": f"{sym}: supply x NAV {chg:+.1%} in {hrs}h (big inflow)"})
    return al


# ================================================================= redeem-value (fund NAV) history
def nav_series(addr, sym):
    """Issuer exchange rate over time (yieldz): 30 daily points + recent intraday. [(unix_ts, rate)] sorted."""
    if sym in ONCHAIN_NAV:
        oc = onchain_nav_series(sym)
        if oc:
            return oc
    pts = []
    q = "asset_address=%s&asset_symbol=%s" % (addr, urllib.request.quote(sym))
    try:
        hh = http(YZ + "/intrinsic-apy/history?" + q + "&days=30")
        hh = hh.get("data", []) if isinstance(hh, dict) else hh
        for r in hh:
            if isinstance(r, dict) and r.get("exchange_rate"):
                pts.append((r["day_start"] / 1000.0, r["exchange_rate"]))
    except Exception as e:  # noqa: BLE001
        print("nav history failed", sym, e, file=sys.stderr)
    try:
        for r in http(YZ + "/intrinsic-apy/intraday?" + q)["data"]:
            if r.get("exchange_rate"):
                pts.append((r["sampled_at"] / 1000.0, r["exchange_rate"]))
    except Exception as e:  # noqa: BLE001
        print("nav intraday failed", sym, e, file=sys.stderr)
    return sorted(set(pts))


def _interp(pts, ts):
    import bisect
    if not pts:
        return None
    i = bisect.bisect(pts, (ts, 1e18))
    if i == 0:
        return pts[0][1] if pts[0][0] - ts < 2 * 86400 else None
    if i >= len(pts):
        return pts[-1][1] if ts - pts[-1][0] < 2 * 86400 else None
    (t0, a0), (t1, a1) = pts[i - 1], pts[i]
    return a0 + (a1 - a0) * (ts - t0) / ((t1 - t0) or 1)


MARKET_PRICED = {"crvUSD"}  # only stablecoins with a real, sustained depeg use market price; the rest are $1
CG_STABLE = {"GHO": "gho", "USDT0": "usdt0", "USDC": "usd-coin", "USDT": "tether", "PYUSD": "paypal-usd",
             "RLUSD": "ripple-usd", "crvUSD": "crvusd"}


def fetch_stable_hist(holds, coins=None):
    """Hourly market price history for every stablecoin we owe. Rate-limit safe: retries, then disk cache, then the current price."""
    out = {}
    cdir = MON / "cache"
    cdir.mkdir(parents=True, exist_ok=True)
    for sym in sorted({h["bor"] for h in holds if h.get("bor") in CG_STABLE}):
        pts, cp = None, cdir / ("stable_%s.json" % sym)
        for attempt in range(3):
            try:
                d = http("https://api.coingecko.com/api/v3/coins/%s/market_chart?vs_currency=usd&days=16" % CG_STABLE[sym], timeout=40)
                pts = sorted((q[0] / 1000.0, q[1]) for q in d.get("prices", []))
                json.dump(pts, open(cp, "w"))
                break
            except Exception as e:  # noqa: BLE001
                print("stable history", sym, "attempt", attempt + 1, "failed:", e, file=sys.stderr)
                time.sleep(10)
        if not pts and cp.exists():
            try:
                pts = [tuple(q) for q in json.load(open(cp))]
            except Exception:  # noqa: BLE001
                pts = None
        cur = ((coins or {}).get(sym) or {}).get("price")
        if cur:
            pts = (pts or []) + [(NOW.timestamp(), cur)]  # real-time price always wins for "now"
        if pts:
            out[sym] = sorted(pts)
        time.sleep(2.0)
    return out


def debt_unit_price(sym, ts, rabby_px, stable):
    """USD per stablecoin owed, checked against the live/hourly market price: $1.00 if the price is >= 0.9975,
    otherwise the market price. Applies to every stablecoin, no fixed list."""
    pts = (stable or {}).get(sym) or []
    px = _interp(pts, ts) if pts else None
    if px is None and pts:
        px = pts[-1][1] if ts >= pts[-1][0] else pts[0][1]
    if px is None:
        px = rabby_px or 1.0
    return 1.0 if px >= 0.9975 else px


STABLE_DEBT = {"USDC", "USDT", "USDT0", "GHO", "PYUSD", "RLUSD", "crvUSD", "USDe", "DAI", "USDS", "frxUSD", "AUSD", "USDG"}


def to_nav_basis(holds, hist, yz, stable=None, nav_now=None):
    nav_now = nav_now or {}
    """Value every position at the issuer NAV (redeem value, no haircut). Falls back to the mark (and says so)
    when no NAV exists or the NAV and the mark disagree by more than 3% (never silently trusted)."""
    navs = {}
    for h in holds:
        a = (yz.get(h["id"]) or {}).get("supply_addr")
        if h["sup"] in VAULT_NAV and h["sup"] not in navs:
            navs[h["sup"]] = vault_nav_series(h["sup"])
        elif a and h["sup"] not in navs:
            navs[h["sup"]] = nav_series(a, h["sup"])
    basis = {}
    hist2 = []
    mark_now = {}
    if hist:
        for _pid, _x in hist[-1][1].items():
            mark_now[_pid.split("|")[2]] = _x["cp"]
    for t, m in hist:
        m2 = {}
        for pid, x in m.items():
            sym = pid.split("|")[2]
            xr = _interp(navs.get(sym) or [], t.timestamp())
            y = dict(x)
            bsym = pid.split("|")[3]
            if bsym in STABLE_DEBT:
                dpx = debt_unit_price(bsym, t.timestamp(), x["dp"], stable)
            else:
                dpx = x["dp"]
            debt_v = x["da"] * dpx
            y["debt"] = debt_v
            y["dpx"] = dpx
            if sym in VAULT_NAV and xr and x["ca"]:
                y["cp"] = xr                                   # real on-chain rate; the gain calculations use this, not Rabby's mark
                y["net"] = x["ca"] * xr + x.get("xs", 0.0) - debt_v
                y["nav"] = True
            elif sym in nav_now and sym not in ONCHAIN_NAV and x["ca"] and x["cp"] and mark_now.get(sym):
                ratio = nav_now[sym] / mark_now[sym]
                y["cp"] = x["cp"] * ratio
                y["net"] = x["ca"] * x["cp"] * ratio + x.get("xs", 0.0) - debt_v   # source value now, history scaled from Rabby's mark
                y["nav"] = True
            elif xr and x["ca"] and x["cp"] and (sym in ONCHAIN_NAV or abs(xr / x["cp"] - 1) <= 0.03):
                y["cp"] = xr                                   # NAV, so realised gains come from NAV not Rabby's mark
                y["net"] = x["ca"] * xr + x.get("xs", 0.0) - debt_v
                y["nav"] = True
            m2[pid] = y
        hist2.append((t, m2))
    holds2 = []
    last = hist2[-1][1] if hist2 else {}
    for h in holds:
        g = dict(h)
        x = last.get(h["id"])
        if x and x.get("nav"):
            xr = _interp(navs.get(h["sup"]) or [], NOW.timestamp()) or (x["net"] - x.get("xs", 0.0) + x["debt"]) / x["ca"]
            g["sup_usd"] = x["ca"] * xr + x.get("xs", 0.0)
            bsym = h["bor"] or ""
            g["bor_usd"] = x["debt"]
            _lp = (stable or {}).get(bsym)
            if _lp:
                g["bor_usd"] = x["da"] * debt_unit_price(bsym, NOW.timestamp(), x["dp"], stable)
            g["net"] = g["sup_usd"] - g["bor_usd"]
            basis[h["id"]] = "fund NAV"
        else:
            basis[h["id"]] = "market mark"
        holds2.append(g)
    return holds2, hist2, basis


# ================================================================= APY history + time matrix
def _unwrap(r):
    return r.get("data", []) if isinstance(r, dict) else (r or [])


def apy_histories(holds, yz):
    """{id: {"sup": [(ts, apy)], "bor": [(ts, apy)]}} (fractions) from yieldz history; empty where yieldz has none."""
    out = {}
    for h in holds:
        z = yz.get(h["id"]) or {}
        sup, bor = [], []
        addr = z.get("supply_addr")
        if addr:
            q = "asset_address=%s&asset_symbol=%s" % (addr, urllib.request.quote(h["sup"]))
            for url, key in ((YZ + "/intrinsic-apy/history?" + q + "&days=30", "day_start"), (YZ + "/intrinsic-apy/intraday?" + q, "sampled_at")):
                try:
                    for r in _unwrap(http(url)):
                        if r.get(key) and r.get("intrinsic_apy") is not None:
                            sup.append((r[key] / 1000.0, (r["intrinsic_apy"] + (r.get("reward_apy") or 0)) / 100.0))
                except Exception:  # noqa: BLE001
                    pass
        if z.get("market_id") and h.get("bor"):
            base = f"{YZ}/markets/{z['chain_id']}/{z['market_id']}"
            for url, key in ((base + "/apy-history?days=30&protocol=" + z["proto"], "day_start"), (base + "/apy-intraday?protocol=" + z["proto"], "sampled_at")):
                try:
                    for r in _unwrap(http(url)):
                        if r.get(key) and r.get("borrow_intrinsic_apy") is not None:
                            bor.append((r[key] / 1000.0, (r["borrow_intrinsic_apy"] - (r.get("borrow_reward_apy") or 0)) / 100.0))
                except Exception:  # noqa: BLE001
                    pass
        out[h["id"]] = {"sup": sorted(set(sup)), "bor": sorted(set(bor))}
    return out


MATRIX_OFFSETS = [0, 12, 24, 36, 48, 72, 168, 336]


def matrix_data(holds, hist, yz, apyh):
    """Per position and time offset: value (fund NAV), supply APY, borrow APY, net APY."""
    rows = []
    T0 = hist[-1][0] if hist else NOW
    for h in holds:
        z = yz.get(h["id"]) or {}
        ah = apyh.get(h["id"]) or {"sup": [], "bor": []}
        cells = {}
        for off in MATRIX_OFFSETS:
            t = T0 - timedelta(hours=off)
            s = _at(hist, t) if off else hist[-1]
            x = s[1].get(h["id"]) if s else None
            if off == 0 and h.get("closed"):
                cells[off] = {"val": 0.0, "sup": None, "bor": None, "net": None}
                continue
            if off == 0:
                val, L = h["net"], (h["sup_usd"] / h["net"] if h.get("net") else 1.0)
                sup = None if z.get("supply_apy") is None else z["supply_apy"] + (z.get("supply_reward_apy") or 0.0)
                bor = ((z["borrow_apy"] - (z.get("borrow_reward") or 0.0)) if (h.get("bor") and z.get("borrow_apy") is not None) else (0.0 if not h.get("bor") else None))
            else:
                val = x["net"] if x else None
                debt = x.get("debt", (x.get("da", 0) * x.get("dp", 1))) if x else None
                L = ((x["net"] + debt) / x["net"]) if x and x["net"] else None
                ts = t.timestamp()
                sup = _interp(ah["sup"], ts)
                bor = _interp(ah["bor"], ts) if h.get("bor") else 0.0
            net = None if (L is None or sup is None or bor is None) else L * sup - (L - 1) * bor
            cells[off] = {"val": val, "sup": sup, "bor": bor, "net": net}
        rows.append((h, cells))
    return rows


def matrix_html(rows, reported=None):
    e = html.escape
    hdr = "".join("<th>" + ("Now" if o == 0 else ("%dh ago" % o if o < 168 else ("7d ago" if o == 168 else "14d ago"))) + "</th>" for o in MATRIX_OFFSETS)
    body = []
    tot = {o: 0.0 for o in MATRIX_OFFSETS}
    totn = {o: 0 for o in MATRIX_OFFSETS}
    for h, cells in rows:
        tds = ""
        for o in MATRIX_OFFSETS:
            c = cells[o]
            if c["val"] is not None:
                tot[o] += c["val"]
                totn[o] += 1
            if c["net"] is None:
                apy = '<div class="mut">APY n/a</div>'
            else:
                cls = "up" if c["net"] >= 0 else "dn"
                apy = '<div class="%s"><b>%+.1f%%</b></div>' % (cls, c["net"] * 100)
            sb = ""
            if c["sup"] is not None or c["bor"] is not None:
                sv = "-" if c["sup"] is None else "%.2f" % (c["sup"] * 100)
                bv = "-" if c["bor"] is None else "%.2f" % (c["bor"] * 100)
                sb = '<div class="s mut">S %s · B %s</div>' % (sv, bv)
            tds += "<td><div>" + _usd(c["val"]) + "</div>" + apy + sb + "</td>"
        closed = '<div class="s warn">closed - history kept</div>' if h.get("closed") else ""
        body.append('<tr><td>%s %s<div class="mut s">%s / %s</div>%s</td>%s</tr>' % (e(h["protocol"]), e(h["chain"]), e(str(h["sup"])), e(str(h["bor"] or "-")), closed, tds))
    trow = "".join("<td><b>%s</b></td>" % (_usd(tot[o]) if totn[o] else "-") for o in MATRIX_OFFSETS)
    rrow = ""
    if reported:
        rrow = "<tr><td>Rabby reported total<div class=\"mut s\">includes wallet balances</div></td>" + "".join(
            "<td>%s</td>" % (_usd(reported.get(o)) if reported.get(o) else "-") for o in MATRIX_OFFSETS) + "</tr>"
    return ('<h2>Value and net APY, now and in the past</h2><div class="tblw"><table><tr><th>Position</th>%s</tr>%s<tr><td><b>Total of positions</b></td>%s</tr>%s</table></div>'
            '<p class="note">Each cell: net value at fund NAV (stablecoin debt valued at $1 while at or above $0.9975; below that it uses its market price), net APY at that time = leverage × supply APY − (leverage − 1) × borrow APY, '
            'and the supply (S) and borrow (B) APY used. APY includes incentives where yieldz reports them (borrow incentives lower the cost). History is yieldz.io (daily averages beyond the last day); our own per-source log starts today. '
            'Euler and a few others have no yieldz history, so past APY shows n/a. Closed positions stay listed so past totals still add up.</p>') % (hdr, "".join(body), trow, rrow)


def snapshots_page(holds, hist, snap_ts, age_h):
    e = html.escape
    import csv
    rows_all = []
    cutoff = (hist[-1][0] if hist else NOW) - timedelta(hours=72)
    sections = []
    for h in holds:
        pid = h["id"]
        body = []
        for t, m in reversed(hist):
            x = m.get(pid)
            if not x:
                continue
            col_nav = (x["net"] + x["debt"]) if x.get("nav") else None
            col_usd = col_nav if col_nav is not None else x["ca"] * x["cp"]
            debt_usd = x.get("debt", x["da"] * x["dp"])
            navpx = (col_nav / x["ca"]) if (col_nav is not None and x["ca"]) else None
            dpx = x.get("dpx", x["dp"])
            rows_all.append([pid, t.strftime("%Y-%m-%d %H:%M"), round(x["ca"], 4), round(x["cp"], 6), None if navpx is None else round(navpx, 6),
                             round(col_usd, 2), round(x["da"], 4), round(x["dp"], 6), round(dpx, 6), round(debt_usd, 2), round(x["net"], 2), x.get("health")])
            if t >= cutoff:
                body.append("<tr><td>%s</td><td>%s</td><td>%.4f</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%.4f</td><td>%s</td></tr>" % (
                    t.strftime("%m-%d %H:%M"), "{:,.0f}".format(x["ca"]), x["cp"], "-" if navpx is None else "%.4f" % navpx, _usd(col_usd),
                    "{:,.0f}".format(x["da"]), _usd(debt_usd), dpx, "<b>%s</b>" % _usd(x["net"])))
        sections.append("<details><summary><b>%s %s</b> <span class=\"mut\">%s / %s</span></summary><div class=\"tblw\"><table>"
                        "<tr><th>Time (UTC)</th><th>Collateral amt</th><th>Mark px</th><th>NAV px</th><th>Collateral $</th><th>Debt amt</th><th>Debt $ (used)</th><th>Debt px used</th><th>Net</th></tr>%s</table></div></details>"
                        % (e(h["protocol"]), e(h["chain"]), e(str(h["sup"])), e(str(h["bor"] or "-")), "".join(body)))
    with open(ROOT / "docs" / "snapshots.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["position", "time_utc", "collateral_amount", "collateral_mark_px", "collateral_nav_px", "collateral_usd_used",
                    "debt_amount", "debt_rabby_px", "debt_px_used", "debt_usd_used", "net_usd", "health"])
        w.writerows(rows_all)
    body = ('<p class="sub">Every snapshot of the last 72 hours for each position: collateral amount, collateral price (Rabby mark and fund NAV), collateral value, '
            'debt amount, the debt price used, debt value and net. Full 15-day history for all positions: <a href="snapshots.csv">snapshots.csv</a>. '
            "Debt in tokens keeps growing with interest; stablecoin debt is valued at $1 while the market price is at least 0.9975, else at the market price (CoinGecko hourly).</p>"
            + "".join(sections))
    (ROOT / "docs" / "snapshots.html").write_text(_page("snapshots.html", "Snapshots", body, snap_ts, age_h))


# ================================================================= Grokbot page readings (what the real page says)
def slug(pid):
    parts = pid.split("|")
    if len(parts) > 3 and parts[3] == "-":
        parts = parts[:3]
    return "-".join(parts).lower().replace(" ", "")


PAGE_STALE_MIN = 60


def page_reading(h, readings):
    r = readings.get("pos:" + slug(h["id"]))
    if not r:
        return None, None
    try:
        age = (NOW - datetime.fromisoformat(r["ts"].replace("Z", "+00:00"))).total_seconds() / 60
    except Exception:  # noqa: BLE001
        age = None
    return dict(r.get("values") or {}, _age=age), age


def page_alerts(holds, readings, dual):
    al = []
    for h in holds:
        v, age = page_reading(h, readings)
        if v is None:
            continue
        nm = f"{h['protocol']} {h['chain']} {h['sup']}/{h['bor'] or '-'}"
        if age is not None and age > PAGE_STALE_MIN:
            al.append({"sev": "warn", "key": "pgstale:" + h["id"], "msg": f"{nm}: page reading is {age:.0f} min old"})
        hf = f(v.get("health"))
        if h.get("health"):
            hf = None     # one health figure per position: the wallet data's (3 decimals) is already alerted on; the page rounds to 2
        if hf is not None and hf < HF_CRIT:
            al.append({"sev": "critical", "key": "pghf:" + h["id"], "msg": f"{nm}: health {hf:.3f} on the page (< {HF_CRIT})"})
        elif hf is not None and hf < HF_WARN:
            al.append({"sev": "warn", "key": "pghf:" + h["id"], "msg": f"{nm}: health {hf:.3f} on the page (< {HF_WARN})"})
        # No page-vs-yieldz rate warnings: the live page is the rate that is paid. yieldz is a third-party index of
        # spot rates that lags, and on Aave the page's supply row is the bonus while yieldz shows the token's own yield.
    return al


REALISED = {"sUSDai": "0x0b2b2b2076d95dda7817e785989fe353fe955ef9"}   # tokens whose collateral yield is the realised share-price gain
REALISED_DAYS = 14
_REAL_MEMO = {}


def realised_yield(sym, days=REALISED_DAYS):
    """Annualised % from the token's own share price over the trailing `days` (what it really earned, not a spot quote).
    Returns {days: pct, 'now': spot intrinsic APY} or None."""
    if sym not in REALISED:
        return None
    if sym in _REAL_MEMO:
        return _REAL_MEMO[sym]
    out = None
    try:
        q = "asset_address=%s&asset_symbol=%s" % (REALISED[sym], sym)
        hh = http(YZ + "/intrinsic-apy/history?" + q + "&days=60")
        hh = hh.get("data", []) if isinstance(hh, dict) else hh
        pts = [(r["day_start"] / 1000.0, r["exchange_rate"], r.get("intrinsic_apy")) for r in hh if r.get("exchange_rate")]
        last = pts[-1]
        out = {"spot": last[2]}
        for d in (7, 14, 30):
            prev = [x for x in pts if x[0] <= last[0] - d * 86400]
            if not prev and d == 30 and len(pts) > 5:
                prev = [pts[0]]
            if prev:
                dd = (last[0] - prev[-1][0]) / 86400.0
                out[d] = ((last[1] / prev[-1][1]) ** (365.0 / dd) - 1) * 100
    except Exception as e:  # noqa: BLE001
        print("realised yield failed", sym, e, file=sys.stderr)
    _REAL_MEMO[sym] = out
    return out


STATED = {}


def loop_net(h, v, d, readings, Y):
    r = _loop_net(h, v, d, readings, Y)
    STATED[h["id"]] = r
    return r


def _loop_net(h, v, d, readings, Y):
    """Net APY of the whole loop: L*issuer_yield - (L-1)*borrow. Issuer yield from the issuer page (Grokbot), else
    yieldz/manual. Returns (net%, supply%, borrow%, L, source)."""
    sup, src = None, ""
    mk = BONUS.rate(h["id"])
    if "aave" in h["protocol"].lower() and (f(v.get("supply_apy")) is None or (v.get("_age") or 0) > PAGE_RATE_MAX_MIN):
        v = dict(v, supply_apy=mk["sup"])      # no fresh page: the bonus rate from Merkl
    ry = (readings.get("yield:" + str(h["sup"])) or {}).get("values") or {}
    if fresh_yield(readings, h["sup"]) is None:
        ry = {}
    yl = (CTX.get("yl") or {}).get(h["sup"])
    rl = realised_yield(str(h["sup"]))
    if rl and rl.get(REALISED_DAYS) is not None:
        sup = rl[REALISED_DAYS]
        src = "%dd realised %.2f (7d %s, 30d %s; issuer page %s; yieldz spot %.2f)" % (
            REALISED_DAYS, sup, "%.2f" % rl[7] if rl.get(7) is not None else "-", "%.2f" % rl[30] if rl.get(30) is not None else "-",
            "%.2f" % f(ry["apy"]) if f(ry.get("apy")) is not None else "-", rl.get("spot") or 0)
    elif f(ry.get("apy")) is not None:
        sup, src = f(ry["apy"]), "issuer page"
        if "aave" in h["protocol"].lower():   # Aave's supply row shows only what Aave pays (incentives); the token's own yield is on top
            bonus = f(v.get("supply_apy")) or 0.0
            sup += bonus
            src = "issuer %.2f + Aave bonus %.2f" % (f(ry["apy"]), bonus)
    elif yl:
        sup, src = yl
    elif f((load_manual().get(str(h["sup"])) or {}).get("apy")) is not None:
        sup, src = f(load_manual()[str(h["sup"])]["apy"]), "typed from fund page"
        if "aave" in h["protocol"].lower():
            bonus = f(v.get("supply_apy")) or 0.0
            sup += bonus
            src = "fund page %.2f + Aave bonus %.2f" % (sup - bonus, bonus)
    elif d.get("yz_sup"):
        sup, src = d["yz_sup"] * 100, "yieldz"
    elif f(((CTX.get("obs") or {}).get(h["id"]) or {}).get("underlying_apy")):
        sup, src = f(CTX["obs"][h["id"]]["underlying_apy"]) * 100, "Aave V4 API (token's own yield)"
    elif f(v.get("supply_apy")):
        sup, src = f(v["supply_apy"]), "lending page"
    if "aave" in h["protocol"].lower() and sup is not None and "Aave bonus" not in src and src != "lending page":
        bonus = f(v.get("supply_apy")) or 0.0   # whatever branch gave the token's own yield, Aave's supply-row bonus is on top
        sup += bonus
        src = "%s + Aave bonus %.2f" % (src, bonus)
    bor = f(v.get("borrow_apy"))
    fresh = v.get("_age") is None or v["_age"] <= PAGE_RATE_MAX_MIN
    if not fresh:
        bor = None      # an old page reading is not a live rate; the protocol's own data below is
    api = f(((CTX.get("obs") or {}).get(h["id"]) or {}).get("borrow_apy"))
    if api is not None and h["protocol"] in NO_INCENTIVE_PROTOCOLS:
        bor = api * 100   # the protocol's own data for OUR pool; a page reading may be of another pool
    _o = (CTX.get("obs") or {}).get(h["id"]) or {}
    if h["protocol"] == "Morpho" and fresh and f(v.get("instant_rate")) is not None and f(v.get("borrow_apy")) is not None:
        bor = f(v["borrow_apy"])      # Morpho's own page: its headline "Borrow Rate (6h)", already less any reward paid to borrowers
        src = (src + " | " if src else "") + "borrow: Morpho page 6h rate" + (
            " (market %.2f%% less %.2f%% %s reward)" % (f(v.get("native_rate")) or 0, f(v["reward_apr"]), v.get("reward_token") or "") if f(v.get("reward_apr")) else "")
    elif f(_o.get("net_borrow_apy")) is not None and f(_o.get("borrow_reward_apr")):
        bor = f(_o["net_borrow_apy"]) * 100     # the market pays borrowers a reward: the cost is the rate less the reward
        src = (src + " | " if src else "") + "borrow %.2f%% less %.2f%% %s reward" % (api * 100 if api is not None else bor, _o["borrow_reward_apr"] * 100, _o.get("borrow_reward_token") or "")
    if api is not None and ((CTX.get("obs") or {}).get(h["id"]) or {}).get("borrow_mix"):
        bor = api * 100   # several debt tokens: the page row is one token's rate; use the rate blended over what we owe
    if bor is None and d.get("yz_bor") is not None:
        bor = d["yz_bor"] * 100
    if bor is None and api is not None:
        bor = api * 100
    if bor is not None and mk["bor"] and h["protocol"] != "Morpho" and not (h["protocol"] == "Aave V3" and fresh and f(v.get("borrow_apy")) is not None):
        bor -= mk["bor"]        # Aave V3 and Morpho pages already show the rate after the bonus
        src = (src + " | " if src else "") + "borrow less %.2f%% bonus" % mk["bor"]
    aave_rows = bool("aave" in h["protocol"].lower() and fresh and isinstance(v.get("debts"), dict) and v["debts"] and f(v.get("borrow_apy")) is not None)
    if aave_rows:
        bor = f(v["borrow_apy"])    # Aave's own page: every debt row at its rate AFTER incentives, weighted by what is owed
    col, net = f(v.get("collateral_usd")), f(v.get("net_value_usd"))
    L = (col / net) if col and net else (Y.get(h["id"]) or {}).get("L")
    # the page itself gives the loop return: Euler shows ROE (= its Net APY x leverage)
    if f(v.get("roe")) is not None:
        return f(v["roe"]), sup, bor, L, "page ROE"
    if "euler" in h["protocol"].lower() and f(v.get("net_apy")) is not None and L:
        return f(v["net_apy"]) * L, sup, bor, L, "Euler page: Net APY %.2f x %.2f leverage" % (f(v["net_apy"]), L)
    if str(h["sup"]).startswith("PT-") and f(v.get("implied_apy")) is not None:
        sup, src = f(v["implied_apy"]), "Pendle implied (fixed to maturity)"
    if sup is None and str(h["sup"]).startswith("PT-"):
        pr = [r for k, r in readings.items() if k.startswith("pos:pendlev2") and str(h["sup"]).lower() in k.replace("-", "").lower().replace("pt", "pt-", 1)]
        for r in pr:
            if f((r.get("values") or {}).get("implied_apy")) is not None:
                sup, src = f(r["values"]["implied_apy"]), "Pendle implied (fixed to maturity)"
    if sup is None and str(h["sup"]).startswith("PT-") and (CTX.get("pendle") or {}).get(h["sup"]) is not None:
        sup, src = CTX["pendle"][h["sup"]], "Pendle implied (fixed to maturity)"
    if sup is None or bor is None or not L:
        return None, sup, bor, L, src
    if aave_rows and col and net and f(v.get("debt_usd")):
        # the page gives every row, so use dollars: (collateral x yield + other supplies x their rate - debt x borrow) / net worth
        extra = sum((x.get("usd") or 0) * (x.get("apy") or 0) for s_, x in (v.get("supplies") or {}).items() if s_.lower() != str(h["sup"]).lower())
        src += " | borrow: Aave page rows after incentives" + (" | plus other Aave supplies" if extra > 1 else "")
        return (col * sup + extra - f(v["debt_usd"]) * bor) / net, sup, bor, L, src
    return L * sup - (L - 1) * bor, sup, bor, L, src


def page_table(holds, readings, dual, Y=None):
    rows = []
    Y = Y or {}
    for h in holds:
        v, age = page_reading(h, readings)
        d = dual.get(h["id"]) or {}

        def pc(x):
            return "-" if x is None else "%.2f%%" % x

        def yzp(x):
            return "-" if x is None else "%.2f%%" % (x * 100)
        if v is None:
            loop_net(h, {}, d, readings, Y)    # still compute the return from the protocol's own API / yieldz / issuer data
            rows.append('<tr><td>%s %s<div class="mut s">%s / %s</div></td><td colspan="6" class="mut">no Grokbot page reading yet (key pos:%s)</td><td>%s</td></tr>' % (
                html.escape(h["protocol"]), html.escape(h["chain"]), html.escape(str(h["sup"])), html.escape(str(h["bor"] or "-")), slug(h["id"]), yzp(d.get("yz_net"))))
            continue
        ln, sup, bor, L, src = loop_net(h, v, d, readings, Y)
        pn = f(v.get("net_apy"))
        if "aave" in h["protocol"].lower():
            pn = None   # Aave's headline net APY ignores the collateral token's own yield
        roe = f(v.get("roe"))
        rows.append("<tr><td>%s %s<div class=\"mut s\">%s / %s</div></td><td><b>%s</b></td><td>%s<div class=\"mut s\">%s</div></td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            html.escape(h["protocol"]), html.escape(h["chain"]), html.escape(str(h["sup"])), html.escape(str(h["bor"] or "-")),
            pc(ln), pc(sup), html.escape(src), pc(bor), "-" if not L else "%.2fx" % L,
            pc(pn) + ("" if roe is None else '<div class="mut s">ROE %.2f%%</div>'), v.get("health", "-"), "-" if age is None else "%.0f min" % age)
            if roe is None else None)
        if roe is not None:
            rows[-1] = ("<tr><td>%s %s<div class=\"mut s\">%s / %s</div></td><td><b>%s</b></td><td>%s<div class=\"mut s\">%s</div></td><td>%s</td><td>%s</td><td>%s<div class=\"mut s\">ROE %.2f%%</div></td><td>%s</td><td>%s</td></tr>" % (
                html.escape(h["protocol"]), html.escape(h["chain"]), html.escape(str(h["sup"])), html.escape(str(h["bor"] or "-")),
                pc(ln), pc(sup), html.escape(src), pc(bor), "-" if not L else "%.2fx" % L, pc(pn), roe, v.get("health", "-"), "-" if age is None else "%.0f min" % age))
    return ('<h2>Loop net APY per position: issuer yield, page borrow rate, leverage</h2><div class="tblw"><table><tr><th>Position</th><th>Loop net APY</th><th>Collateral yield used (issuer + any lending-page bonus)</th><th>Page borrow</th><th>Leverage</th><th>Page\'s own net APY</th><th>Health</th><th>Age</th></tr>' + "".join(rows) + '</table></div>'
            '<p class="note">Loop net APY = L x collateral yield - (L-1) x borrow rate, using the collateral token\'s own yield from its issuer page, the borrow rate the lending page shows, and the leverage the page shows. '
            'This is the annualised yield on equity at today\'s rates, not realised profit. The page\'s own net APY is shown only where the page itself computes one (Euler, Kamino, Fluid).</p>')


APYH = {}
SMALL_CAP = 100e6   # collateral smaller than this is flagged as a size risk


def measured_borrow(pid, hours):
    """Interest actually charged: annualised growth of the debt token count over the trailing window, from our own
    snapshots. Steps where the count jumps (a borrow or a repay) are left out. None if too little of the window is covered."""
    hist = CTX.get("hist") or []
    if len(hist) < 3:
        return None
    t1, prev, lg, secs = hist[-1][0], None, 0.0, 0.0
    for t, m in hist:
        if (t1 - t).total_seconds() > hours * 3600:
            continue
        x = m.get(pid)
        if not x or not x.get("da"):
            prev = None
            continue
        if prev:
            dt = (t - prev[0]).total_seconds()
            r = x["da"] / prev[1] - 1
            # the wallet data refreshes a debt figure in jumps (flat for hours, then a catch-up), so judge a step only by its size:
            # interest is at most a few hundredths of a percent per day, a borrow or a repay is far larger
            if 0 < dt <= 48 * 3600 and -2e-5 <= r <= 0.0003 + 0.6 * dt / 31557600.0:
                lg += math.log(1 + r)
                secs += dt
        prev = (t, x["da"])
    if secs < 0.7 * hours * 3600:
        return None
    return (math.exp(lg * 31557600.0 / secs) - 1) * 100


def measured_price_growth(pid, days):
    """Annualised growth of the collateral token's price (the wallet data's price) over the trailing window."""
    hist = CTX.get("hist") or []
    if len(hist) < 3:
        return None
    s1 = hist[-1]
    s0 = _at(hist[:-1], s1[0] - timedelta(days=days), tol_h=12)
    a, b = (s0[1].get(pid) if s0 else None), s1[1].get(pid)
    if not a or not b or not a.get("cp") or not b.get("cp"):
        return None
    yrs = (s1[0] - s0[0]).total_seconds() / 31557600.0
    if yrs < 0.6 * days / 365.25:
        return None
    return ((b["cp"] / a["cp"]) ** (1 / yrs) - 1) * 100


def _reading_fresh(key):
    r = (CTX.get("readings") or {}).get(key)
    try:
        return (NOW - datetime.fromisoformat(r["ts"].replace("Z", "+00:00"))).total_seconds() / 60 <= PAGE_RATE_MAX_MIN
    except Exception:  # noqa: BLE001
        return False


def _borrow_then(pid, hours):
    ah = (APYH.get(pid) or {}).get("bor") or []
    if not ah:
        return None
    v = _interp(ah, (NOW - timedelta(hours=hours)).timestamp())
    return None if v is None else v * 100


YZP_LOG = MON / "cache" / "yzprime_px.jsonl"
EULER_KEY = "pos:euler-monad-yzprime-usdc"


def log_yzprime(readings):
    """Euler's page shows yzPrime collateral in USD and in tokens: USD / tokens is yzPrime's price. Appended each new reading."""
    r = readings.get(EULER_KEY)
    v = (r or {}).get("values") or {}
    usd, tok = f(v.get("collateral_usd")), f(v.get("collateral_tokens"))
    if not (r and usd and tok):
        return
    YZP_LOG.parent.mkdir(parents=True, exist_ok=True)
    have = set()
    try:
        have = {json.loads(l)["ts"] for l in open(YZP_LOG) if l.strip()}
    except Exception:  # noqa: BLE001
        pass
    if r["ts"] not in have:
        with open(YZP_LOG, "a") as fh:
            fh.write(json.dumps({"ts": r["ts"], "px": usd / tok, "tok": tok}) + "\n")


def yzprime_series():
    out = []
    try:
        for l in open(YZP_LOG):
            if l.strip():
                d = json.loads(l)
                out.append((datetime.fromisoformat(d["ts"].replace("Z", "+00:00")), d["px"], d["tok"]))
    except Exception:  # noqa: BLE001
        pass
    return sorted(out)


def euler_carry(hist, pid, net):
    """(days_collected, carry_usd, roe_pct) from the Euler-page price log; carry is None until 3 days exist."""
    sr = yzprime_series()
    if len(sr) < 2:
        return 0.0, None, None
    days = (sr[-1][0] - sr[0][0]).total_seconds() / 86400.0
    if days < 3:
        return days, None, None
    gain = sr[-1][2] * (sr[-1][1] - sr[0][1])
    r = reconcile_rows(hist, pid, max(3, int(days)))
    if not r or not net:
        return days, None, None
    carry = gain - r["interest"]
    return days, carry, carry / net * (365.0 / days) * 100


CTX = {}
NO_INCENTIVE_PROTOCOLS = ("Curve LlamaLend", "Morpho", "Kamino", "Loopscale", "Aave V4")   # borrow rate from the protocol API is the rate paid (no reward offsets)


def data_checks(holds, coins):
    """Automatic sanity checks run every refresh: is each number coming from OUR pool and the right coin?"""
    obs, nav = CTX.get("obs") or {}, CTX.get("nav") or {}
    out = [msg for _pid, msg in MATCH_ISSUES]
    for h in holds:
        pid, name = h["id"], "%s %s %s/%s" % (h["protocol"], h["chain"], h["sup"], h["bor"] or "-")
        if not h.get("bor"):
            continue
        st = STATED.get(pid)
        ours, api = (st[2] if st else None), f((obs.get(pid) or {}).get("borrow_apy"))
        # a rate ABOVE our pool's own rate cannot be explained by incentives: wrong pool
        if api is not None and api * 100 < 60 and ours is not None and ours - api * 100 > 0.75:
            out.append("%s: borrow rate used %.2f%% but the protocol's own data for our pool says %.2f%% (wrong pool?)" % (name, ours, api * 100))
        pg = f((((CTX.get("readings") or {}).get("pos:" + slug(h["id"]))) or {}).get("values", {}).get("borrow_apy"))
        m3 = measured_borrow(pid, 72)
        gross = None if ours is None else ours + (f((obs.get(pid) or {}).get("borrow_reward_apr")) or 0.0) * 100
        if gross is not None and m3 is not None and abs(gross - m3) > max(1.0, 0.25 * m3):
            out.append("%s: borrow rate now is %.2f%% (before rewards) but over the last 3 days the debt actually grew at %.2f%%/yr (measured from our own snapshots)" % (name, gross, m3))
        g14 = measured_price_growth(pid, 14)
        if st and st[1] is not None and g14 is not None and st[1] - g14 > 2.5:
            out.append("%s: yield used is %.2f%% but the price of %s grew at only %.2f%%/yr over the last 14 days (wallet data's price)" % (name, st[1], h["sup"], g14))
        if h["protocol"] in NO_INCENTIVE_PROTOCOLS and api is not None and pg is not None and abs(pg - api * 100) > 0.5 and _reading_fresh("pos:" + slug(h["id"])) \
                and "instant_rate" not in ((((CTX.get("readings") or {}).get("pos:" + slug(h["id"]))) or {}).get("values") or {}):
            out.append("%s: Grokbot's page shows borrow %.2f%% but our pool is at %.2f%%: Grokbot is probably on the old pool's page" % (name, pg, api * 100))
        if ours is None:
            out.append("%s: no borrow rate found for this pool" % name)
        if h["protocol"].startswith("Aave"):   # Aave rows are checked against Aave's own page on every refresh
            pv = (((CTX.get("readings") or {}).get("pos:" + slug(h["id"]))) or {}).get("values") or {}
            if not pv and h["protocol"] == "Aave V4":
                pass        # V4: rates come from Aave's own API for this wallet, bonuses from Merkl
            elif not pv:
                out.append("%s: no Aave page reading from Grokbot, so net value, bonus and borrow rate are unchecked" % name)
            else:
                pb, pn, pd = f(pv.get("supply_apy")), f(pv.get("net_value_usd")), f(pv.get("debt_usd"))
                if pb and (not st or "Aave bonus" not in str(st[4])):
                    out.append("%s: Aave page shows a %.2f%% supply bonus that is NOT in the yield used" % (name, pb))
                if pn and h.get("net") and abs(h["net"] / pn - 1) > 0.015:
                    out.append("%s: net value $%.0f here vs $%.0f on Aave's page" % (name, h["net"], pn))
                if pd and h.get("bor_usd") and abs(h["bor_usd"] / pd - 1) > 0.02:
                    out.append("%s: debt $%.0f here vs $%.0f in Grokbot's reading; Grokbot is reading only one of the debt rows" % (name, h["bor_usd"], pd))
    for sym, c in coins.items():
        n = nav.get(sym)
        if c and c.get("price") and n and abs(c["price"] / n - 1) > 0.03:
            out.append("%s: CoinGecko price $%.4f vs NAV $%.4f (%+.1f%%); wrong coin id, market cap suspect" % (
                sym, c["price"], n, (c["price"] / n - 1) * 100))
    for pid_, o_ in sorted(obs.items()):
        if o_.get("stale_min"):
            out.append("%s: protocol rate fetch failed, showing the last good reading from %d min ago" % (pid_.replace("|", " "), o_["stale_min"]))
    for sy, v in sorted(SIZE.items()):
        n = len(v["src"])
        if n == 0:
            out.append("%s: no size or market-cap source at all, so a collapse in it would go unnoticed" % sy)
        elif n == 1:
            out.append("%s: size comes from one source only (%s)" % (sy, next(iter(v["src"]))))
    for h in CTX.get("raw") or []:
        if h.get("bor") and h["id"] not in STATED:
            out.append("%s %s %s/%s: in the snapshot but no return computed" % (h["protocol"], h["chain"], h["sup"], h["bor"]))
    return out


def _short_src(src):
    """Where the collateral yield came from, in a few words."""
    s = str(src or "")
    for k, v in (("realised", "14d realised"), ("Aave bonus", "issuer + Aave bonus"), ("issuer page", "issuer page"), ("fund page", "typed from fund page"),
                 ("yieldz", "yieldz"), ("lending page", "lending page"), ("Pendle", "fixed to maturity"), ("Euler", "Euler page")):
        if k in s:
            return v
    return s[:30]


def dashboard_page(holds, hist, readings, coins, tiles, snap_ts, age_h):
    e = html.escape
    rows, counts, earned_tot = [], {"Known": 0, "On track": 0, "Below expected": 0, "Losing": 0, "Too new": 0, "No price": 0}, 0.0
    order = {"Losing": 0, "Below expected": 1, "No price": 2, "Too new": 3, "Known": 4, "On track": 5}
    for h in holds:
        pid = h["id"]
        st = STATED.get(pid)
        ln = st[0] if st else None
        r = reconcile_rows(hist, pid, 14) or reconcile_rows(hist, pid, 7)
        if not h.get("bor"):
            continue
        carry = None if not r else r["col_gain"] - r["interest"]
        roe = None if not r else r["roe_ex"]
        euler_note = None
        if h["protocol"] == "Euler":
            dd, carry, roe = euler_carry(hist, pid, h["net"])
            r = {"span": dd} if carry is not None else None
            euler_note = dd
        sr = sampled_return(hist, pid, 7) if h["protocol"] != "Euler" else None
        if sr:
            roe = sr["roe"]
        if h["protocol"] == "Euler" and carry is None:
            verdict = "No price"
        elif sr:
            verdict = "Losing" if roe < 0 else "Below expected" if (ln is not None and roe < ln - 4) else "On track"
        elif r is None:
            # position resized recently, but the token's own return is known: use it with the average borrow rate of the last 14d
            ah = (APYH.get(pid) or {}).get("bor") or []
            cut = (NOW - timedelta(days=14)).timestamp()
            bs = [v * 100 for t, v in ah if t >= cut]
            b_avg = (sum(bs) / len(bs)) if bs else (st[2] if st else None)
            Lh = st[3] if st else None
            sup_k = st[1] if st else None
            if Lh and sup_k is not None and b_avg is not None:
                roe = Lh * sup_k - (Lh - 1) * b_avg
                carry = None
                verdict = "Known" if roe > 0 else "Losing"
            else:
                verdict = "Too new"
        elif carry < 0:
            verdict = "Losing"
        elif ln is not None and roe < ln - 4:
            verdict = "Below expected"
        else:
            verdict = "On track"
        counts[verdict] += 1
        if carry is not None and verdict != "No price":
            earned_tot += carry
        cls = {"Losing": "dn", "Below expected": "warn", "On track": "up", "Known": "up"}.get(verdict, "mut")
        label = {"Known": "Positive (from the token's own return)", "No price": "Collecting Euler prices (%.1f of 3 days)" % (euler_note or 0.0), "Too new": "Too new to judge"}.get(verdict, verdict)
        bnow = st[2] if st and st[2] is not None else None
        b24, b7 = measured_borrow(pid, 72), measured_borrow(pid, 168)
        jump = ""
        _ob = (CTX.get("obs") or {}).get(pid) or {}
        _rw = (f(_ob.get("borrow_reward_apr")) or 0.0) * 100
        if bnow is not None and b24 is not None and abs(bnow + _rw - b24) > max(1.0, 0.25 * b24):
            jump = '<span class="dn"> rate now differs from what was charged over 3 days</span>'
        _pv = (((CTX.get("readings") or {}).get("pos:" + slug(pid))) or {}).get("values") or {}
        if f(_pv.get("instant_rate")) is not None and _reading_fresh("pos:" + slug(pid)):
            _rw = f(_pv.get("reward_apr")) or 0.0
            jump += '<div class="mut s">Morpho page, market rate before reward: now %s%% &middot; 24h avg %s%% &middot; 7d avg %s%%%s</div>' % (
                _pv.get("instant_rate"), _pv.get("avg_24h"), _pv.get("avg_7d"), (" &middot; reward to borrowers %.2f%%" % _rw) if _rw else "")
        elif _rw and bnow is not None:
            jump += '<div class="mut s">market rate %.2f%% less %.2f%% reward paid to borrowers</div>' % (bnow + _rw, _rw)
        spread = (st[1] - bnow) if st and st[1] is not None and bnow is not None else None
        hf = h.get("health")
        hc = "dn" if hf and hf < HF_CRIT else "warn" if hf and hf < HF_WARN else ""
        cp = CURVE_POS.get(pid)
        if cp:
            hc = "dn" if cp["soft_liq"] else "warn" if (cp["dist_pct"] or 9) < 1.0 else ""
            hf = "%.2f%% <div class=\"mut s\">Curve; %s to band</div>" % (cp["health_pct"], "-" if cp["dist_pct"] is None else "%.2f%%" % cp["dist_pct"])
        fp1 = lambda x: "-" if x is None else "%.1f%%" % x
        rows.append((order[verdict], -(h["net"] or 0), "<tr><td>%s %s<div class=\"mut s\">%s / %s</div></td><td>%s</td><td><b>%s</b>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                     "<td class=\"%s\"><b>%s</b></td><td>%s<div class=\"mut s\">%s</div></td><td>%s<div class=\"mut s\">actually charged (debt growth): 3d %s &middot; 7d %s</div>%s</td><td class=\"%s\"><b>%s</b></td><td class=\"%s\">%s</td></tr>" % (
            e(h["protocol"]), e(h["chain"]), e(str(h["sup"])), e(str(h["bor"] or "-")), _usd(h["net"]),
            "-" if carry is None else "{:+,.0f}".format(carry), "" if r is None else '<div class="mut s">%.0f days</div>' % r["span"],
            ledger_cell(pid, 7), ledger_cell(pid, 30), fp1(ln), fp1(roe) + ('<div class="mut s">%d samples &middot; avg yield %.1f%% &middot; avg borrow %.1f%% &middot; avg L %.1fx%s</div>' % (sr["n"], sr["y"], sr["b"], sr["L"], (" &middot; yield includes %.2f%% Aave bonus" % sr["bonus"]) if sr.get("bonus") else "") if sr else ""), cls, label, fp1(st[1] if st else None), e(_short_src(st[4] if st else "")),
            fp1(bnow), fp1(b24), fp1(b7), jump, "up" if spread is not None and spread > 0 else "dn" if spread is not None else "mut",
            "-" if spread is None else "%+.1f" % spread, hc, hf if hf else "-")))
    rows.sort(key=lambda x: (x[0], x[1]))
    summary = ('<div class="tiles"><div class="tile"><div class="k">Making money</div><div class="v up">%d</div></div>'
               '<div class="tile"><div class="k">Below expected</div><div class="v warn">%d</div></div>'
               '<div class="tile"><div class="k">Losing</div><div class="v dn">%d</div></div>'
               '<div class="tile"><div class="k">Earned, last 14d (carry)</div><div class="v">%s</div></div>'
               '<div class="tile"><div class="k">Earned 7d (real $, moves excluded)</div><div class="v %s">%s</div></div>'
               '<div class="tile"><div class="k">Earned 30d (real $)</div><div class="v %s">%s</div></div>'
               '<div class="tile"><div class="k">Money moved in/out, 7d</div><div class="v">%s</div></div></div>' % (
                   counts["On track"] + counts["Known"], counts["Below expected"], counts["Losing"], "{:+,.0f}".format(earned_tot),
                   *_ledger_tiles()))
    pos = ('<h2>Where am I making money?</h2><div class="tblw"><table><tr><th>Position</th><th>Net value</th><th>Earned $ (collateral gain minus interest)</th><th>Earned 7d (real $)</th><th>Earned 30d (real $)</th>'
           '<th>Expected return (stated APYs)</th><th>Actual return (7d, averaged samples)</th><th>Verdict</th><th>Collateral yield now</th><th>Borrow rate now</th><th>Spread</th><th>Health</th></tr>'
           + "".join(r[2] for r in rows) + '</table></div>'
           '<p class="note">Expected = L x collateral yield - (L-1) x borrow rate from today\'s pages. Actual = the average over the last 7 days of L x collateral yield - (L-1) x borrow rate, sampled every 3 hours (our own samples of the borrow rate for our pool, yieldz history of the token yield, our leverage at that time). No price marks. "Earned $" is the realised collateral gain minus interest at NAV. Below expected = more than 4 points short. A borrow rate flags when it rises 1 point in 24h or 2 points in 7d.</p>')

    pos += BONUS.table(CTX.get("hist_end") or NOW)

    def money(x):
        return "-" if x is None else ("$%.2fB" % (x / 1e9) if x >= 1e9 else "$%.0fM" % (x / 1e6) if x >= 1e6 else "$%.0fK" % (x / 1e3))
    crow, seen = [], set()
    for h in holds:
        sy = str(h["sup"])
        if sy in seen or sy in ("-", "None") or not h.get("bor"):
            continue
        seen.add(sy)
        c = coins.get(sy)
        tv = f(((readings.get("yield:" + sy) or {}).get("values") or {}).get("tvl_usd"))
        if c and c.get("mcap"):
            ch24, ch7 = c.get("ch24"), c.get("ch7d")
            fl = ""
            if ch24 is not None and ch24 <= -3:
                fl = '<span class="dn"> falling</span>'
            elif ch24 is not None and ch24 >= 25:
                fl = '<span class="warn"> big jump</span>'
            if c["mcap"] < SMALL_CAP:
                fl += '<span class="warn"> small (&lt;$100M)</span>'
            crow.append((c["mcap"], "<tr><td>%s</td><td>$%.4f</td><td><b>%s</b></td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                e(sy), c["price"], money(c["mcap"]), "-" if ch24 is None else "%+.1f%%" % ch24, "-" if ch7 is None else "%+.1f%%" % ch7, "market cap" + fl)))
        else:
            crow.append((tv or 0, "<tr><td>%s</td><td>-</td><td><b>%s</b></td><td>-</td><td>-</td><td class=\"mut\">%s</td></tr>" % (
                e(sy), money(tv), ("AUM from issuer page (no market cap listed)" + ('<span class="warn"> small (&lt;$100M)</span>' if tv and tv < SMALL_CAP else "")) if tv else "no market cap or AUM source yet")))
    crow.sort(key=lambda x: -x[0])
    mc = ('<h2>Collateral coins: market cap</h2><div class="tblw"><table><tr><th>Coin</th><th>Price</th><th>Market cap / AUM</th><th>24h</th><th>7d</th><th>Source</th></tr>'
          + "".join(r[1] for r in crow) + '</table></div><p class="note">A coin whose market cap falls 3% or more in a day is flagged (usually a sign to leave). Full history is on the Collateral tab.</p>')
    dc = data_checks(holds, coins)
    chk = ('<h2>Data checks</h2><ul class="alerts">' + ("".join('<li class="warn">%s</li>' % e(m) for m in dc) if dc else
           '<li class="ok">All numbers matched to our own pools and the right coins.</li>') + '</ul>'
           '<p class="note">Run on every refresh: each rate must come from our exact pool, each coin price must agree with its NAV, every borrow position must have a computed return.</p>')
    body = tiles + summary + chk + pos + size_table_html(SIZE, CTX.get("series") or []) + mc + '<p class="note">More detail (all APYs, Rabby vs NAV, history): see Details, Reconcile, Value over time.</p>'
    (ROOT / "docs" / "monitor.html").write_text(_page("monitor.html", "Dashboard", body, snap_ts, age_h))


def reconcile_rows(hist, pid, days):
    """Realised accumulation of one position over the trailing window, from snapshots at NAV basis.
    Token counts are constant unless the position was resized, so the gain is exactly: collateral tokens x change in NAV
    minus debt interest (growth in debt tokens) minus any change in the debt token's price. Resizes restart the window."""
    pts = [(t, m[pid]) for t, m in hist if pid in m and m[pid].get("ca") and m[pid].get("cp")]
    if len(pts) < 2:
        return None
    end_t, end = pts[-1]
    start_i = 0
    for i in range(len(pts) - 1, 0, -1):
        a, b = pts[i - 1][1], pts[i][1]
        if abs(b["ca"] / a["ca"] - 1) > 0.003 or (a["da"] and abs(b["da"] / a["da"] - 1) > 0.004):
            start_i = i      # resized here, window starts from this snapshot
            break
    want = end_t - timedelta(days=days)
    cand = [i for i, (t, _) in enumerate(pts) if t <= want and i >= start_i]
    i0 = cand[-1] if cand else start_i
    t0, st = pts[i0]
    span = (end_t - t0).total_seconds() / 86400.0
    if span < 3 or not st["cp"] or not st["da"] or not st["dp"] or not st["net"]:
        return None
    ann = 365.0 / span
    col_gain = st["ca"] * (end["cp"] - st["cp"])
    interest = (end["da"] - st["da"]) * st["dp"]
    dpx = end["da"] * (end["dp"] - st["dp"])
    d_net = end["net"] - st["net"]
    return {"span": span, "resized": start_i > 0 and i0 == start_i and not cand,
            "sup_real": ((end["cp"] / st["cp"]) ** ann - 1) * 100, "bor_real": ((end["da"] / st["da"]) ** ann - 1) * 100,
            "col_gain": col_gain, "interest": interest, "dpx": dpx, "d_net": d_net, "net0": st["net"],
            "roe_real": (d_net / st["net"]) * ann * 100, "roe_ex": ((col_gain - interest) / st["net"]) * ann * 100}


def sampled_return(hist, pid, days=7, step_h=3):
    """The measured way: every step_h hours in the window take the borrow rate (our own samples of the protocol's rate for our pool,
    else yieldz's history), the collateral token's yield (yieldz history) and our leverage then; the loop return at that moment is
    L*yield - (L-1)*borrow. Average over the window. No price marks involved. Returns {"roe","n","L","y","b"} or None."""
    ah = APYH.get(pid) or {}
    bor = list(ah.get("bor") or [])
    for r_ in CTX.get("series") or []:
        v = ((r_.get("obs") or {}).get(pid) or {}).get("borrow_apy")
        if v is not None:
            try:
                bor.append((datetime.fromisoformat(r_["ts"]).timestamp(), v))
            except Exception:  # noqa: BLE001
                pass
    bor = sorted(set(bor))
    sup = sorted(set(ah.get("sup") or []))
    st = STATED.get(pid)
    if not hist or not (bor or (st and st[2] is not None)):
        return None
    t1 = hist[-1][0]
    bonus = 0.0
    if pid.startswith("Aave"):   # what Aave's page shows on the supply row today (Grokbot); applied to the whole window
        bonus = f((((CTX.get("readings") or {}).get("pos:" + slug(pid)) or {}).get("values") or {}).get("supply_apy")) or 0.0
    tot, n, Ls, ys, bs = 0.0, 0, [], [], []
    for k in range(days * 24 // step_h + 1):
        t = t1 - timedelta(hours=k * step_h)
        snap = _at(hist, t, tol_h=6)
        x = snap[1].get(pid) if snap else None
        if not x or not x.get("net") or x["net"] <= 0 or not x.get("da"):
            continue
        L = (x["net"] + x["da"] * x["dp"]) / x["net"]
        b = _interp(bor, t.timestamp()) if bor else None
        y = _interp(sup, t.timestamp()) if sup else None
        b = b * 100 if b is not None else (st[2] if st else None)
        y = (y * 100 + bonus) if y is not None else (st[1] if st else None)   # st[1] already includes the bonus
        if b is None or y is None:
            continue
        tot += L * y - (L - 1) * b
        n += 1
        Ls.append(L); ys.append(y); bs.append(b)
    if n < 6:
        return None
    return {"roe": tot / n, "n": n, "L": sum(Ls) / n, "y": sum(ys) / n, "b": sum(bs) / n, "bonus": bonus}


def window_return(hist, pid, days, min_span):
    """Realised carry over a trailing window at NAV prices: (collateral tokens x change in NAV - interest) / equity, annualised.
    A resize inside the window restarts it at the resize (flagged). None if the window is shorter than min_span days."""
    pts = [(t, m[pid]) for t, m in hist if pid in m and m[pid].get("ca") and m[pid].get("cp")]
    if len(pts) < 2:
        return None
    end_t, end = pts[-1]
    start_i = 0
    for i in range(len(pts) - 1, 0, -1):
        a, b = pts[i - 1][1], pts[i][1]
        if abs(b["ca"] / a["ca"] - 1) > 0.003 or (a["da"] and abs(b["da"] / a["da"] - 1) > 0.004):
            start_i = i
            break
    want = end_t - timedelta(days=days)
    cand = [i for i, (t, _) in enumerate(pts) if t <= want and i >= start_i]
    i0 = cand[-1] if cand else start_i
    t0, st = pts[i0]
    span = (end_t - t0).total_seconds() / 86400.0
    if span < min_span or not st["da"] or not st["dp"] or not st["net"]:
        return None
    carry = st["ca"] * (end["cp"] - st["cp"]) - (end["da"] - st["da"]) * st["dp"]
    return {"roe": carry / st["net"] * (365.0 / span) * 100, "span": span, "resized": not cand, "carry": carry}


def _wcell(w, days):
    if not w:
        return '<td class="mut">-</td>'
    cls = "up" if w["roe"] > 0 else "dn"
    note = ("since resize, %.1fd" % w["span"]) if w["resized"] else ("%dd" % days if days > 1 else "24h")
    return '<td class="%s"><b>%.1f%%</b><div class="mut s">%s &middot; %s$%s</div></td>' % (
        cls, w["roe"], note, "+" if w["carry"] >= 0 else "-", "{:,.0f}".format(abs(w["carry"])))


def reconcile_page(holds, hist, snap_ts, age_h):
    rows = []
    for h in holds:
        st = STATED.get(h["id"])
        for days in (7, 14):
            r = reconcile_rows(hist, h["id"], days)
            if not r:
                continue
            sup_s, bor_s, ln, L = (st[1], st[2], st[0], st[3]) if st else (None, None, None, None)
            gap = None if ln is None else r["roe_ex"] - ln

            def pc(x, nd=1):
                return "-" if x is None else "%.*f%%" % (nd, x)
            cls = "" if gap is None else ("dn" if abs(gap) > 10 else "warn" if abs(gap) > 4 else "up")
            rows.append("<tr><td>%s %s<div class=\"mut s\">%s / %s</div></td><td>%dd%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                        "<td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td class=\"%s\">%s</td></tr>" % (
                html.escape(h["protocol"]), html.escape(h["chain"]), html.escape(str(h["sup"])), html.escape(str(h["bor"] or "-")),
                days, " (%.1fd since resize)" % r["span"] if r["span"] < days - 0.6 else "",
                pc(r["sup_real"]), pc(sup_s), pc(r["bor_real"]), pc(bor_s),
                "{:+,.0f}".format(r["col_gain"]), "{:+,.0f}".format(-r["interest"]), "{:+,.0f}".format(-r["dpx"]),
                "{:+,.0f}".format(r["d_net"]), pc(r["roe_real"]), pc(r["roe_ex"]), cls, "-" if gap is None else "%+.1f pts" % gap))
    body = ('<h2>Is the value we accumulate what the APYs say?</h2><div class="tblw"><table><tr><th>Position</th><th>Window</th>'
            '<th>Collateral gained (realised APY)</th><th>Stated collateral yield</th><th>Debt grew (realised APY)</th><th>Stated borrow</th>'
            '<th>Collateral gain $</th><th>Interest $</th><th>Debt price $</th><th>Net change $</th><th>Realised ROE (all-in)</th><th>Carry earned (collateral gain minus interest) as ROE</th><th>Excl. minus stated</th></tr>'
            + "".join(rows) + '</table></div>'
            '<p class="note">Computed only from our own snapshots at NAV: collateral tokens x change in NAV, debt tokens x their growth. '
            'A position that was resized restarts its window. Realised minus stated shows where the APYs we quote are not what the tokens actually delivered '
            '(a gap above 4 points is amber, above 10 red). Stated = the loop net APY on the Overview.</p>')
    (ROOT / "docs" / "reconcile.html").write_text(_page("reconcile.html", "Reconcile", body, snap_ts, age_h))


# ================================================================= Grokbot job list, regenerated from the current positions
GROK_AAVE = {"Ethereum": "proto_horizon_v3", "Mantle": "proto_mantle_v3", "Monad": "proto_monad_v3", "Plasma": "proto_plasma_v3", "Base": "proto_base_v3"}
GROK_FLUID = {"Ethereum": 1, "Arbitrum": 42161, "Plasma": 9745, "Base": 8453}


def grokbot_jobs(holds):
    """docs/grokbot_jobs.json: the pages Grokbot must read, built from the positions in the latest snapshot, so a new,
    resized or closed position changes Grokbot's list on the next run without anyone editing its instructions."""
    jobs = []
    for h in holds:
        if h["protocol"] == "Wallet":
            continue
        pr, ch, url, how = h["protocol"], h["chain"], "", ""
        if pr == "Aave V3" and ch in GROK_AAVE:
            url = "https://app.aave.com/dashboard/?marketName=" + GROK_AAVE[ch]
        elif pr == "Aave V4":
            url, how = "https://app.aave.com/", "switch to Aave V4, open the dashboard for the watched wallet"
        elif pr == "Fluid" and ch in GROK_FLUID:
            url, how = "https://fluid.io/%d/borrowing" % GROK_FLUID[ch], "open the wallet's own position (%s/%s), not the vault overview" % (h["sup"], h["bor"])
        elif pr == "Morpho":
            url = "https://app.morpho.org/portfolio/" + WALLET
        elif pr == "Curve LlamaLend" and h.get("poolId"):
            url = "https://www.curve.finance/lend/ethereum/markets/" + h["poolId"]
        elif pr == "Kamino":
            url = "https://kamino.com/home"
        elif pr == "Loopscale":
            url, how = "https://app.loopscale.com/", "portfolio / loans for the Solana wallet"
        elif pr == "Pendle V2":
            url = "https://app.pendle.finance/trade/dashboard"
        debts = [t for t, _a in (h.get("bors") or [])]
        fields = ["net_value_usd", "collateral_usd", "debt_usd", "health", "supply_apy", "borrow_apy"] if debts else ["net_value_usd", "implied_apy", "pt_price"]
        jobs.append({"key": "pos:" + slug(h["id"]), "protocol": pr, "chain": ch, "collateral": h["sup"], "debts": debts,
                     "url": url, "how": how, "fields": fields, "expect_net_usd": round(h.get("net") or 0),
                     "per_debt": bool(len(debts) > 1)})
    out = {"generated": NOW.isoformat(timespec="seconds"), "every_minutes": 10,
           "rules": ["read the page in the browser, never an API", "debt_usd = ALL debt rows added up",
                     "when per_debt is true also post values.debts = {SYMBOL: {\"amount\": n, \"apy\": pct}} for every debt row and borrow_apy = the blended rate the page shows",
                     "supply_apy = the supply ROW (Aave bonus), not the header", "a key not in this list is closed: stop reading it"],
           "positions": jobs,
           "yields": sorted({h["sup"] for h in holds if h.get("sup") and h["protocol"] != "Wallet" and not str(h["sup"]).startswith("PT-") and h["sup"] not in ("USDC", "USDai")})}
    for d_ in (ROOT / "docs", ROOT):
        try:
            json.dump(out, open(d_ / "grokbot_jobs.json", "w"), indent=1)
        except Exception as e:  # noqa: BLE001
            print("grokbot jobs write failed", e, file=sys.stderr)
    return out


# ================================================================= ledger: real dollars earned, money moved, reconciled to the total
LEDGER = {}


def _vnav_cached(sym):
    try:
        return sorted((float(k), v) for k, v in json.load(open(MON / "cache" / ("vnav_%s.json" % sym))).items())
    except Exception:  # noqa: BLE001
        return []


def _ledger_state(d, t, vn):
    """{pid: {"sup": {token: (amount, usd)}, "bor": {token: (amount, usd valued by the stablecoin rule)}, "net": x}} for one snapshot."""
    out = {}
    for x in _with_wallet(d):
        if x.get("protocol") == "Merkl":
            # claimable rewards: income as they build up; a claim moves them to the wallet (a move, not a loss)
            for q in x.get("supplied") or []:
                e_ = out.setdefault("Rewards|%s|%s|-" % (x.get("chain"), q["token"]), {"sup": {}, "bor": {}, "net": 0.0})
                a0, u0 = e_["sup"].get(q["token"], (0.0, 0.0))
                e_["sup"][q["token"]] = (a0 + q["amount"], u0 + q["usd"])
                e_["net"] += q["usd"]
            continue
        sup = sorted(x.get("supplied") or [], key=lambda q: -q["usd"])
        bor = sorted(x.get("borrowed") or [], key=lambda q: -q["usd"])
        pid = pos_id(x, sup, bor)
        e_ = out.setdefault(pid, {"sup": {}, "bor": {}, "net": 0.0})
        for q in sup:
            usd = q["usd"]
            if q["token"] in vn and q["amount"]:
                r = _interp(vn[q["token"]], t.timestamp())
                if r:
                    usd = q["amount"] * r            # real on-chain redemption rate, not Rabby's rounded mark
            a0, u0 = e_["sup"].get(q["token"], (0.0, 0.0))
            e_["sup"][q["token"]] = (a0 + q["amount"], u0 + usd)
            e_["net"] += usd
        for q in bor:
            usd = q["usd"]
            if q["token"] in STABLE_DEBT and q["amount"] and usd / q["amount"] >= 0.9975:
                usd = q["amount"] * 1.0              # standing rule: stablecoin debt is $1 at or above 0.9975
            a0, u0 = e_["bor"].get(q["token"], (0.0, 0.0))
            e_["bor"][q["token"]] = (a0 + q["amount"], u0 + usd)
            e_["net"] -= usd
    return out


def _ledger_resized(a, b):
    if set(a["sup"]) != set(b["sup"]) or {k for k, v in a["bor"].items() if v[0] > 50} != {k for k, v in b["bor"].items() if v[0] > 50}:
        return True
    for k, (x, _u) in a["sup"].items():
        y = b["sup"].get(k, (0, 0))[0]
        if x and abs(y / x - 1) > 0.003:
            return True
    for k, (x, _u) in a["bor"].items():
        y = b["bor"].get(k, (0, 0))[0]
        if x > 50 and abs(y / x - 1) > 0.004:
            return True
    return False


def _ledger_earned(a, b, gap_h):
    """Dollars a position earned between two snapshots, token by token: the price change on what was already there, plus growth
    small enough to be interest. Any other change in a token count is money moved in or out, however small, not a gain or a loss."""
    lim = 0.0003 + 0.6 * gap_h / 8766.0        # the wallet data books interest in jumps, so allow a few hours' worth at once
    e_ = 0.0
    for side, sg in (("sup", 1), ("bor", -1)):
        for tk, (q0, u0) in a[side].items():
            q1, u1 = b[side].get(tk, (0.0, 0.0))
            if not q0:
                continue
            p0, p1 = u0 / q0, (u1 / q1 if q1 else u0 / q0)
            e_ += sg * q0 * (p1 - p0)
            if q1 and -2e-5 <= q1 / q0 - 1 <= lim:
                e_ += sg * (q1 - q0) * p1
    return e_


def build_ledger(days=35):
    """Chain-link every pair of consecutive snapshots. Per position the gain is its change in net value while its token counts did
    not change (so only price/NAV moves and interest, valued at NAV and the stablecoin rule); any change in token counts, a new or a closed
    position, or a change in the idle wallet is MOVEMENT. total change = earned + movement, exactly."""
    files = sorted(SNAPS.glob("2*.json"))
    vn = {k: _vnav_cached(k) for k in VAULT_NAV}
    cut = NOW - timedelta(days=days)
    snaps = []
    for fp in files:
        try:
            t = datetime.strptime(fp.name[:19], "%Y-%m-%dT%H-%M-%S").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if t < cut:
            continue
        try:
            d = json.load(open(fp))
        except Exception:  # noqa: BLE001
            continue
        st = _ledger_state(d, t, vn)
        snaps.append((t, st, sum(v["net"] for v in st.values()), d.get("reportedTotal")))
    ivs = []
    for (t0, a, tot0, _r0), (t1, b, tot1, _r1) in zip(snaps, snaps[1:]):
        gap_h = (t1 - t0).total_seconds() / 3600.0
        earned, moved, det = {}, {}, []
        for pid in sorted(set(a) | set(b)):
            x, y = a.get(pid), b.get(pid)
            n0, n1 = (x["net"] if x else 0.0), (y["net"] if y else 0.0)
            if pid.startswith("Rewards|"):
                continue      # second pass below
            if x and y and gap_h <= 30 and not pid.startswith("Wallet"):
                earned[pid] = _ledger_earned(x, y, gap_h)
                mv_ = n1 - n0 - earned[pid]
                if abs(mv_) > 0.01:
                    moved[pid] = mv_
                    if abs(mv_) >= 150:
                        det.append((pid, mv_))
            else:
                moved[pid] = n1 - n0
                if abs(n1 - n0) >= 150:
                    det.append((pid, n1 - n0))
        # claimable rewards inside the snapshots: bonuses are counted from Merkl instead; their change is kept only for the check
        rw = sum((b[k]["net"] if k in b else 0.0) - (a[k]["net"] if k in a else 0.0) for k in set(a) | set(b) if k.startswith("Rewards|"))
        r0_, r1_ = _r0, _r1
        gd = ((tot1 - r1_) - (tot0 - r0_)) if (r0_ and r1_) else 0.0     # change in what our snapshot saw vs what Rabby's total says
        ivs.append({"t0": t0, "t1": t1, "gap_h": gap_h, "rw": rw, "earned": earned, "moved": moved, "det": det,
                    "e": sum(earned.values()), "m": sum(moved.values()) - gd, "gd": gd, "tot0": tot0, "tot1": tot1})
    res = {"end": snaps[-1][0] if snaps else None, "windows": {}, "pos": {}, "moves": [], "total_now": snaps[-1][2] if snaps else None}
    if not snaps:
        return res
    end = snaps[-1][0]
    rep = [(t, r) for t, _s, _tot, r in snaps if r]
    for w in (1, 7, 30):
        sel = [i for i in ivs if i["t1"] > end - timedelta(days=w)]
        if not sel:
            continue
        r0 = [r for t, r in rep if t <= end - timedelta(days=w)]
        r1 = rep[-1][1] if rep else None
        gap = sum(i["gap_h"] for i in sel if i["gap_h"] > 30)
        res["windows"][w] = {"earned": sum(i["e"] for i in sel), "moved": sum(i["m"] for i in sel), "gapchg": sum(i["gd"] for i in sel),
                              "delta": sel[-1]["tot1"] - sel[0]["tot0"],
                              "from": sel[0]["t0"], "gap_h": gap, "reported_delta": (r1 - r0[-1]) if (r0 and r1) else None}
        per = {}
        for i in sel:
            for pid, v in i["earned"].items():
                e_ = per.setdefault(pid, {"e": 0.0, "h": 0.0, "eq": 0.0})
                e_["e"] += v
                e_["h"] += i["gap_h"]
                e_["eq"] += (snaps[0][1].get(pid, {}).get("net", 0.0) if False else 0.0)
        res["windows"][w]["per"] = per
    # average equity per position (for annualised %), from the same intervals
    eqmap = {}
    st_by_t = {t: st for t, st, _tot, _r in snaps}
    for w in (1, 7, 30):
        W_ = res["windows"].get(w)
        if not W_:
            continue
        for i in [i for i in ivs if i["t1"] > end - timedelta(days=w)]:
            a = st_by_t.get(i["t0"]) or {}
            for pid in i["earned"]:
                e_ = W_["per"].setdefault(pid, {"e": 0.0, "h": 0.0, "eq": 0.0})
                e_["eq"] += max((a.get(pid) or {}).get("net", 0.0), 0.0) * i["gap_h"]
                e_["hrs"] = e_.get("hrs", 0.0) + i["gap_h"]
    days_ = [0.0] * 30
    for i in ivs:
        k = int((end - i["t1"]).total_seconds() // 86400)
        if 0 <= k < 30:
            days_[k] += i["e"]
    res["daily"] = [(end - timedelta(days=k), days_[k] + BONUS.window(end - timedelta(days=k), 1)[0]) for k in range(29, -1, -1)]
    for w, W_ in res["windows"].items():
        bt, bper, bcl = BONUS.window(end, w)
        rw = sum(i["rw"] for i in ivs if i["t1"] > end - timedelta(days=w))
        W_["earned"] += bt            # bonuses as they were earned, claimed or not
        W_["moved"] -= bcl            # a claim lands in the wallet: that is not money added
        W_["bonus"], W_["bonus_adj"] = bt, bt - bcl - rw
        for pid, x in bper.items():
            if pid in (W_.get("per") or {}):
                W_["per"][pid]["e"] += x
    for i in ivs:
        if abs(i["m"]) >= 400 and i["gap_h"] <= 30 and abs(i["gd"]) < 0.8 * abs(i["m"] + i["gd"]) + 1:
            res["moves"].append({"t0": i["t0"], "t1": i["t1"], "moved": i["m"], "det": sorted(i["det"], key=lambda x: -abs(x[1]))[:4]})
    res["moves"] = res["moves"][-40:]
    LEDGER.clear()
    LEDGER.update(res)
    try:
        MON.mkdir(parents=True, exist_ok=True)
        with open(MON / "log" / "ledger-daily.jsonl", "a") as fh:     # one permanent line per run: the running record of earned vs moved
            fh.write(json.dumps({"ts": NOW.isoformat(timespec="seconds"), "total": res["total_now"],
                                 "earned_1d": (res["windows"].get(1) or {}).get("earned"), "earned_7d": (res["windows"].get(7) or {}).get("earned"),
                                 "earned_30d": (res["windows"].get(30) or {}).get("earned"), "moved_7d": (res["windows"].get(7) or {}).get("moved")}) + "\n")
    except Exception as e:  # noqa: BLE001
        print("ledger log failed:", str(e)[:60], file=sys.stderr)
    return res


def _ledger_tiles():
    W_ = LEDGER.get("windows") or {}
    sg = lambda x: "-" if x is None else ("+" if x >= 0 else "-") + "${:,.0f}".format(abs(x))
    e7, e30, m7 = (W_.get(7) or {}).get("earned"), (W_.get(30) or {}).get("earned"), (W_.get(7) or {}).get("moved")
    un = BONUS.open_usd()
    m7s = sg(m7)
    if un:
        m7s += '<div class="mut s" style="font-weight:400">bonuses not claimed yet: $%s</div>' % "{:,.0f}".format(un)
    return ("up" if (e7 or 0) >= 0 else "dn", sg(e7), "up" if (e30 or 0) >= 0 else "dn", sg(e30), m7s)


def ledger_cell(pid, w):
    W_ = (LEDGER.get("windows") or {}).get(w)
    r = ((W_ or {}).get("per") or {}).get(pid)
    if not r or not r.get("hrs") or r["hrs"] < (12 if w == 1 else 24):
        return "-"
    ann = (r["e"] / (r["eq"] / r["hrs"]) * 8760.0 / r["hrs"] * 100) if r["eq"] > 0 else None
    return "{:+,.0f}".format(r["e"]) + ('<div class="mut s">%.1f%%/yr &middot; %.0f d</div>' % (ann, r["hrs"] / 24) if ann is not None else "")


def ledger_page(snap_ts, age_h):
    e = html.escape
    W_ = LEDGER.get("windows") or {}
    sg = lambda x: "-" if x is None else ("+" if x >= 0 else "-") + "${:,.0f}".format(abs(x))
    rows = ""
    for w, lab in ((1, "24 hours"), (7, "7 days"), (30, "30 days")):
        x = W_.get(w)
        if not x:
            continue
        rd = x.get("reported_delta")
        # bonuses count when earned, Rabby's total shows them once claimed: that timing difference is taken out of the check
        resid = (rd - x["earned"] - x["moved"] + x.get("bonus_adj", 0.0)) if rd is not None else None
        rows += ("<tr><td><b>%s</b><div class=\"mut s\">from %s UTC</div></td><td>%s</td><td class=\"%s\"><b>%s</b></td><td>%s</td><td class=\"mut\">%s</td><td class=\"mut\">%s</td></tr>" % (
            lab, x["from"].strftime("%d %b %H:%M"), sg(rd), "up" if x["earned"] >= 0 else "dn", sg(x["earned"]), sg(x["moved"]), sg(x.get("gapchg")),
            ("%s unexplained (price marks)" % sg(resid)) if resid is not None else ""))
    head = ('<h2>Real dollars: what you earned vs what you moved</h2><div class="tblw"><table><tr><th>Window</th><th>Rabby total changed by</th><th>Earned (carry, token yield, NAV moves)</th>'
            '<th>Money moved (in/out, swaps, repositioning)</th><th>Snapshot gap</th><th>Check: Rabby change minus earned minus moved</th></tr>' + rows + '</table></div>'
            '<p class="note">Method: every pair of consecutive snapshots is chained. A position\'s change in value counts as earned only while its token counts did not change; a resize, '
            'a new or closed position, and any change in the idle wallet count as movement. "Snapshot gap" is the part of a change that came from our snapshot missing or double-counting holdings that Rabby\'s total did include '
            '(for example the idle reUSDe, missing until 16 Dec); it is shown separately so it is never mistaken for money you moved. Collateral is valued at the issuer\'s on-chain rate where we have it '
            '(Maple vaults), otherwise at Rabby\'s mark; stablecoin debt at $1 while it trades at or above 0.9975. Gaps over 30 hours in the snapshots are excluded.</p>')
    prow = ""
    for pid, r in sorted(((W_.get(30) or {}).get("per") or {}).items(), key=lambda kv: -abs(kv[1]["e"])):
        if abs(r["e"]) < 5 or pid.startswith("Wallet"):
            continue
        prow += "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (e(pid.replace("|", " / ")), ledger_cell(pid, 1), ledger_cell(pid, 7), ledger_cell(pid, 30))
    pos = ('<h2>Earned per position (only while its size did not change)</h2><div class="tblw"><table><tr><th>Position</th><th>24h</th><th>7d</th><th>30d</th></tr>' + prow + '</table></div>')
    mv = ""
    for m_ in reversed(LEDGER.get("moves") or []):
        mv += "<tr><td>%s &rarr; %s</td><td class=\"%s\"><b>%s</b></td><td class=\"mut s\">%s</td></tr>" % (
            m_["t0"].strftime("%d %b %H:%M"), m_["t1"].strftime("%H:%M"), "up" if m_["moved"] >= 0 else "dn", sg(m_["moved"]),
            e("; ".join("%s %s" % (pid.replace("|", "/"), sg(v)) for pid, v in m_["det"])))
    moves = ('<h2>Movement log (net money moved in an interval, $400 or more)</h2><div class="tblw"><table><tr><th>Interval (UTC)</th><th>Net moved</th><th>Where</th></tr>' + (mv or '<tr><td colspan="3" class="mut">none</td></tr>') + '</table></div>'
             '<p class="note">Positive = money added or positions opened; negative = withdrawn or closed. Swaps between wallet and positions net to about zero; the ledger also keeps a permanent daily line in outputs/monitor/log/ledger-daily.jsonl.</p>')
    (ROOT / "docs" / "ledger.html").write_text(_page("ledger.html", "Ledger", head + pos + moves, snap_ts, age_h))


def fill_stale_obs(holds, obs, series, max_h=6):
    """If a rate fetch failed for a position, reuse its last good reading (up to max_h old) and say so, instead of showing a blank."""
    for h in holds:
        if not h.get("bor") or h["id"] in obs:
            continue
        for r_ in reversed(series[-24:]):
            o = (r_.get("obs") or {}).get(h["id"])
            if not o or o.get("borrow_apy") is None:
                continue
            t0 = o.get("obs_ts") or r_["ts"]
            age = (NOW - datetime.fromisoformat(t0)).total_seconds() / 3600.0
            if age <= max_h:
                obs[h["id"]] = dict(o, obs_ts=t0, stale_min=round(age * 60))
            break
    return obs


def watchdog_alerts(hist):
    al = []
    if hist:
        age = (NOW - hist[-1][0]).total_seconds() / 3600.0
        if age > 1.6:
            al.append({"sev": "critical" if age > 4 else "warn", "key": "stale:snapshot",
                       "msg": "no fresh snapshot for %.1f hours (the Mac may be asleep): every number on the dashboard is that old" % age})
    return al


def _fm(x, sign=False):
    return "n/a" if x is None else ("-" if x < 0 else ("+" if sign else "")) + "$" + ("%.1fk" % (abs(x) / 1e3) if abs(x) >= 1e4 else "{:,.0f}".format(abs(x)))


def _digest_moves():
    """What changed since about 24h ago, position by position, token by token and wallet token by wallet token, so a
    drop in the total can be traced to its cause. Prices are the wallet data's marks."""
    out = {"span_h": None, "positions": [], "tokens": [], "wallet": []}
    hist = CTX.get("hist") or []
    if len(hist) < 2:
        return out
    s1 = hist[-1]
    s0 = _at(hist[:-1], s1[0] - timedelta(hours=24), tol_h=8)
    if not s0:
        return out
    out["span_h"] = round((s1[0] - s0[0]).total_seconds() / 3600, 1)
    tk = {}
    for pid in sorted(set(s0[1]) | set(s1[1])):
        a, b = s0[1].get(pid), s1[1].get(pid)
        pp = pid.split("|")
        name = "%s %s %s/%s" % (pp[0], pp[1], pp[2], pp[3]) if len(pp) > 3 else pid
        na, nb = (a or {}).get("net") or 0.0, (b or {}).get("net") or 0.0
        px_fx = None
        if a and b:
            px_fx = a["ca"] * (b["cp"] - a["cp"]) - a["da"] * (b["dp"] - a["dp"])
            resized = (a["ca"] and abs(b["ca"] / a["ca"] - 1) > 0.003) or (abs(b["da"] - a["da"]) > 50 and a["da"] and abs(b["da"] / a["da"] - 1) > 0.004) \
                or (bool(a["da"]) != bool(b["da"])) or abs((b.get("xs") or 0.0) - (a.get("xs") or 0.0)) > 50
            why = "you moved tokens" if resized else "price and interest"
            if a["ca"] and a["cp"] and b["cp"] and pp[0] != "Wallet":
                t_ = tk.setdefault(pp[2], {"token": pp[2], "price_then": a["cp"], "price_now": b["cp"], "usd_effect": 0.0})
                t_["usd_effect"] += a["ca"] * (b["cp"] - a["cp"])
        else:
            why = "new position" if b else "closed"
        if abs(nb - na) >= 1:
            out["positions"].append({"id": pid, "name": name, "net_then": round(na), "net_now": round(nb), "change": round(nb - na), "why": why,
                                     "price_effect": None if px_fx is None else round(px_fx)})
    out["positions"].sort(key=lambda m_: -abs(m_["change"]))
    for t_ in tk.values():
        t_["change_pct"] = round((t_["price_now"] / t_["price_then"] - 1) * 100, 3)
        t_["usd_effect"] = round(t_["usd_effect"])
        t_["price_then"], t_["price_now"] = round(t_["price_then"], 5), round(t_["price_now"], 5)
    out["tokens"] = sorted(tk.values(), key=lambda t_: -abs(t_["usd_effect"]))
    try:        # idle wallet tokens, straight from the two snapshot files
        def wt(t):
            d = json.load(open(SNAPS / (t.strftime("%Y-%m-%dT%H-%M-%S") + "Z.json")))
            r = {}
            for x in d.get("walletTokens") or []:
                e = r.setdefault(x.get("token"), {"amount": 0.0, "usd": 0.0})
                e["amount"] += x.get("amount") or 0.0
                e["usd"] += x.get("usd") or 0.0
            return r
        w0, w1 = wt(s0[0]), wt(s1[0])
        for sym in sorted(set(w0) | set(w1)):
            x0, x1 = w0.get(sym, {"amount": 0.0, "usd": 0.0}), w1.get(sym, {"amount": 0.0, "usd": 0.0})
            if abs(x1["usd"] - x0["usd"]) >= 1:
                out["wallet"].append({"token": sym, "amount_then": round(x0["amount"], 2), "amount_now": round(x1["amount"], 2),
                                      "usd_then": round(x0["usd"]), "usd_now": round(x1["usd"]), "change": round(x1["usd"] - x0["usd"])})
        out["wallet"].sort(key=lambda m_: -abs(m_["change"]))
    except Exception as e:  # noqa: BLE001
        out["wallet_error"] = str(e)[:80]
    return out


def _chg_tile(label, w, raw, hist):
    """Change tile with money you moved in or out taken out: a withdrawal is not a loss."""
    W_ = (LEDGER.get("windows") or {}).get(w) or {}
    e_, mv = W_.get("earned"), W_.get("moved")
    base = reported_at((hist[-1][0] if hist else NOW) - timedelta(hours=24 * w))
    if e_ is None or not base:
        return f'<div class="tile"><div class="k">{label} change</div><div class="v">{_pc(raw, 2)}</div></div>'
    sub = "earned %s" % _fm(e_, True)
    if mv and abs(mv) >= 100:
        sub += "; you %s %s (not counted)" % ("withdrew" if mv < 0 else "added", _fm(abs(mv)))
    return (f'<div class="tile"><div class="k">{label} change, withdrawals and deposits excluded</div><div class="v">{_pc(e_ / base, 2)}</div>'
            f'<div class="mut s">{sub}</div></div>')


def write_digest(holds, alerts, snap_ts):
    """docs/digest.json: the daily message Grokbot pushes, plus the critical items it should push immediately."""
    W_ = LEDGER.get("windows") or {}
    t0 = (CTX.get("hist_end") or NOW)
    rep_now = reported_at(t0)
    ch, span = {}, {}
    for lab, hrs in (("24h", 24), ("7d", 168)):
        # nearest snapshot to "hrs ago", up to 6h off (the job may have been down); the real span is reported next to it
        tgt = t0 - timedelta(hours=hrs)
        best = min(REPORTED, key=lambda r: abs((r[0] - tgt).total_seconds())) if REPORTED else None
        ok = best is not None and abs((best[0] - tgt).total_seconds()) <= 6 * 3600
        ch[lab] = (rep_now - best[1]) if (rep_now and ok) else None
        span[lab] = round((t0 - best[0]).total_seconds() / 3600, 1) if ok else None
    moves = _digest_moves()
    crit = [a for a in alerts if a["sev"] == "critical"]
    stale = {}
    for a in alerts:
        if a["key"].startswith(("stale:", "pgstale:")):
            grp = a["key"].split(":")[1] if a["key"].startswith("stale:") else "page"
            m_ = re.search(r"is ([\d.]+)(h| min) old", a["msg"])
            age_h = (float(m_.group(1)) / (60.0 if m_.group(2) == " min" else 1.0)) if m_ else 0.0
            g = stale.setdefault(grp, {"count": 0, "oldest_h": 0.0, "keys": []})
            g["count"] += 1
            g["oldest_h"] = round(max(g["oldest_h"], age_h), 1)
            g["keys"].append(a["key"].split(":", 1)[1])
    stale_n = sum(g["count"] for g in stale.values())
    context = [a for a in alerts if a["key"].startswith("size:llama:")]      # protocol-wide TVL: all products, not our token alone
    warn = [a for a in alerts if a["sev"] == "warn" and not a["key"].startswith(("stale:", "pgstale:", "size:llama:"))]
    # when each critical item was first seen (a gap of under 12h does not restart it), so a push can skip ones already sent
    seen_p = MON / "alert_seen.json"
    try:
        seen = json.load(open(seen_p))
    except Exception:  # noqa: BLE001
        seen = {}
    now_ts = time.time()
    for a in crit:
        e = seen.get(a["key"])
        if not e or now_ts - e["last"] > 12 * 3600:
            e = {"first": now_ts}
        e["last"] = now_ts
        seen[a["key"]] = e
    seen = {k: e for k, e in seen.items() if now_ts - e["last"] < 7 * 86400}
    try:
        json.dump(seen, open(seen_p, "w"))
    except Exception:  # noqa: BLE001
        pass
    warn.sort(key=lambda a: (0 if a["key"].startswith(("size", "col", "aum", "stale")) else 1 if "borrow" in a["msg"].lower() else 2 if "health" in a["msg"] else 3))
    rows = []
    for h in holds:
        st = STATED.get(h["id"])
        if h.get("bor") and st and st[0] is not None:
            rows.append((st[0], h))
    rows.sort(key=lambda x: -x[0])
    lines = ["DeFi digest %s UTC" % NOW.strftime("%d %b %H:%M"),
             "Total %s (%s %s, 7d %s)." % (_fm(rep_now), "24h" if not span["24h"] or abs(span["24h"] - 24) < 1.5 else "last %.0fh" % span["24h"],
                                         _fm(ch["24h"], True), _fm(ch["7d"], True)),
             "Earned (real, moves excluded): 24h %s, 7d %s, 30d %s. Money moved 7d %s." % (
                 _fm((W_.get(1) or {}).get("earned"), True), _fm((W_.get(7) or {}).get("earned"), True), _fm((W_.get(30) or {}).get("earned"), True), _fm((W_.get(7) or {}).get("moved"), True))]
    if moves["positions"]:
        big = [m_ for m_ in moves["positions"] if abs(m_["change"]) >= 50][:5]
        if big:
            lines.append("Last %.0fh by position: " % moves["span_h"] + "; ".join("%s %s (%s)" % (m_["name"], _fm(m_["change"], True), m_["why"]) for m_ in big))
    if moves["tokens"]:
        big = [m_ for m_ in moves["tokens"] if abs(m_["usd_effect"]) >= 25][:4]
        if big:
            lines.append("Token prices over that time: " + "; ".join("%s %+.2f%% = %s" % (m_["token"], m_["change_pct"], _fm(m_["usd_effect"], True)) for m_ in big))
    if crit:
        lines.append("CRITICAL (%d): " % len(crit) + " | ".join(a["msg"] for a in crit[:8]) + (" | +%d more" % (len(crit) - 8) if len(crit) > 8 else ""))
    if warn:
        lines.append("Warnings (%d): " % len(warn) + " | ".join(a["msg"] for a in warn[:6]) + (" | +%d more" % (len(warn) - 6) if len(warn) > 6 else ""))
    if context:
        lines.append("Context only (whole protocol, not your token alone): " + " | ".join(a["msg"] for a in context[:3]))
    if rows:
        lines.append("Best now: " + ", ".join("%s/%s %.0f%%" % (h["sup"], h["bor"], v) for v, h in rows[:3]))
        lines.append("Worst now: " + ", ".join("%s/%s %.0f%%" % (h["sup"], h["bor"], v) for v, h in rows[-3:]))
    jumps = []
    for h in holds:
        st = STATED.get(h["id"])
        b24 = _borrow_then(h["id"], 24)
        if st and st[2] is not None and b24 is not None and st[2] - b24 >= 1.0:
            jumps.append("%s/%s %.1f%%->%.1f%%" % (h["sup"], h["bor"], b24, st[2]))
    if jumps:
        lines.append("Borrow rate up >=1pt in 24h: " + ", ".join(jumps[:4]))
    if stale_n:
        lines.append("Stale readings (%d): " % stale_n + ", ".join("%s %d (oldest %.0fh)" % (k, g["count"], g["oldest_h"]) for k, g in sorted(stale.items(), key=lambda kv: -kv[1]["count"]))
                     + ". pos/quote/scan/yield are Grokbot's browser jobs; Aave pages are read by the cloud job itself.")
    out = {"generated": NOW.isoformat(timespec="seconds"), "snapshot": snap_ts,
           "headline": "DeFi %s | %s | %d critical" % (_fm(rep_now), "7d earned " + _fm((W_.get(7) or {}).get("earned")), len(crit)),
           "events": [{"key": x["key"], "msg": x["msg"], "at": x["at"].isoformat(timespec="minutes")} for x in ((CTX.get("home") or {}).get("changes") or []) if (NOW - x["at"]).total_seconds() <= 86400],
           "rates_6h": (CTX.get("home") or {}).get("rates6"),
           "message": CTX.get("digest_text") or "\n".join(lines),
           "critical": [{"key": a["key"], "msg": a["msg"],
                         "since": datetime.fromtimestamp(seen[a["key"]]["first"], timezone.utc).isoformat(timespec="seconds"),
                         "new": now_ts - seen[a["key"]]["first"] < 25 * 60} for a in crit],
           "warnings": [{"key": a["key"], "msg": a["msg"]} for a in warn],
           "context": [{"key": a["key"], "msg": a["msg"]} for a in context],
           "stale": stale,
           "total": rep_now, "change_24h": ch["24h"], "change_24h_span_h": span["24h"], "change_7d": ch["7d"], "change_7d_span_h": span["7d"],
           "moves": moves,
           "glitch_snapshots_ignored": [t.isoformat(timespec="minutes") for t in GLITCHES][-10:],
           "earned": {k: (W_.get(w) or {}).get("earned") for k, w in (("24h", 1), ("7d", 7), ("30d", 30))},
           "moved_7d": (W_.get(7) or {}).get("moved"),
           "positions": [{"id": h["id"], "net": round(h.get("net") or 0), "live_return_pct": round(STATED[h["id"]][0], 1) if STATED.get(h["id"]) and STATED[h["id"]][0] is not None else None,
                          "borrow_pct": round(STATED[h["id"]][2], 2) if STATED.get(h["id"]) and STATED[h["id"]][2] is not None else None,
                          "health": h.get("health")} for h in holds if h["protocol"] != "Wallet"],
           "size": {k: {n: round(x) for n, x in v["src"].items()} for k, v in SIZE.items()}}
    for d_ in (ROOT / "docs", ROOT):
        try:
            json.dump(out, open(d_ / "digest.json", "w"), indent=1)
        except Exception as e:  # noqa: BLE001
            print("digest write failed", e, file=sys.stderr)
    try:
        with open(MON / "log" / "digest-%s.jsonl" % NOW.strftime("%Y-%m"), "a") as fh:
            fh.write(json.dumps({"ts": out["generated"], "total": rep_now, "earned": out["earned"], "critical": len(crit), "warn": len(warn)}) + "\n")
    except Exception:  # noqa: BLE001
        pass
    return out


def main():
    MON.mkdir(parents=True, exist_ok=True)
    READINGS.mkdir(parents=True, exist_ok=True)
    holds, snap_ts, _ = load_holdings()
    try:
        grokbot_jobs(holds)
    except Exception as e:  # noqa: BLE001
        print("grokbot jobs failed:", e, file=sys.stderr)
    obs = {}
    for fn in (fetch_aave, fetch_aave_v4, fetch_fluid, fetch_morpho, fetch_curve, fetch_kamino, fetch_loopscale):
        try:
            obs.update(fn(holds))
        except Exception as e:  # noqa: BLE001
            print(fn.__name__, "failed:", e, file=sys.stderr)
    coins = fetch_coins(holds)
    yz = fetch_yieldz(holds)
    coins = coins_by_contract(holds, yz, coins)
    wal, wal_nav, wal_yield = watch_wallet_tokens(coins)
    readings = load_readings()
    log_yzprime(readings)
    series = load_series()
    hist = load_hist(days=15)
    obs = fill_stale_obs(holds, obs, series)
    stable = fetch_stable_hist(holds, coins)
    nav_now = fetch_nav_now(holds, yz)
    holds_nav, hist_nav, basis = to_nav_basis(holds, hist, yz, stable, nav_now)
    print('NAV sources:', {k: round(v, 5) for k, v in nav_now.items()}, '| still on Rabby mark:', [k.split('|')[2] for k, v in basis.items() if v != 'fund NAV'])
    div = divergence(holds_nav, holds, hist_nav)
    aum = fetch_aum(holds, yz, nav_now, coins, obs)
    try:
        BONUS.fetch(holds)
    except Exception as e:  # noqa: BLE001
        print("bonuses failed:", e, file=sys.stderr)
    navs = {}       # NAV per token held, from the issuer or its on-chain rate
    if any(h["sup"] == "ONyc" for h in holds):
        try:        # OnRe publishes the fund's NAV
            r_ = http("https://core.api.onre.finance/data/nav", timeout=25)["data"][0]
            if 0.9 < f(r_["net_asset_value"], 0) < 2:
                navs["ONyc"] = f(r_["net_asset_value"])
        except Exception as e:  # noqa: BLE001
            print("ONyc NAV failed:", str(e)[:80], file=sys.stderr)
    for h in holds:
        v_ = nav_now.get(h["sup"]) or (yz.get(h["id"]) or {}).get("exchange_rate")
        if v_ and h["sup"] not in navs:
            navs[h["sup"]] = v_
    for k_, v_ in wal_nav.items():
        if v_ and k_ not in navs:
            navs[k_] = v_
    CTX["yl"] = live_yields(holds, obs, yz, readings)
    print("live yields:", {k: (round(v[0], 2), v[1][:24]) for k, v in CTX["yl"].items()})
    alerts = evaluate(holds, obs, coins, readings, series)
    alerts += collateral_alerts(holds, coins, yz, series)
    alerts += aum_alerts(aum, series)
    alerts += watchdog_alerts(hist)
    size = fetch_size(holds, aum, readings, coins)
    alerts += size_alerts(size, series)
    alerts += divergence_alerts(holds_nav, div)
    _dual0 = build_dual(holds, obs, yz, compute_yields(hist, holds, obs, readings), hist)
    alerts += page_alerts(holds, readings, _dual0)
    for _s in sorted({h["bor"] for h in holds if h.get("bor") in STABLE_DEBT}):
        _c = coins.get(_s)
        if _c and _c["price"] < 0.9975:
            alerts.append({"sev": "warn", "key": "debtpeg:" + _s, "msg": f"{_s} (debt) trades at ${_c['price']:.4f}, below 0.9975: valued at market"})
    alerts.sort(key=lambda a: {"critical": 0, "warn": 1}[a["sev"]])

    keep = NOW - timedelta(days=35)
    series = [r for r in series if datetime.fromisoformat(r["ts"]) >= keep]

    def rnd(d):
        return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in d.items() if k != "market"}
    series.append({"ts": NOW.isoformat(timespec="seconds"),
                   "obs": {k: rnd(v) for k, v in obs.items()},
                   "coins": {k: ({"price": v["price"], "mcap": v["mcap"]} if v else None) for k, v in coins.items()},
                   "health": {h["id"]: h["health"] for h in holds if h.get("health")},
                   "dep": {k: round(v) for k, v in (yz.get("__dep__") or {}).items() if k in {h["sup"] for h in holds}},
                   "aum": {k: round(v["usd"]) for k, v in aum.items() if v.get("usd")},
                   "supply": {k: round(v["supply"], 2) for k, v in aum.items()},
                   "size": {k: {n: round(x) for n, x in v["src"].items()} for k, v in size.items()},
                   "nav": {k: round(v, 6) for k, v in navs.items()},
                   "div": {k: round(v["gap"], 5) for k, v in div.items() if v.get("gap") is not None}})
    with open(MON / "series.jsonl", "w") as fh:
        for r in series:
            fh.write(json.dumps(r, separators=(",", ":")) + "\n")
    json.dump({"ts": NOW.isoformat(timespec="seconds"), "alerts": alerts}, open(MON / "alerts.json", "w"), indent=1)
    Yv = compute_yields(hist, holds, obs, readings)
    dual = build_dual(holds, obs, yz, Yv, hist)
    write_logs(holds, dual, obs, yz, div)
    apyh = apy_histories(holds, yz)
    APYH.update(apyh)
    cur_ids = {h["id"] for h in holds_nav}
    closed = []
    for _t, _m in hist_nav:
        for _pid in _m:
            if _pid not in cur_ids and _pid not in {c["id"] for c in closed}:
                _pp = _pid.split("|")
                closed.append({"id": _pid, "protocol": _pp[0], "chain": _pp[1], "sup": _pp[2], "bor": None if _pp[3] == "-" else _pp[3],
                               "net": 0.0, "sup_usd": 0.0, "bor_usd": 0.0, "health": None, "poolId": "", "closed": True})
    holds_all = holds_nav + closed
    _T0 = hist_nav[-1][0] if hist_nav else NOW
    rep = {o: reported_at(_T0 - timedelta(hours=o)) for o in MATRIX_OFFSETS}
    mx = matrix_html(matrix_data(holds_all, hist_nav, yz, apyh), rep)
    try:
        build_ledger()
    except Exception as e:  # noqa: BLE001
        print("ledger failed:", e, file=sys.stderr)
    CTX["hist_end"] = hist_nav[-1][0] if hist_nav else NOW
    CTX["hist"] = hist
    CTX.update({"obs": obs, "yz": yz, "nav": nav_now, "raw": holds, "readings": readings, "series": series, "pendle": fetch_pendle_implied()})
    write_pages(holds_nav, obs, coins, readings, alerts, snap_ts, hist_nav, series, dual, mx, holds_all, div)
    try:
        ledger_page(snap_ts, (NOW - hist[-1][0]).total_seconds() / 3600.0 if hist else None)
    except Exception as e:  # noqa: BLE001
        print("ledger page failed:", e, file=sys.stderr)
    snapshots_page(holds_nav, hist_nav, snap_ts, (NOW - hist[-1][0]).total_seconds() / 3600.0 if hist else None)
    collateral_page(holds, coins, yz, series, snap_ts, (NOW - hist[-1][0]).total_seconds() / 3600.0 if hist else None, aum)
    # GitHub Pages serves the repo root, so publish copies there too
    import shutil
    for _f in ("monitor.html", "ledger.html", "value.html", "returns.html", "collateral.html", "markets.html", "snapshots.html", "snapshots.csv", "alerts.html", "reconcile.html", "details.html"):
        try:
            shutil.copy(ROOT / "docs" / _f, ROOT / _f)
        except Exception as e:  # noqa: BLE001
            print("publish copy failed", _f, e, file=sys.stderr)
    try:
        import home
        chk = {h["id"]: {"raw": next((q["net"] for q in holds if q["id"] == h["id"]), None), "growth": (CTX.get("growth") or {}).get(h["sup"]), "charged": measured_borrow(h["id"], 168)} for h in holds_nav}
        for k_, v_ in flat_yields(holds, readings).items():
            chk.setdefault(k_, {})["flat"] = v_
        M_ = home.build(NOW, holds_nav, STATED, LEDGER, coins, series, navs, hist_nav, size_eval(size, series), size, alerts, BONUS, wal,
                        reported_at(CTX["hist_end"]), wal_yield, hist, chk, (NOW - hist[-1][0]).total_seconds() / 3600.0 if hist else None)
        CTX["digest_text"], CTX["home"] = home.digest(M_), M_
        for x_ in M_["alerts"]["act"]:
            if "bonus" in x_ or "loses money" in x_:
                alerts.append({"sev": "critical", "key": "act:" + x_.split(":")[0].split(" loses")[0] + (":ended" if "ENDED" in x_ else ":ends" if " ends " in x_ else ":loss"), "msg": x_})
        (ROOT / "index.html").write_text(home.page(M_))
        (ROOT / "digest.html").write_text(home.digest_page(M_, CTX["digest_text"]))
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print("home page failed:", e, file=sys.stderr)
    try:
        write_digest(holds_nav, alerts, snap_ts)
    except Exception as e:  # noqa: BLE001
        print("digest failed:", e, file=sys.stderr)
    if "--no-notify" not in sys.argv:
        notify(alerts)
    print(f"monitor ok: {len(obs)}/{len(holds)} markets, {len(coins)} coins, {len(readings)} readings, {len(alerts)} alerts")
    for a in alerts:
        print(" ", a["sev"].upper(), a["msg"])


if __name__ == "__main__":
    main()
