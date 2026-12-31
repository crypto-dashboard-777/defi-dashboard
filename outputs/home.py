#!/usr/bin/env python3
"""The main page (index.html) and the digest text, built from one model so they can never disagree.

Four questions, in this order:
  1. promised APY vs actual APY, bonuses included
  2. market cap of every token held (CoinGecko, with on-chain supply as the second source)
  3. NAV, market price, and the gap between them
  4. what needs attention
market_monitor.py calls build(...) with everything it already fetched, then page(model) and digest(model).
"""
import html
import json
from datetime import datetime, timedelta

E = html.escape
STABLES = {"USDC", "USDT", "USDT0", "GHO", "RLUSD", "PYUSD", "USDG", "USDS", "DAI", "crvUSD", "AUSD", "frxUSD", "cash", "None"}
MIN_DAYS = 14         # fewer days of history than this is too noisy to annualise


# ------------------------------------------------------------------ formatting
def usd(x, sign=False):
    if x is None:
        return "–"
    s = ("+" if x >= 0 else "−") if sign else ("−" if x < 0 else "")
    return s + "${:,.0f}".format(abs(x))


def big(x):
    if not x:
        return "–"
    return "$%.2fB" % (x / 1e9) if x >= 1e9 else "$%.0fM" % (x / 1e6) if x >= 1e6 else "$%.0fK" % (x / 1e3)


def pct(x, d=1, sign=False):
    if x is None:
        return "–"
    v = round(x, d) + 0.0
    return ("+" if sign and v > 0 else "−" if v < 0 else "") + "%.*f%%" % (d, abs(v))


def tone(x, bad=-5.0, good=None):
    return "" if x is None else "bad" if x <= bad else "good" if good is not None and x >= good else ""


# ------------------------------------------------------------------ alerts, sorted by what they are
def triage(alerts):
    """act = do something; watch = keep an eye on it; data = about our own data, not about the money."""
    act, watch, data, liq = [], [], [], []
    for a in alerts:
        k, m, crit = a["key"], a["msg"], a["sev"] == "critical"
        if k.startswith(("stale:", "pgstale:", "debtpeg:", "div:")) or "page reading" in m:
            data.append(m)
        elif k.startswith(("colmcup", "aumup", "size:llama", "pghf:")):
            continue                       # growth, protocol-wide background, or a duplicate of the health figure
        elif k.endswith(":hf") and "health" in m:
            liq.append((m.split(": health ")[0], m.split("health ")[1].split(" ")[0], crit))
        elif crit:
            act.append(m)
        else:
            watch.append(m)
    c = sorted([x for x in liq if x[2]], key=lambda x: x[1])
    w = sorted([x for x in liq if not x[2]], key=lambda x: x[1])
    if c:
        act.insert(0, "Close to liquidation: " + ", ".join("%s (health %s)" % (x[0], x[1]) for x in c))
    if w:
        watch.append("Health 1.02 to 1.04, normal for these loops: " + ", ".join("%s %s" % (x[0], x[1]) for x in w))
    return {"act": act, "watch": watch, "data": data}


# ------------------------------------------------------------------ model
def _ago(series, days, now, sym=None):
    """The logged row closest to `days` ago (that has a market cap for sym), if one exists within a sensible distance."""
    tgt, best = now - timedelta(days=days), None
    for r in series:
        if sym and not ((r.get("coins") or {}).get(sym) or {}).get("mcap"):
            continue
        d = abs((r["_t"] - tgt).total_seconds())
        if best is None or d < best[0]:
            best = (d, r)
    return best[1] if best and best[0] <= max(6, days * 24 * 0.12) * 3600 else None


def changes(hist, now, pos, blind):
    """Positions opened or closed in the last 7 days, from the snapshots (taken about every 10 minutes). A position whose main
    debt token changed keeps its place; anything that lived under an hour was money passing through."""
    seen = {}
    for t, m in hist:
        for k, x in m.items():
            if not k.startswith(("Wallet", "Merkl")):
                e = seen.setdefault(k, [t, t, 0.0])
                e[1], e[2] = t, x.get("net") or 0.0
    if not seen:
        return []
    first, last, out = hist[0][0], hist[-1][0], []
    nets = {p["id"]: p for p in pos}
    nm = lambda k: "%s%s on %s, %s" % (k.split("|")[2], "" if k.split("|")[3] in ("-", "None") else "/" + k.split("|")[3], k.split("|")[0], k.split("|")[1])
    same = lambda a, b: a != b and a.split("|")[:3] == b.split("|")[:3]
    for k, (a, b, net) in seen.items():
        live = b == last
        if live and a > first and (now - a).days < 7 and not any(same(k, o) and abs((v[1] - a).total_seconds()) < 7200 for o, v in seen.items()):
            miss = blind.get(k) or []
            out.append({"key": "open:" + k, "at": a, "kind": "New", "msg": "New: %s, %s%s" % (nm(k), usd(nets[k]["net"] if k in nets else net), ". Missing: " + ", ".join(miss) if miss else "")})
        elif not live and (now - b).days < 7 and (b - a).total_seconds() >= 3600 and not any(same(k, o) and abs((v[0] - b).total_seconds()) < 7200 for o, v in seen.items()):
            out.append({"key": "close:" + k, "at": b, "kind": "Closed", "msg": "Closed: %s, was %s" % (nm(k), usd(net))})
    return sorted(out, key=lambda x: x["at"], reverse=True)


def build(now, holds, stated, ledger, coins, series, navs, hist_nav, size_ev, size, alerts, bonus, wallet, reported, wallet_yield, hist, chk, snap_age_h):
    for r in series:
        r["_t"] = datetime.fromisoformat(r["ts"])
    W = ledger.get("windows") or {}
    w7, w30 = W.get(7) or {}, W.get(30) or {}
    m = {"now": now, "total": reported, "age_h": snap_age_h, "earned7": w7.get("earned"), "earned30": w30.get("earned"), "earned1": (W.get(1) or {}).get("earned"),
         "moved1": (W.get(1) or {}).get("moved"), "moved7": w7.get("moved"), "bonus30": w30.get("bonus"), "bonus7": w7.get("bonus"), "open": bonus.open_usd(), "daily": ledger.get("daily") or []}
    pos, prom, known, unknown = [], 0.0, 0.0, 0.0
    for h in holds:
        if h["protocol"] == "Wallet":
            continue
        net, st = h.get("net") or 0.0, stated.get(h["id"])
        p = st[0] if st and h.get("bor") else None
        if p is None and st and st[0] and h["protocol"].startswith("Aave"):      # supplied without a loan: Aave's supply rate
            p = st[0]
        flat = (chk.get(h["id"]) or {}).get("flat")
        if flat and not h.get("bor"):
            p = flat[0]
        # self-check: a number that disagrees with its second source is not shown
        c_, why = chk.get(h["id"]) or {}, []
        if c_.get("raw") and abs(net - c_["raw"]) > max(300, 0.05 * abs(c_["raw"])):
            why.append("value: %s from NAV vs %s from the wallet data, the second is shown" % (usd(net), usd(c_["raw"])))
            net, p = c_["raw"], None
        g_ = c_.get("growth")
        if st and st[1] is not None and h.get("bor") and g_ and st[1] - g_[0] > 3 and not str(h["sup"]).startswith("PT-"):     # stated more than it really pays; a PT is fixed to maturity and its price swings on the way
            why.append("yield: %s stated, but the token really grew %s a year" % (pct(st[1]), pct(g_[0])))
            p = None
        gross = st[2] + bonus.rate(h["id"])["bor"] if st and st[2] is not None else None
        if gross is not None and c_.get("charged") and abs(gross - c_["charged"]) > max(3, 0.6 * c_["charged"]):
            why.append("borrow rate: %s now, but %s was charged over the last 7 days" % (pct(gross), pct(c_["charged"])))
        q = (w30.get("per") or {}).get(h["id"]) or {}
        days = (q.get("hrs") or 0) / 24.0
        act = q["e"] / (q["eq"] / q["hrs"]) * 8760.0 / q["hrs"] * 100 if q.get("eq") and q.get("hrs") else None
        if p is not None:
            prom, known = prom + net * p, known + net
        else:
            unknown += net
        pos.append({"id": h["id"], "proto": h["protocol"], "chain": h["chain"], "sup": h["sup"], "bor": h.get("bor"), "net": net, "promised": p,
                    "actual": act if days >= MIN_DAYS else None, "days": days, "earned": q.get("e"), "e1": (((W.get(1) or {}).get("per") or {}).get(h["id"]) or {}).get("e"), "e7": ((w7.get("per") or {}).get(h["id"]) or {}).get("e"),
                    "debt": h.get("bor_usd") or 0.0, "bonus": bonus.rate(h["id"]), "health": h.get("health"),
                    "yield": st[1] if st else None, "borrow": st[2] if st else None, "lev": st[3] if st else None, "src": (flat[1] if flat else st[4] if st else ""), "why": why, "desc": h.get("desc") if not h.get("bor") else "",
                    "redeem": bool(flat and "redeemed" in flat[1])})
    pos.sort(key=lambda x: -x["net"])
    m["rates6"] = rates_6h(pos, series, now)
    s_ = sum(x["net"] for x in pos) + sum(t.get("usd") or 0 for t in wallet)
    m["sumcheck"] = (s_, reported and abs(s_ / reported - 1) <= 0.01)
    m["pos"] = pos
    idle = 0.0
    m["wallet"] = []
    for t in sorted(wallet, key=lambda t: -(t.get("usd") or 0)):
        if (t.get("usd") or 0) < 50:
            continue
        y = wallet_yield.get(t["token"])
        m["wallet"].append({"sym": t["token"], "chain": t.get("chain"), "amount": t["amount"], "usd": t["usd"], "yield": y})
        if y is not None:
            prom += t["usd"] * y
            known += t["usd"]
        else:
            idle += t["usd"]
    m["promised"] = prom / m["total"] if m["total"] else None                 # whole portfolio: money with no known yield counts as 0
    m["unknown"], m["idle"], m["redeem"] = unknown, idle, sum(x["net"] for x in pos if x["redeem"])
    avg = m["total"]
    m["actual30"] = w30["earned"] / avg * 365.25 / 30 * 100 if w30.get("earned") is not None and avg else None
    m["actual7"] = w7["earned"] / avg * 365.25 / 7 * 100 if w7.get("earned") is not None and avg else None

    # tokens: everything held as collateral or sitting in the wallet, except plain stablecoins and fixed-date PTs
    held = {}
    for h in holds:
        if h["protocol"] != "Wallet" and h["sup"]:
            held[h["sup"]] = held.get(h["sup"], 0.0) + (h.get("net") or 0.0)
    for t in m["wallet"]:
        held[t["sym"]] = held.get(t["sym"], 0.0) + t["usd"]
    caps, nav = [], []
    for s in sorted((s for s in held if s not in STABLES and not s.startswith("PT-")), key=lambda s: -held[s]):
        c = coins.get(s) or {}
        pts = [(r["_t"], ((r.get("coins") or {}).get(s) or {}).get("mcap")) for r in series]
        pts = [(t, v) for t, v in pts if v]
        cur, src = c.get("mcap"), "CoinGecko"
        old = False
        if not cur and pts:
            cur, old = pts[-1][1], True
        ch = {}
        for d in (1, 7, 30):
            r = _ago(series, d, now, s)
            pv = (((r or {}).get("coins") or {}).get(s) or {}).get("mcap")
            ch[d] = (cur / pv - 1) * 100 if cur and pv and not old else None
        chain = next((row for k, row in (size_ev.get(s) or {}).items() if k.startswith("on-chain")), {})
        on_now = next((v for k, v in ((size.get(s) or {}).get("src") or {}).items() if k.startswith("on-chain")), None)
        caps.append({"sym": s, "held": held[s], "mcap": cur, "old": old and pts[-1][0], "ch": ch, "chain_now": on_now,
                     "chain": {d: chain[d][0] * 100 if d in chain else None for d in (7, 30)}, "pts": pts})
        nv, px = navs.get(s), c.get("price")
        nh, gh = {}, {}
        for d in (7, 14):
            tgt, r = now - timedelta(days=d), _ago(series, d, now, s)
            pv = ((r or {}).get("nav") or {}).get(s)
            if pv is None:
                near = [(abs((t - tgt).total_seconds()), x) for t, mm in hist_nav for k, x in mm.items() if k.split("|")[2] == s and x.get("nav")]
                near = min(near, key=lambda z: z[0]) if near else None
                pv = near[1]["cp"] if near and near[0] <= 36 * 3600 else None
            nh[d] = (nv / pv - 1) * 100 if nv and pv else None
            pp = (((r or {}).get("coins") or {}).get(s) or {}).get("price")
            gh[d] = (pp / pv - 1) * 100 if pp and pv else None
        nav.append({"sym": s, "held": held[s], "nav": nv, "px": px, "gap": (px / nv - 1) * 100 if px and nv else None, "gap7": gh[7], "nav7": nh[7], "nav14": nh[14]})
    m["caps"], m["nav"] = caps, nav
    blind = {}          # what we cannot see for a position, so a new one is never silently half-covered
    for p in pos:
        s, c = p["sup"], next((c for c in caps if c["sym"] == p["sup"]), None)
        n_ = next((x for x in nav if x["sym"] == s), None)
        blind[p["id"]] = [w for w, bad in (("a yield source", bool(p["bor"]) and p["yield"] is None), ("a borrow rate", bool(p["bor"]) and p["borrow"] is None),
                                           ("a market cap", bool(c) and not c["mcap"]), ("a NAV", bool(n_) and not n_["nav"])) if bad]
    m["blind"], m["changes"] = blind, changes(hist, now, pos, blind)
    t = triage(alerts)
    # market-cap falls seen by CoinGecko: recent falls need action, older ones that have stopped are only worth knowing
    named = " ".join(t["act"] + t["watch"])
    for c in caps:
        d1, d7, d30 = c["ch"][1], c["ch"][7], c["ch"][30]
        if (d1 is not None and d1 <= -8) or (d7 is not None and d7 <= -15):
            d = 1 if d1 is not None and d1 <= -8 else 7
            t["act"].append("%s: market cap %s in %d day%s, now %s (CoinGecko). You hold %s." % (c["sym"], pct(c["ch"][d], 0), d, "" if d == 1 else "s", big(c["mcap"]), usd(c["held"])))
        elif d30 is not None and d30 <= -25 and (c["sym"] + ":") not in named:
            t["watch"].append("%s: market cap %s over 30 days, now %s (CoinGecko)%s." % (c["sym"], pct(d30, 0), big(c["mcap"]), "" if d7 is None else "; %s in the last 7" % pct(d7, 0, True)))
    # a bonus that ended or is about to, and any loop that loses money at today's rates
    ends = {}
    for x in bonus.ends:
        p = next((p for p in pos if p["id"] == x["pid"]), None)
        if not p:
            continue
        left, when = x["end"] - now.timestamp(), datetime.utcfromtimestamp(x["end"]).strftime("%a %d %b %H:%M UTC")
        nm = "%s/%s on %s" % (p["sup"], p["bor"], p["proto"])
        ends[p["id"]] = when + (", next round already published" if x["renewed"] else ", no next round published")
        if x["renewed"]:
            continue
        if left <= 0:
            t["act"].append("%s: the bonus ENDED %s and has not been renewed. At today's rates this now makes %s a year, about %s a day." % (
                nm, when, pct(p["promised"]), usd(p["net"] * (p["promised"] or 0) / 100 / 365, True)))
        elif left <= 4 * 86400 and x["apr"]:
            dsum = p["net"] * ((p["lev"] or 1) - (0 if x["side"] == "sup" else 1)) * bonus.rate(p["id"])[x["side"]] / 100
            after = p["promised"] - dsum / p["net"] * 100 if p["promised"] is not None and p["net"] else None
            t["act"].append("%s: the bonus (%s) ends %s and no next round is published. Without it this goes from %s to about %s a year." % (nm, pct(x["apr"], 2), when, pct(p["promised"]), pct(after)))
    told = " ".join(t["act"])
    for p in pos:
        p["bonus_end"] = ends.get(p["id"])
        if p["promised"] is not None and p["promised"] < -1 and ("%s/%s on %s" % (p["sup"], p["bor"], p["proto"])) not in told:
            t["act"].append("%s/%s on %s loses money at today's rates: %s a year, about %s a day." % (p["sup"], p["bor"], p["proto"], pct(p["promised"]), usd(p["net"] * p["promised"] / 100 / 365, True)))
    m["alerts"] = t
    for r in series:
        r.pop("_t", None)
    return m


def name(p):
    if p.get("redeem"):
        return "%s, being redeemed" % p["proto"]
    return "%s%s on %s%s" % (p["sup"], "/" + p["bor"] if p["bor"] else "", p["proto"], " " + p["chain"])


def rates_6h(pos, series, now, hours=6):
    """Borrow rates now vs `hours` ago, each the average of about an hour of readings from the lending protocol itself, so one
    jumpy reading does not count. A move is drastic at 1 point or more, or at half a point when that is a quarter of the rate."""
    def avg(pid, lo, hi):
        v = [((r.get("obs") or {}).get(pid) or {}).get("borrow_apy") for r in series if lo <= (now - r["_t"]).total_seconds() / 3600 <= hi]
        v = [x * 100 for x in v if x is not None]
        return sum(v) / len(v) if v else None
    items = []
    for p in pos:
        if not p["bor"]:
            continue
        a, b = avg(p["id"], hours - 1.2, hours + 1.2), avg(p["id"], 0, 1.1)
        if a is None or b is None:
            continue
        d = b - a
        items.append({"name": name(p), "then": round(a, 2), "now": round(b, 2), "change": round(d, 2), "usd_day": round(-p["debt"] * d / 100 / 365, 2),
                      "return_now": None if p["promised"] is None else round(p["promised"], 1), "drastic": abs(d) >= 1.0 or (abs(d) >= 0.5 and a > 0 and abs(d) / a >= 0.25)})
    big_ = sorted((x for x in items if x["drastic"]), key=lambda x: x["usd_day"])
    L = ["Borrow rates, last %d hours (%s UTC)" % (hours, now.strftime("%a %d %b %H:%M"))]
    for x in big_:
        L.append("- %s: %s to %s, %s a day for you%s" % (x["name"], pct(x["then"]), pct(x["now"]), ("+" if x["usd_day"] >= 0 else "−") + "$%.2f" % abs(x["usd_day"]),
                                                      "" if x["return_now"] is None else ". The position now pays %s a year" % pct(x["return_now"])))
    return {"changed": bool(big_), "checked": len(items), "message": "\n".join(L) if big_ else "No drastic borrow-rate changes in the last %d hours (%d loans checked)." % (hours, len(items)), "all": items}


# ------------------------------------------------------------------ digest
def digest(m):
    L = ["DeFi digest, %s UTC" % m["now"].strftime("%a %d %b %H:%M"), ""]
    L.append("BALANCE %s" % usd(m["total"]))
    if m["earned1"] is not None:
        mv = m.get("moved1") or 0.0
        L.append("Change in 24h: %s, of which %s earned and %s moved in or out by you." % (usd(m["earned1"] + mv, True), usd(m["earned1"], True), usd(mv, True)))
    L.append("Earned: %s in 24h, %s in 7 days, %s in 30 days (bonuses included, %s of the 30-day figure)." % (usd(m["earned1"], True), usd(m["earned7"], True), usd(m["earned30"], True), usd(m["bonus30"])))
    if m["open"] >= 1:
        L.append("Bonuses waiting to be claimed: %s." % usd(m["open"]))
    L += ["", "NEEDS ATTENTION"]
    L += ["- " + x for x in m["alerts"]["act"]] or ["- Nothing."]
    new = [x for x in m["changes"] if (m["now"] - x["at"]).total_seconds() <= 86400]
    if new:
        L += ["", "NEW AND CLOSED POSITIONS, 24H"] + ["- " + x["msg"] for x in new]
    L += ["", "EVERY POSITION (value | rate a year now | earned 24h, 7 days, 30 days)"]
    for p in m["pos"]:
        rate = "no yield" if p["redeem"] or p["promised"] is None else pct(p["promised"])
        how = " (earns %s, borrows at %s, %.1fx)" % (pct(p["yield"]), pct(p["borrow"]), p["lev"]) if p["bor"] and p["yield"] is not None and p["borrow"] is not None and p["lev"] else ""
        got = "booked when its period ends" if "period ends" in (p["src"] or "") or "as read on" in (p["src"] or "") else "nothing until redeemed" if p["redeem"] else "%s, %s, %s" % (usd(p["e1"], True), usd(p["e7"], True), usd(p["earned"], True))
        L.append("- %s: %s | %s%s | %s" % (name(p), usd(p["net"]), rate, how, got))
    for w in m["wallet"]:
        if w["usd"] >= 500:
            L.append("- %s in your wallet: %s | %s" % (w["sym"], usd(w["usd"]), pct(w["yield"]) if w["yield"] else "no yield"))
    r6 = m["rates6"]
    L += ["", "BORROW RATES, LAST 6 HOURS"] + (r6["message"].split("\n")[1:] if r6["changed"] else ["- " + r6["message"]])
    L += ["", "APY: PROMISED VS ACTUAL", "Whole portfolio: promised %s, actual %s over 30 days." % (pct(m["promised"]), pct(m["actual30"]))]
    r = [p for p in m["pos"] if p["bor"] and p["promised"] is not None and p["actual"] is not None]
    lag = sorted(r, key=lambda p: p["actual"] - p["promised"])
    for p in [p for p in lag if p["actual"] < p["promised"] - 5][:4]:
        L.append("- Behind: %s/%s on %s, promised %s, actual %s" % (p["sup"], p["bor"], p["proto"], pct(p["promised"], 0), pct(p["actual"], 0)))
    for p in [p for p in lag[::-1] if p["actual"] > p["promised"] + 5][:2]:
        L.append("- Ahead: %s/%s on %s, promised %s, actual %s" % (p["sup"], p["bor"], p["proto"], pct(p["promised"], 0), pct(p["actual"], 0)))
    L += ["", "MARKET CAP (CoinGecko)"]
    mv = [c for c in m["caps"] if any(c["ch"][d] is not None and abs(c["ch"][d]) >= t for d, t in ((1, 3), (7, 5), (30, 20)))]
    for c in mv:
        L.append("- %s %s: %s 1d, %s 7d, %s 30d" % (c["sym"], big(c["mcap"]), pct(c["ch"][1], 0, True), pct(c["ch"][7], 0, True), pct(c["ch"][30], 0, True)))
    if not mv:
        L.append("- No big moves.")
    L += ["", "NAV VS MARKET PRICE"]
    gp = [x for x in m["nav"] if x["gap"] is not None and abs(x["gap"]) >= 0.5]
    for x in sorted(gp, key=lambda x: x["gap"]):
        L.append("- %s trades %s vs NAV ($%.4f vs $%.4f)%s" % (x["sym"], pct(x["gap"], 1, True), x["px"], x["nav"], "" if x["gap7"] is None else ", was %s a week ago" % pct(x["gap7"], 1, True)))
    for x in m["nav"]:
        if x["nav7"] is not None and x["nav7"] < -0.02:
            L.append("- %s: NAV itself FELL %s in 7 days" % (x["sym"], pct(x["nav7"], 2)))
    if not gp:
        L.append("- Every token is within 0.5% of NAV.")
    if m["alerts"]["watch"]:
        L += ["", "WORTH WATCHING"] + ["- " + x for x in m["alerts"]["watch"][:6]]
    return "\n".join(L)


# ------------------------------------------------------------------ page
CSS = """
:root{color-scheme:light;--bg:#f6f7f9;--card:#fff;--ink:#14181f;--ink2:#5b6472;--ink3:#8a93a1;--line:#e4e7ec;--soft:#eef1f5;--accent:#257de0;--accent-soft:#cce3fd;--good:#0b7a3b;--bad:#c22f30;--warn:#9a5b00;--badbg:#fdf0ef;--badline:#f3cfcd}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){color-scheme:dark;--bg:#0f1216;--card:#171b21;--ink:#eceff3;--ink2:#a0a9b6;--ink3:#77808d;--line:#272d36;--soft:#1f242c;--accent:#338ced;--accent-soft:#1f3f63;--good:#46c47c;--bad:#f0807f;--warn:#e0a24a;--badbg:#2a1a1b;--badline:#4d2a2b}}
:root[data-theme=dark]{color-scheme:dark;--bg:#0f1216;--card:#171b21;--ink:#eceff3;--ink2:#a0a9b6;--ink3:#77808d;--line:#272d36;--soft:#1f242c;--accent:#338ced;--accent-soft:#1f3f63;--good:#46c47c;--bad:#f0807f;--warn:#e0a24a;--badbg:#2a1a1b;--badline:#4d2a2b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 Geist,system-ui,-apple-system,"Segoe UI",sans-serif;font-variant-numeric:tabular-nums;-webkit-font-smoothing:antialiased}
main{max-width:1080px;margin:0 auto;padding:28px 20px 72px}a{color:inherit}h1,h2,p{margin:0}
.top{display:flex;justify-content:space-between;gap:16px;align-items:center;font-size:13px;color:var(--ink2);flex-wrap:wrap}
.top nav{display:flex;gap:18px;flex-wrap:wrap}.top a{text-decoration:none}.top a:hover{color:var(--ink);text-decoration:underline;text-underline-offset:4px}
.hero{display:grid;grid-template-columns:minmax(0,5fr) minmax(0,6fr);gap:40px;padding:36px 0 30px;align-items:end}
.hero h1{font-size:clamp(44px,8vw,68px);line-height:1;letter-spacing:-.035em;font-weight:600}.hero .sub{color:var(--ink2);margin-top:14px;max-width:44ch;text-wrap:pretty}.hero .sub b{color:var(--ink);font-weight:600}
.cap{font-size:13px;color:var(--ink2);display:flex;justify-content:space-between;gap:12px;margin-bottom:6px}.cap b{color:var(--good);font-weight:600}
.facts{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));background:var(--card);border:1px solid var(--line);border-radius:14px}
.facts>div{padding:16px 20px;border-left:1px solid var(--line)}.facts>div:first-child{border-left:0}.facts dt,.facts .k{font-size:13px;color:var(--ink2)}.facts .v{font-size:26px;font-weight:600;letter-spacing:-.02em;line-height:1.25}.facts .n{font-size:12.5px;color:var(--ink3);text-wrap:pretty}
.act{margin-top:20px;border-radius:14px;padding:16px 20px;background:var(--badbg);border:1px solid var(--badline)}.act.none{background:var(--card);border-color:var(--line)}.act h2{font-size:15px;font-weight:600}.act ul{margin:8px 0 0;padding:0;list-style:none}.act li{padding:5px 0 5px 18px;position:relative;text-wrap:pretty}.act li:before{content:"";position:absolute;left:0;top:13px;width:7px;height:7px;border-radius:50%;background:var(--bad)}
.more{margin-top:10px;color:var(--ink2);font-size:14px}.more summary{cursor:pointer;padding:4px 0}.more li:before{background:var(--ink3)}
section{margin-top:44px}section>h2{font-size:22px;letter-spacing:-.015em;font-weight:600}section>p{color:var(--ink2);max-width:68ch;margin-top:4px;text-wrap:pretty}
.box{background:var(--card);border:1px solid var(--line);border-radius:14px;margin-top:16px;overflow:hidden}
.r{display:grid;grid-template-columns:minmax(150px,2.2fr) 84px minmax(120px,3fr) 78px 78px 88px;gap:16px;align-items:center;padding:12px 20px}
.hd{font-size:12.5px;color:var(--ink2);border-bottom:1px solid var(--line);padding-block:10px}.num{text-align:right}.nm b{font-weight:600}.nm span{display:block;font-size:12.5px;color:var(--ink2)}
details.p{border-top:1px solid var(--line)}.hd+details.p{border-top:0}details.p>summary{list-style:none;cursor:pointer}details.p>summary::-webkit-details-marker{display:none}details.p>summary:hover{background:var(--soft)}summary:focus-visible,a:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:6px}
.bar{position:relative;height:18px}.bar i{position:absolute;top:5px;height:8px;border-radius:0 4px 4px 0;background:var(--accent)}.bar i.neg{background:var(--bad);border-radius:4px 0 0 4px}.bar u{position:absolute;top:0;width:2px;height:18px;background:var(--ink)}.bar s{position:absolute;top:0;width:1px;height:18px;background:var(--line)}
.key{display:flex;gap:18px;font-size:12.5px;color:var(--ink2);margin-top:12px;flex-wrap:wrap}.key span{display:inline-flex;align-items:center;gap:7px}.key i{width:18px;height:8px;border-radius:0 4px 4px 0;background:var(--accent)}.key u{width:2px;height:14px;background:var(--ink)}
.dx{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px 24px;padding:4px 20px 18px;font-size:14px}.dx dt{font-size:12.5px;color:var(--ink2)}.dx dd{margin:0;font-weight:500}.dx .w{grid-column:1/-1;font-weight:400;color:var(--ink2);font-size:13px}
.good{color:var(--good)}.bad{color:var(--bad);font-weight:600}.mut{color:var(--ink3)}
.t{overflow-x:auto}table{border-collapse:collapse;width:100%;min-width:640px}th{font-size:12.5px;font-weight:400;color:var(--ink2);text-align:right;padding:10px 14px;border-bottom:1px solid var(--line);white-space:nowrap}td{padding:11px 14px;text-align:right;border-top:1px solid var(--line);white-space:nowrap}tbody tr:first-child td{border-top:0}th:first-child,td:first-child{text-align:left;padding-left:20px}td:first-child b{font-weight:600}table[style] td:first-child{white-space:normal}th:last-child,td:last-child{padding-right:20px}
.idx{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:0 28px;margin-top:12px}.idx a{display:block;text-decoration:none;padding:13px 0;border-top:1px solid var(--line)}.idx b{font-weight:600}.idx a:hover b{text-decoration:underline;text-underline-offset:4px}.idx span{display:block;color:var(--ink2);font-size:13.5px}
svg text{font:12px Geist,system-ui,sans-serif;fill:var(--ink2)}.tip{position:absolute;pointer-events:none;background:var(--ink);color:var(--bg);font-size:12.5px;padding:5px 9px;border-radius:7px;white-space:nowrap;transform:translate(-50%,-130%);opacity:0}
#c{position:relative}pre{white-space:pre-wrap;font:inherit;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:22px;margin-top:20px;max-width:760px}
@media(max-width:760px){main{padding:20px 16px 56px}.hero{grid-template-columns:minmax(0,1fr);gap:28px;padding:26px 0 22px}.facts{grid-template-columns:repeat(2,minmax(0,1fr))}.facts>div:nth-child(odd){border-left:0}.facts>div:nth-child(n+3){border-top:1px solid var(--line)}.facts>div{padding:14px 16px}
.r{grid-template-columns:minmax(0,1fr) 62px 62px;gap:4px 10px;padding:12px 16px}.r>:nth-child(2),.r>:nth-child(6){display:none}.r>:nth-child(3){grid-column:1/-1;grid-row:2}.hd>:nth-child(3){display:none}.dx{padding-inline:16px}}
"""

INDEX = [("digest.html", "Digest", "Today's summary in plain words, the same text that gets pushed to you"),
         ("monitor.html", "All positions", "Every rate, spread and data check on one page"),
         ("ledger.html", "Earnings ledger", "What was earned and what you moved, matched to Rabby's total"),
         ("collateral.html", "Collateral tokens", "Prices, NAV and size of each token you hold"),
         ("value.html", "Value over time", "Every position's value at each point in the past week"),
         ("returns.html", "Returns", "Returns per position over different windows"),
         ("markets.html", "Lending markets", "Utilization, liquidity and rates of the pools you are in"),
         ("reconcile.html", "Reconcile", "Where Rabby's prices and the issuers' NAV disagree"),
         ("snapshots.html", "Snapshots", "Raw token counts and prices, with a CSV download"),
         ("alerts.html", "All alerts", "The full list, including the ones about our own data")]


def _shell(title, body, m):
    return ("<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>%s</title>"
            "<link rel=preconnect href=https://fonts.gstatic.com crossorigin><link rel=stylesheet href='https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600&display=swap'><style>%s</style></head><body><main>%s</main></body></html>") % (E(title), CSS, body)


def _spark(pts, w=110, h=26):
    if len(pts) < 3:
        return "<span class=mut>–</span>"
    pts = pts[::max(1, len(pts) // 60)] + [pts[-1]]
    t0, t1 = pts[0][0].timestamp(), pts[-1][0].timestamp()
    lo, hi = min(v for _, v in pts), max(v for _, v in pts)
    lo, hi = min(lo, hi * 0.9), hi          # a 1% wobble must not look like a cliff
    xy = ["%.1f,%.1f" % (3 + (w - 6) * (t.timestamp() - t0) / ((t1 - t0) or 1), 3 + (h - 6) * (1 - (v - lo) / ((hi - lo) or 1))) for t, v in pts]
    x, y = xy[-1].split(",")
    return ("<svg width=%d height=%d role=img aria-label='from %s to %s'><title>%s: %s to %s: %s</title><polyline points='%s' fill=none stroke='var(--ink3)' stroke-width=1.5 stroke-linejoin=round />"
            "<circle cx=%s cy=%s r=2.5 fill='var(--accent)'/></svg>") % (w, h, big(pts[0][1]), big(pts[-1][1]), pts[0][0].strftime("%d %b"), big(pts[0][1]), pts[-1][0].strftime("%d %b"), big(pts[-1][1]), " ".join(xy), x, y)


def _chart(daily):
    """Cumulative dollars earned over the last 30 days."""
    if len(daily) < 3:
        return ""
    c, cum = 0.0, []
    for d, v in daily:
        c += v
        cum.append((d, c, v))
    W, H, L, B = 560, 190, 46, 24
    lo, hi = min(0.0, min(x[1] for x in cum)), max(x[1] for x in cum) or 1.0
    step = next(s for s in (50, 100, 250, 500, 1000, 2000, 2500, 5000, 10000, 25000, 1e9) if (hi - lo) / s <= 4)
    X = lambda i: L + (W - L - 8) * i / (len(cum) - 1)
    Y = lambda v: 8 + (H - 8 - B) * (1 - (v - lo) / ((hi - lo) or 1))
    g = ""
    k = int(lo // step) * step
    while k <= hi:
        if k >= lo:
            g += "<line x1=%d x2=%d y1=%.1f y2=%.1f stroke='var(--line)'/><text x=%d y=%.1f text-anchor=end>%s</text>" % (L, W - 8, Y(k), Y(k), L - 8, Y(k) + 4, usd(k))
        k += step
    line = " ".join("%.1f,%.1f" % (X(i), Y(x[1])) for i, x in enumerate(cum))
    data = [[round(X(i), 1), round(Y(x[1]), 1), x[0].strftime("%d %b"), usd(x[1]), usd(x[2], True)] for i, x in enumerate(cum)]
    n = len(cum) - 1
    return ("<div id=c><svg viewBox='0 0 %d %d' width=100%% role=img aria-label='Money earned over 30 days, ending at %s'>%s<polygon points='%.1f,%.1f %s %.1f,%.1f' fill='var(--accent)' opacity=.1 />"
            "<polyline points='%s' fill=none stroke='var(--accent)' stroke-width=2 stroke-linejoin=round stroke-linecap=round /><line id=cx y1=8 y2=%d stroke='var(--ink3)' opacity=0 />"
            "<circle id=cd cx=%.1f cy=%.1f r=4 fill='var(--accent)' stroke='var(--bg)' stroke-width=2 /><text x=%d y=%d>%s</text><text x=%d y=%d text-anchor=end>%s</text></svg><div class=tip></div></div>"
            "<script>(function(){var D=%s,c=document.getElementById('c'),s=c.firstChild,t=c.lastChild,x=document.getElementById('cx'),d=document.getElementById('cd'),n=D.length-1;"
            "function set(i){var p=D[i];d.setAttribute('cx',p[0]);d.setAttribute('cy',p[1]);x.setAttribute('x1',p[0]);x.setAttribute('x2',p[0])}"
            "s.addEventListener('pointermove',function(e){var r=s.getBoundingClientRect(),k=%d/r.width,q=(e.clientX-r.left)*k,b=0;D.forEach(function(p,i){if(Math.abs(p[0]-q)<Math.abs(D[b][0]-q))b=i});set(b);x.setAttribute('opacity',1);var p=D[b];"
            "t.textContent=p[2]+': '+p[3]+' earned so far, '+p[4]+' that day';t.style.opacity=1;var h=t.offsetWidth/2;t.style.left=Math.max(h,Math.min(r.width-h,p[0]/k))+'px';t.style.top=Math.max(34,p[1]/k)+'px'});"
            "s.addEventListener('pointerleave',function(){set(n);x.setAttribute('opacity',0);t.style.opacity=0})})()</script>") % (
        W, H, usd(cum[-1][1]), g, X(0), Y(max(lo, 0)), line, X(n), Y(max(lo, 0)), line, H - B, X(n), Y(cum[-1][1]), L, H - 6, cum[0][0].strftime("%d %b"), W - 8, H - 6, cum[-1][0].strftime("%d %b"), json.dumps(data), W)


def page(m):
    nav = "<div class=top><span>Updated %s UTC%s</span><nav><a href=digest.html>Digest</a><a href=monitor.html>All positions</a><a href=ledger.html>Ledger</a><a href='#more'>More detail</a></nav></div>" % (
        m["now"].strftime("%d %b, %H:%M"), "" if (m["age_h"] or 0) < 1 else ", <span class=bad>positions are %.1f hours old</span>" % m["age_h"])
    mv = ""
    if m.get("moved7") and abs(m["moved7"]) >= 500:
        mv = " You %s %s over the week, which is not counted as a %s." % ("took out" if m["moved7"] < 0 else "put in", usd(abs(m["moved7"])), "loss" if m["moved7"] < 0 else "gain")
    hero = ("<div class=hero><div><h1>%s</h1><p class=sub>You earned <b>%s</b> in the last 7 days and <b>%s</b> in the last 30.%s</p></div>"
            "<div><div class=cap><span>Earned over 30 days, bonuses included</span><b>%s</b></div>%s</div></div>") % (
        usd(m["total"]), usd(m["earned7"]), usd(m["earned30"]), mv, usd(m["earned30"], True), _chart(m["daily"]))
    facts = ("<div class=facts><div><div class=k>Actual APY</div><div class=v>%s</div><div class=n>on everything you own, last 30 days; one good or bad day moves it a point or two</div></div>"
             "<div><div class=k>Promised APY</div><div class=v>%s</div><div class=n>if today's rates held, on the same total</div></div>"
             "<div><div class=k>Bonuses, 30 days</div><div class=v>%s</div><div class=n>%s waiting to be claimed</div></div>"
             "<div><div class=k>Not earning</div><div class=v>%s</div><div class=n>%s</div></div></div>") % (
        pct(m["actual30"]), pct(m["promised"]), usd(m["bonus30"]), usd(m["open"]), usd(m["unknown"] + m["idle"] + m["redeem"]),
        "; ".join(x for x in ("%s waiting to be redeemed" % usd(m["redeem"]) if m["redeem"] >= 1 else "", "%s idle in the wallet" % usd(m["idle"]) if m["idle"] >= 1 else "", "%s with no yield source" % usd(m["unknown"]) if m["unknown"] >= 1 else "") if x) or "everything is working")
    bad = [p for p in m["pos"] if p["why"]]
    ok = m["sumcheck"][1] and not bad
    chk = "<details class=more style='margin:14px 2px 0'><summary>Self-check: %s</summary><div style='max-width:80ch'>Every refresh compares each number with a second source: each position's value with the wallet data, its yield with how much the token really grew, its borrow rate with the interest really charged, and the sum of everything (%s) with Rabby's total (%s). A return that fails is hidden until it agrees.%s</div></details>" % (
        "all %d positions and the total agree with a second source" % len(m["pos"]) if ok else "%d of %d positions agree with a second source%s" % (len(m["pos"]) - len(bad), len(m["pos"]), "" if m["sumcheck"][1] else "; the total does NOT match Rabby"),
        usd(m["sumcheck"][0]), usd(m["total"]), "".join("<br>%s / %s on %s: %s." % (E(str(p["sup"])), E(str(p["bor"])), E(p["proto"]), E("; ".join(p["why"]))) for p in bad))
    a = m["alerts"]
    li = lambda xs: "<ul>" + "".join("<li>%s</li>" % E(x) for x in xs) + "</ul>"
    act = "<div class='act%s'><h2>%s</h2>%s%s</div>" % (
        "" if a["act"] else " none", "Needs your attention" if a["act"] else "Nothing needs your attention", li(a["act"]) if a["act"] else "",
        "<details class=more><summary>%d more worth watching</summary>%s</details>" % (len(a["watch"]), li(a["watch"])) if a["watch"] else "")

    vals = [abs(x) for p in m["pos"] for x in (p["promised"], p["actual"]) if x is not None]
    top = min(max(vals or [10]), 60.0)
    neg = min(25.0, max([-x for p in m["pos"] for x in (p["promised"], p["actual"]) if x is not None and x < 0] or [0.0]))
    z = neg / (neg + top) * 100
    at = lambda v: z + max(-neg, min(top, v)) / (neg + top) * 100
    rows = ""
    for p in m["pos"]:
        ac, pr = p["actual"], p["promised"]
        bar = "<s style='left:%.1f%%'></s>" % z
        if ac is not None:
            x = at(ac)
            bar += "<i style='left:%.1f%%;width:%.1f%%'></i>" % (z, max(0.6, x - z)) if ac >= 0 else "<i class=neg style='left:%.1f%%;width:%.1f%%'></i>" % (x, max(0.6, z - x))
        if pr is not None:
            bar += "<u style='left:%.1f%%'></u>" % at(pr)
        act_txt = "<span class=mut>redeeming</span>" if p["redeem"] else "<span class=mut title='gains are booked when the period ends'>at period end</span>" if "period ends" in p["src"] or "as read on" in p["src"] else pct(ac) if ac is not None else "<span class=mut title='less than two weeks of history, too little to work out a yearly rate'>%.0f days</span>" % p["days"] if p["days"] else "<span class=mut>new</span>"
        b = p["bonus"]
        bt = " and ".join(x for x in ("%s on what you supply" % pct(b["sup"], 2) if b["sup"] else "", "%s off your borrow rate" % pct(b["bor"], 2) if b["bor"] else "") if x) or "none"
        dx = "".join("<div><dt>%s</dt><dd>%s</dd></div>" % (k, v) for k, v in (
            ("Token yield, with bonus", pct(p["yield"], 2)), ("Borrow rate, after bonus", pct(p["borrow"], 2) if p["bor"] else "no debt"), ("Leverage", "%.1fx" % p["lev"] if p["lev"] else "–"),
            ("Health", "%.3f" % p["health"] if p["health"] else "–"), ("Live bonus", bt), ("Bonus ends", E(p["bonus_end"] or "–")), ("History used", "%.0f days" % p["days"])))
        for y in p["why"]:
            dx += "<div class='w bad'>Self-check, %s</div>" % E(y)
        if p["src"]:
            dx += "<div class=w>Where the rates come from: %s</div>" % E(p["src"])
        rows += ("<details class=p><summary class=r><div class=nm><b>%s%s</b><span>%s, %s</span></div><div class=num>%s</div><div class=bar>%s</div><div class=num>%s</div><div class='num %s'>%s</div><div class='num %s'>%s</div></summary><dl class=dx style='margin:0'>%s</dl></details>") % (
            E(str(p["sup"])), " / " + E(p["bor"]) if p["bor"] else "", E(p["proto"]), E(p["chain"]) + (", " + E(p["desc"]) if p["desc"] else ""), usd(p["net"]), bar, pct(pr), "bad" if ac is not None and ac < 0 else "", act_txt,
            "good" if (p["earned"] or 0) > 0 else "bad" if (p["earned"] or 0) < -20 else "", usd(p["earned"], True) if p["earned"] is not None else "–", dx)
    apy = ("<section><h2>Promised vs actual APY</h2><p>Promised is what today's rates add up to, with leverage and bonuses. Actual is what the position really earned, per year, over up to 30 days; positions younger than 14 days show their age instead, because a few days of price ticks give silly yearly rates. Tap a row for its rates.</p>"
           "<div class=key><span><i></i>Actual</span><span><u></u>Promised</span></div><div class=box><div class='r hd'><div>Position</div><div class=num>Value</div><div></div><div class=num>Promised</div><div class=num>Actual</div><div class=num>Earned</div></div>%s</div></section>") % rows

    cr = ""
    for c in m["caps"]:
        cell = lambda v, bad: "<td class='%s'>%s</td>" % (tone(v, bad), pct(v, 1 if v is not None and abs(v) < 10 else 0, True))
        cr += "<tr><td><b>%s</b></td><td>%s</td><td>%s</td>%s%s%s<td>%s</td><td>%s</td>%s</tr>" % (
            E(c["sym"]), usd(c["held"]), big(c["mcap"]) + (" <span class=mut>(%s)</span>" % c["old"].strftime("%d %b") if c["old"] else ""), cell(c["ch"][1], -3), cell(c["ch"][7], -8), cell(c["ch"][30], -20), _spark(c["pts"]),
            big(c["chain_now"]), cell(c["chain"][30], -20))
    caps = ("<section><h2>Market cap</h2><p>From CoinGecko. On-chain supply is the second source: it counts the tokens on their main chain, so it can be lower.</p><div class='box t'><table><thead><tr><th>Token</th><th>You hold</th><th>Market cap</th><th>1 day</th><th>7 days</th><th>30 days</th><th>30-day trend</th><th>On-chain</th><th>On-chain, 30 days</th></tr></thead><tbody>%s</tbody></table></div></section>") % cr
    nr = ""
    for x in m["nav"]:
        f4 = lambda v: "–" if v is None else "$%.4f" % v
        nr += "<tr><td><b>%s</b></td><td>%s</td><td>%s</td><td class='%s'>%s</td><td>%s</td><td class='%s'>%s</td><td class='%s'>%s</td></tr>" % (
            E(x["sym"]), f4(x["nav"]), f4(x["px"]), "bad" if x["gap"] is not None and x["gap"] <= -1 else "", pct(x["gap"], 2, True), pct(x["gap7"], 2, True),
            "bad" if x["nav7"] is not None and x["nav7"] < -0.02 else "", pct(x["nav7"], 2, True), "bad" if x["nav14"] is not None and x["nav14"] < -0.02 else "", pct(x["nav14"], 2, True))
    navs = ("<section><h2>NAV vs market price</h2><p>NAV is what the issuer says one token is worth. The gap is what the market pays above or below that, and what you would lose by selling now instead of redeeming.</p><div class='box t'><table><thead><tr><th>Token</th><th>NAV</th><th>Market price</th><th>Gap now</th><th>Gap a week ago</th><th>NAV, 7 days</th><th>NAV, 14 days</th></tr></thead><tbody>%s</tbody></table></div></section>") % nr
    wl = "".join("<tr><td><b>%s</b></td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (E(w["sym"]), E(w["chain"] or ""), "{:,.0f}".format(w["amount"]), usd(w["usd"]), pct(w["yield"], 1) if w["yield"] is not None else "0%") for w in m["wallet"])
    wal = "<section><h2>In your wallet</h2><div class='box t'><table><thead><tr><th>Token</th><th>Chain</th><th>Amount</th><th>Value</th><th>Token's own yield</th></tr></thead><tbody>%s</tbody></table></div></section>" % wl if wl else ""
    more = "<section id=more><h2>More detail</h2><div class=idx>%s</div></section>" % "".join("<a href=%s><b>%s</b><span>%s</span></a>" % (h, E(t), E(d)) for h, t, d in INDEX)
    ch = "".join("<tr><td>%s</td><td>%s</td></tr>" % (E(x["msg"]), x["at"].strftime("%d %b, %H:%M")) for x in m["changes"])
    chg = "<section><h2>New and closed positions</h2><p>Your wallets are re-read about every 30 minutes, day and night. If they could not be read for 4 hours, that shows up under what needs your attention.</p><div class='box t'><table style='min-width:0'><tbody>%s</tbody></table></div></section>" % (ch or "<tr><td>None in the last 7 days</td></tr>")
    return _shell("My DeFi", nav + hero + facts + chk + act + chg + apy + caps + navs + wal + more, m)


def digest_page(m, text):
    return _shell("DeFi digest", "<div class=top><a href=index.html>Back to the main page</a></div><pre>%s</pre>" % E(text), m)
