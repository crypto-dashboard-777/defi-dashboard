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
FLUID_CHAINS = {"Ethereum": 1, "Plasma": 9745}
KAMINO_MARKETS = {"ONyc": "47tfyEG9SsdEnUm9cw5kY9BXngQGqu3LBoop9j5uTAv8"}  # OnRe Market

# symbol -> CoinGecko id. Unlisted assets simply get no market cap.
CG_IDS = {
    "sUSDe": "ethena-staked-usde", "syrupUSDC": "syrupusdc", "syrupUSDT": "syrupusdt",
    "GHO": "gho", "RLUSD": "ripple-usd", "PYUSD": "paypal-usd", "crvUSD": "crvusd",
    "sfrxUSD": "frax-usd", "USDT": "tether", "USDC": "usd-coin", "USDT0": "usdt0",
    "sUSDai": "susdai", "ONyc": "onyc",
}

# alert thresholds
HF_CRIT, HF_WARN = 1.02, 1.04  # the book runs ~90% LTV loops, so 1.02-1.06 is normal
UTIL_CRIT, UTIL_WARN = 0.95, 0.88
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
            time.sleep(1.5)
    raise last


def f(x, d=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


# ----------------------------------------------------------------- holdings
def load_holdings():
    files = sorted(p for p in SNAPS.glob("2*.json"))
    snap = json.load(open(files[-1]))
    out = []
    for p in snap["positions"]:
        if p.get("protocol") == "Merkl" or (p.get("net") or 0) < 1000:
            continue
        sup = sorted(p.get("supplied") or [], key=lambda t: -t["usd"])
        bor = sorted(p.get("borrowed") or [], key=lambda t: -t["usd"])
        # Rabby mislabels the Euler Monad collateral (really Yuzu yzPrime) as USDC.
        if p["protocol"] == "Euler" and p["chain"] == "Monad" and sup and sup[0]["token"] == "USDC":
            sup[0] = dict(sup[0], token="yzPrime")
        out.append({
            "id": f'{p["protocol"]}|{p["chain"]}|{(sup[0]["token"] if sup else "-")}|{(bor[0]["token"] if bor else "-")}'.replace(" ", ""),
            "protocol": p["protocol"], "chain": p["chain"], "poolId": p.get("poolId", ""),
            "sup": sup[0]["token"] if sup else None, "bor": bor[0]["token"] if bor else None,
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
    q = ("query{markets(request:{chainIds:%s}){name chain{chainId} reserves{underlyingToken{symbol} "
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
        if h["bor"] and h["bor"] in r:
            b = r[h["bor"]]["borrowInfo"]
            o["borrow_apy"] = f(b["apy"]["value"])
            o["utilization"] = f(b["utilizationRate"]["value"])
            o["liquidity_usd"] = f(b["availableLiquidity"]["usd"])
            o["market_debt_usd"] = f((b.get("total") or {}).get("usd"))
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
                if v["supplyToken"]["token0"]["symbol"] == h["sup"] and v["borrowToken"]["token0"]["symbol"] == h["bor"]:
                    if best is None or f(v["totalBorrow"], 0) > f(best["totalBorrow"], 0):
                        best = v
            except (KeyError, TypeError):
                continue
        if not best:
            continue
        v = best
        bt = v["borrowToken"]["token0"]
        dec, px = int(bt["decimals"]), f(bt.get("price"), 1.0)
        st = v["supplyToken"]["token0"]
        sdec, spx = int(st["decimals"]), f(st.get("price"), 1.0)
        tot_b, lim = f(v["totalBorrow"], 0), f(v["borrowLimit"], 0)
        obs[h["id"]] = {
            "market": "vault " + v["address"][:8],
            "borrow_apy": f(v["borrowRate"]["vault"]["rate"], 0) / 10000.0,
            "supply_apy": f(v["supplyRate"]["vault"]["rate"], 0) / 10000.0,
            "utilization": (tot_b / lim) if lim else None,  # share of the vault borrow cap used
            "liquidity_usd": f(v["borrowable"], 0) / 10 ** dec * px,  # what can still be borrowed
            "market_debt_usd": tot_b / 10 ** dec * px,
            "market_supply_usd": f(v["totalSupply"], 0) / 10 ** sdec * spx,
            "max_ltv": f(v["collateralFactor"], 0) / 10000.0,
            "liq_threshold": f(v["liquidationThreshold"], 0) / 10000.0,
        }
    return obs


def fetch_morpho(holds):
    obs = {}
    for h in holds:
        if h["protocol"] != "Morpho" or not h["sup"] or not h["bor"]:
            continue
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
        s = m["state"]
        obs[h["id"]] = {
            "market": m["marketId"][:10], "borrow_apy": f(s["borrowApy"]), "supply_apy": f(s["supplyApy"]),
            "utilization": f(s["utilization"]), "liquidity_usd": f(s["liquidityAssetsUsd"]),
            "market_supply_usd": f(s["supplyAssetsUsd"]), "market_debt_usd": f(s["borrowAssetsUsd"]),
            "liq_threshold": f(m["lltv"], 0) / 1e18,
        }
    return obs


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
    return obs


def fetch_kamino(holds):
    obs = {}
    for h in holds:
        if h["protocol"] != "Kamino":
            continue
        mk = KAMINO_MARKETS.get(h["sup"])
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
        o = {"market": "OnRe market"}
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
        obs[h["id"]] = o
    return obs


def fetch_coins(holds):
    syms = set()
    for h in holds:
        syms.update(s for s in (h["sup"], h["bor"]) if s)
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


def load_readings():
    """Newest reading per key from Grokbot files. Each file: {"readings":[{key,label,url,ts,values:{...}}]}"""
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
        if hf and hf < HF_CRIT:
            add("critical", h["id"] + ":hf", f"{name}: health {hf:.3f} (< {HF_CRIT})")
        elif hf and hf < HF_WARN:
            add("warn", h["id"] + ":hf", f"{name}: health {hf:.3f} (< {HF_WARN})")
        u = o.get("utilization")
        if u is not None and u >= UTIL_CRIT:
            add("critical", h["id"] + ":util", f"{name}: utilization {u:.0%} - exits may be blocked")
        elif u is not None and u >= UTIL_WARN:
            add("warn", h["id"] + ":util", f"{name}: utilization {u:.0%}")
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
        ry = readings.get("yield:" + (h["sup"] or ""))
        cy = f(((ry or {}).get("values") or {}).get("apy"))
        if cy is not None and ba is not None and cy / 100.0 < ba:
            add("critical", h["id"] + ":carry", f"{name}: collateral yield {cy:.2f}% < borrow {ba:.2%} - negative carry")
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
        if age > READING_STALE_H:
            add("warn", "stale:" + k, f"Grokbot reading '{k}' is {age:.1f}h old")
        v = r.get("values") or {}
        if f(v.get("nav_vs_market_pct")) is not None and abs(f(v["nav_vs_market_pct"])) > 1.0:
            add("critical", "navgap:" + k, f"{k}: NAV vs market gap {v['nav_vs_market_pct']}%")
        if f(v.get("redemption_queue_usd"), 0) > 0 and v.get("queue_growing"):
            add("warn", "queue:" + k, f"{k}: redemption queue growing ({v.get('redemption_queue_usd')})")
    order = {"critical": 0, "warn": 1}
    return sorted(alerts, key=lambda a: order[a["sev"]])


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
    state = {k: v for k, v in state.items() if k in active}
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


def render(holds, obs, coins, readings, alerts, snap_ts):
    e = html.escape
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
ul{{padding-left:18px}}li.crit{{color:var(--crit)}}li.warn{{color:var(--warn)}}li.ok{{color:var(--ok)}}td.crit{{color:var(--crit);font-weight:600}}td.warn{{color:var(--warn);font-weight:600}}
</style></head><body><h1>DeFi Monitor</h1>
<p class="mut">Updated {NOW.strftime("%Y-%m-%d %H:%M UTC")} · holdings from snapshot {e(snap_ts)}</p>
<h2>Alerts</h2><ul>{arows}</ul>
<h2>Positions</h2><table><tr><th>Protocol</th><th>Pair</th><th>Net</th><th>Health</th><th>Borrow APY</th><th>Supply APY</th><th>Util</th><th>Liquidity</th><th>Market deposits</th><th>Source</th></tr>{"".join(rows)}</table>
<h2>Coins</h2><table><tr><th>Asset</th><th>Price</th><th>Market cap</th><th>24h</th><th>7d</th></tr>{"".join(crows)}</table>
<h2>Browser readings (Grokbot)</h2><table><tr><th>Key</th><th>Time</th><th>Values</th></tr>{rrows}</table>
</body></html>"""
    (ROOT / "docs" / "monitor.html").write_text(page)


def main():
    MON.mkdir(parents=True, exist_ok=True)
    READINGS.mkdir(parents=True, exist_ok=True)
    holds, snap_ts, _ = load_holdings()
    obs = {}
    for fn in (fetch_aave, fetch_fluid, fetch_morpho, fetch_curve, fetch_kamino):
        try:
            obs.update(fn(holds))
        except Exception as e:  # noqa: BLE001
            print(fn.__name__, "failed:", e, file=sys.stderr)
    coins = fetch_coins(holds)
    readings = load_readings()
    series = load_series()
    alerts = evaluate(holds, obs, coins, readings, series)

    keep = NOW - timedelta(days=35)
    series = [r for r in series if datetime.fromisoformat(r["ts"]) >= keep]

    def rnd(d):
        return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in d.items() if k != "market"}
    series.append({"ts": NOW.isoformat(timespec="seconds"),
                   "obs": {k: rnd(v) for k, v in obs.items()},
                   "coins": {k: ({"price": v["price"], "mcap": v["mcap"]} if v else None) for k, v in coins.items()},
                   "health": {h["id"]: h["health"] for h in holds if h.get("health")}})
    with open(MON / "series.jsonl", "w") as fh:
        for r in series:
            fh.write(json.dumps(r, separators=(",", ":")) + "\n")
    json.dump({"ts": NOW.isoformat(timespec="seconds"), "alerts": alerts}, open(MON / "alerts.json", "w"), indent=1)
    render(holds, obs, coins, readings, alerts, snap_ts)
    if "--no-notify" not in sys.argv:
        notify(alerts)
    print(f"monitor ok: {len(obs)}/{len(holds)} markets, {len(coins)} coins, {len(readings)} readings, {len(alerts)} alerts")
    for a in alerts:
        print(" ", a["sev"].upper(), a["msg"])


if __name__ == "__main__":
    main()
