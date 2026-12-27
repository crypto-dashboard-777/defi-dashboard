#!/usr/bin/env python3
"""Bonuses (incentives) from Merkl, which pays Aave's, Morpho's and Fluid's reward programmes.

What this wallet earned per campaign, what is not claimed yet, and the live rate of each campaign. A live rate counts
only if Merkl shows the campaign paying THIS wallet; campaigns that merely fit a position are listed as not counted.
Used by market_monitor.py. Read-only: public wallet address, no login, no keys.
"""
import html
import json
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.merkl.xyz/v4"
CHAINS = {"Ethereum": 1, "Monad": 143, "Plasma": 9745, "Arbitrum": 42161, "Arc": 5042, "Base": 8453, "Mantle": 5000}


def _get(path):
    req = urllib.request.Request(API + path, headers={"User-Agent": "Mozilla/5.0", "accept": "application/json"})
    err = None
    for i in range(3):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(1.5 * (i + 1))
    raise err


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def usdt(sym):
    """USDT0 and USDT are the same debt; APIs name it either way depending on the chain."""
    return "USDT" if str(sym).replace("\u20ae", "T") in ("USDT", "USDT0") else str(sym)


def target(name, action, chain, holds):
    """(position id, 'sup' | 'bor') a campaign belongs to, from the campaign's own name; (None, side) if nothing we hold fits."""
    nm = re.sub(r"\s+", " ", str(name or "")).strip()
    side = {"LEND": "sup", "BORROW": "bor"}.get(action)
    if not side:
        return None, None
    m = re.match(r"(?:Lend|Supply|Borrow) (\S+) on (Aave V4|Aave)$", nm, re.I)
    if m:
        want = ("Aave V4" if m.group(2).lower() == "aave v4" else "Aave V3", m.group(1) if side == "sup" else None, m.group(1) if side == "bor" else None)
    else:
        m = re.match(r"Borrow (\S+) on (\S+)/(\S+) [\d.]+%$", nm, re.I)
        w = "Morpho"
        if not m:
            m = re.match(r"Borrow (\S+) from Fluid (\S+)/(\S+) Vault$", nm, re.I)
            w = "Fluid"
        if not m:
            return None, side
        want = (w, m.group(2), m.group(3))
    for h in holds:
        if h["protocol"] != want[0] or h["chain"] != chain:
            continue
        debts = {usdt(t).lower() for t, _a in (h.get("bors") or [])} | {usdt(h.get("bor")).lower()}
        if (want[1] is None or str(h["sup"]).lower() == want[1].lower()) and (want[2] is None or usdt(want[2]).lower() in debts):
            return h["id"], side
    return None, side


def debt_share(h, name):
    """Part of the position's debt a borrow bonus applies to (a position can owe several tokens; the bonus is on one)."""
    m = re.match(r"Borrow (\S+) ", str(name or ""))
    bors = h.get("bors") or []
    tot = sum(a for _t, a in bors)
    if not m or not tot:
        return 1.0
    return sum(a for t, a in bors if usdt(t).lower() == usdt(m.group(1)).lower()) / tot


class Bonuses:
    def __init__(self, mon_dir, wallet):
        self.mon, self.wallet = mon_dir, wallet
        self.rows, self.live, self.missed, self.px, self.ok, self.ends = [], [], [], {}, False, []

    # ------------------------------------------------------------------ fetch
    def fetch(self, holds):
        self.rows, self.live, self.missed, self.px, self.ok = [], [], [], {}, False
        cp = self.mon / "cache" / "merkl_campaigns.json"
        try:
            cache = json.load(open(cp))
        except Exception:  # noqa: BLE001
            cache = {}
        opps, claimed, good, now = {}, {}, 0, time.time()
        for chain, cid in CHAINS.items():
            try:
                d = _get("/users/%s/rewards?chainId=%d" % (self.wallet, cid))
                good += 1
            except Exception as e:  # noqa: BLE001
                print("merkl failed", chain, str(e)[:80], file=sys.stderr)
                continue
            for w in [w for x in d or [] for w in (x.get("rewards") or [])]:
                tk = w.get("token") or {}
                sym, dec, px = str(tk.get("symbol")), 10 ** int(tk.get("decimals") or 18), _num(tk.get("price"))
                if px is None:
                    px = 1.0 if "USD" in sym.upper() or sym == "GHO" else 0.0
                k = "%s|%s" % (chain, sym)
                claimed[k] = claimed.get(k, 0.0) + int(w.get("claimed") or 0) / dec
                self.px[k] = px
                for b in w.get("breakdowns") or []:
                    amt, pen, cl = (int(b.get(q) or 0) / dec for q in ("amount", "pending", "claimed"))
                    if (amt + pen) * px >= 0.005:
                        self.rows.append({"chain": chain, "token": sym, "opp": str(b.get("opportunityId")), "camp": b.get("campaignId"),
                                          "earned_usd": (amt + pen) * px, "open_usd": (amt - cl + pen) * px})
        for r in self.rows:
            o, c = r["opp"], cache.get(r["camp"])
            if (c is None or c["t1"] > now - 4 * 86400) and o not in opps:      # just-ended ones too, to see whether they were renewed
                try:
                    q = _get("/opportunities/%s/campaigns" % o)
                    opps[o] = {"status": q.get("status"), "apr": _num(q.get("apr")) or 0.0}
                    for x in q.get("campaigns") or []:
                        cache[x["campaignId"]] = {"t0": int(x["startTimestamp"]), "t1": int(x["endTimestamp"]), "name": q.get("name"), "action": q.get("action"), "opp": o}
                    time.sleep(0.2)
                except Exception as e:  # noqa: BLE001
                    opps[o] = {}
                    print("merkl campaign failed", o, str(e)[:80], file=sys.stderr)
            c = cache.get(r["camp"]) or {}
            r.update({"t0": c.get("t0"), "t1": c.get("t1"), "name": c.get("name")})
            r["pid"], r["side"] = target(c.get("name"), c.get("action"), r["chain"], holds)
            if r["pid"] and (opps.get(o) or {}).get("status") == "LIVE" and c["t0"] <= now <= c["t1"] and not any(x["opp"] == o for x in self.live):
                h = next(h for h in holds if h["id"] == r["pid"])
                sh = debt_share(h, r["name"]) if r["side"] == "bor" else 1.0
                self.live.append({"opp": o, "pid": r["pid"], "side": r["side"], "apr": opps[o]["apr"], "eff": opps[o]["apr"] * sh, "name": r["name"]})
        for chain in sorted({h["chain"] for h in holds} & set(CHAINS)):
            try:
                for q in _get("/opportunities?chainId=%d&status=LIVE&items=100" % CHAINS[chain]) or []:
                    pid, _side = target(q.get("name"), q.get("action"), chain, holds)
                    if pid and (_num(q.get("apr")) or 0) > 0.05 and not any(x["opp"] == str(q.get("id")) for x in self.live):
                        self.missed.append({"pid": pid, "name": q.get("name"), "apr": _num(q.get("apr"))})
            except Exception as e:  # noqa: BLE001
                print("merkl live list failed", chain, str(e)[:80], file=sys.stderr)
        # when each bonus ends, and whether a next round is already published
        self.ends = []
        for o in {r["opp"] for r in self.rows if r["pid"]}:
            mine = [r for r in self.rows if r["opp"] == o and r.get("t1")]
            if not mine or not opps.get(o):
                continue
            t1 = max(r["t1"] for r in mine)
            nxt = [c for c in cache.values() if c.get("opp") == o and c["t1"] > t1 + 3600]
            if t1 > now - 3 * 86400:
                self.ends.append({"opp": o, "pid": mine[0]["pid"], "side": mine[0]["side"], "name": mine[0]["name"], "end": t1, "renewed": bool(nxt), "apr": opps[o]["apr"]})
        self.ok = good == len(CHAINS)
        try:
            cp.parent.mkdir(parents=True, exist_ok=True)
            json.dump(cache, open(cp, "w"))
            if self.ok:      # claimed so far, logged when it changes: a claim lands in the wallet and is not new money
                lp, cur = self.mon / "log" / "merkl_claimed.jsonl", {k: round(v, 4) for k, v in claimed.items()}
                last = json.loads(lp.read_text().strip().split("\n")[-1])["c"] if lp.exists() else None
                if cur != last:
                    with open(lp, "a") as fh:
                        fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "c": cur}) + "\n")
        except Exception as e:  # noqa: BLE001
            print("merkl cache failed:", str(e)[:80], file=sys.stderr)

    # ------------------------------------------------------------------ use
    def rate(self, pid):
        """{'sup': pct, 'bor': pct} of live bonuses paying this wallet on this position."""
        out = {"sup": 0.0, "bor": 0.0}
        for x in self.live:
            if x["pid"] == pid:
                out[x["side"]] += x["eff"]
        return out

    def open_usd(self):
        return sum(r["open_usd"] for r in self.rows)

    def window(self, end, days):
        """(earned $, {pid: $}, claimed $) over the window. Merkl gives one total per campaign (1-2 weeks each), so a campaign
        only partly inside the window counts pro rata by time. Tokens are valued at today's price."""
        e_, s_ = end.timestamp(), (end - timedelta(days=days)).timestamp()
        tot, per, cl = 0.0, {}, 0.0
        for r in self.rows:
            if not r.get("t0"):
                continue
            t1 = min(r["t1"], time.time())      # what was earned so far is spread from the campaign's start until now
            if t1 <= r["t0"]:
                continue
            x = r["earned_usd"] * max(0.0, min(t1, e_) - max(r["t0"], s_)) / (t1 - r["t0"])
            if x > 0:
                tot += x
                per[r["pid"]] = per.get(r["pid"], 0.0) + x
        try:
            pts = [json.loads(q) for q in open(self.mon / "log" / "merkl_claimed.jsonl") if q.strip()]
            before = [q for q in pts if datetime.fromisoformat(q["ts"]).timestamp() <= s_]
            a, b = (before[-1] if before else pts[0])["c"], pts[-1]["c"]
            cl = sum(max(0.0, b[k] - a.get(k, 0.0)) * self.px.get(k, 0.0) for k in b)
        except Exception:  # noqa: BLE001
            pass
        return tot, per, cl

    def table(self, end):
        if not self.rows:
            return "<h2>Bonuses</h2><p class='mut'>Merkl could not be read on this run, so bonuses are missing from the earned figures.</p>"
        w7, w30, op = self.window(end, 7), self.window(end, 30), {}
        for r in self.rows:
            op[r["pid"]] = op.get(r["pid"], 0.0) + r["open_usd"]

        def m(x):
            return "-" if abs(x) < 0.005 else "${:,.2f}".format(x)
        rows = ""
        pids = [k for k in set(w30[1]) | set(op) | {x["pid"] for x in self.live} if k]
        for k in sorted(pids, key=lambda k: -w30[1].get(k, 0.0)) + [None]:
            lv = [x for x in self.live if k and x["pid"] == k]
            live = "<br>".join("%.2f%% %s" % (x["apr"], "on what you supply" if x["side"] == "sup" else "off your borrow rate") for x in lv) or "-"
            nm = "Closed positions and older campaigns" if k is None else "%s %s %s / %s" % tuple(html.escape(q) for q in k.split("|")[:4])
            rows += "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (nm, live, m(w7[1].get(k, 0.0)), m(w30[1].get(k, 0.0)), m(op.get(k, 0.0)))
        rows += "<tr><td><b>Total</b></td><td></td><td><b>%s</b></td><td><b>%s</b></td><td><b>%s</b></td></tr>" % (m(w7[0]), m(w30[0]), m(sum(op.values())))
        miss = "".join("<p class='mut s'>Not counted: &ldquo;%s&rdquo; (%.2f%%) is running, but Merkl shows it paying your wallet nothing.</p>" % (html.escape(x["name"]), x["apr"]) for x in self.missed)
        return ('<h2>Bonuses</h2><div class="tblw"><table><tr><th>Position</th><th>Live bonus</th><th>Earned 7d</th><th>Earned 30d</th><th>Not claimed yet</th></tr>'
                + rows + "</table></div>" + miss
                + "<p class='mut s'>From Merkl, which pays the Aave, Morpho and Fluid bonuses. Already included in the returns and earned figures above. "
                  "Merkl reports one total per campaign, so days inside a campaign are pro rata.</p>")
