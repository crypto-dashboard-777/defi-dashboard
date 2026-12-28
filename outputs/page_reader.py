#!/usr/bin/env python3
"""Read the lending pages themselves, in watch-only mode, with a headless browser.

No login and no keys: the page is opened with the public wallet address only (Aave's own
"watch wallet" mode). What is read is what a person sees on the page: the supply-row APY
(on Aave that is the incentive / bonus), every debt row with its rate AFTER incentives,
health factor, net worth.

Output: outputs/monitor/readings/cloud_pages.json in the same format Grokbot posts
({"readings":[{key,label,url,ts,source,values,note}]}), so market_monitor.py picks the
newest reading per key whoever made it.

Run order: refresh_positions.py -> page_reader.py -> market_monitor.py
The list of pages comes from grokbot_jobs.json, which the monitor rewrites every run from
the positions actually held, so a new Aave market is read without editing this file.
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "outputs" / "monitor" / "readings" / "cloud_pages.json"
WALLET = os.environ.get("DEBANK_WALLET", "0xe16be042f9433779909a972669be3a2003956348")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0.0.0 Safari/537.36")
NOT_A_TOKEN = {"ASSET", "ASSETS", "BALANCE", "APY", "COLLATERAL", "DEBT", "AVAILABLE", "Hide", "Show", "Supply", "Withdraw",
               "Swap", "Borrow", "Repay", "Switch", "Details", "Claim", "Balance", "Collateral", "E-Mode", "Dashboard",
               "Markets", "Savings", "More", "V3", "V4"}


def num(t):
    """'40.18K' -> 40180.0, '53,236.20' -> 53236.2, '-39.40' -> -39.4; None if not a number."""
    m = re.fullmatch(r"(-?[\d,]*\.?\d+)([KMB]?)", str(t).strip().replace("$", "").upper())
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "")) * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2)]
    except ValueError:
        return None


def after(tok, label, span=5):
    """First number within `span` tokens after `label`."""
    if label not in tok:
        return None
    i = tok.index(label)
    for t in tok[i + 1:i + 1 + span]:
        n = num(t)
        if n is not None:
            return n
    return None


def section(tok, start, end):
    if start not in tok:
        return []
    i = tok.index(start)
    j = tok.index(end, i) if end in tok[i:] else len(tok)
    return tok[i + 1:j]


def rows(tok):
    """Token rows of a 'Your Supplies' / 'Your Borrows' table: SYMBOL, amount, $, usd, apy, %."""
    out, i = [], 0
    while i < len(tok):
        t = tok[i]
        if (re.fullmatch(r"[A-Za-z][A-Za-z0-9.+\-]{1,24}", t) and t not in NOT_A_TOKEN and i + 1 < len(tok)
                and (num(tok[i + 1]) is not None or tok[i + 1] == "<")):
            nums, usd, usd_next, j = [], None, False, i + 1
            while j < len(tok) and tok[j] != "%":
                if tok[j] == "$":
                    usd_next = True
                elif num(tok[j]) is not None:
                    if usd_next:
                        usd, usd_next = num(tok[j]), False
                    else:
                        nums.append(num(tok[j]))
                elif tok[j] != "<":
                    break
                j += 1
            if j < len(tok) and tok[j] == "%" and len(nums) >= 2:
                out.append({"sym": t, "amount": nums[0], "usd": usd, "apy": nums[-1]})
                i = j + 1
                continue
        i += 1
    return out


def parse_aave(text, collateral):
    """Aave V3 dashboard text -> reading values, or None if the page did not load properly."""
    tok = [x.strip() for x in text.split("\n") if x.strip()]
    net, hf = after(tok, "Net worth"), after(tok, "Health factor")
    sup = rows(section(tok, "Your Supplies", "Assets To Supply"))
    bsec = section(tok, "Your Borrows", "Assets To Borrow")
    bor = rows(bsec)
    if net is None or not sup:
        return None, "page did not show net worth and supplies"
    col = [r for r in sup if r["sym"].lower() == str(collateral).lower()]
    col = col[0] if col else max(sup, key=lambda r: r["usd"] or 0)
    debts = {r["sym"]: {"amount": r["amount"], "usd": r["usd"], "apy": r["apy"]} for r in bor if (r["usd"] or 0) >= 1}
    debt_usd = sum(d["usd"] for d in debts.values())
    v = {"net_apy": after(tok, "Net APY"), "health": hf, "net_value_usd": net, "available_rewards_usd": after(tok, "Available rewards"),
         "supply_apy": col["apy"], "collateral_usd": col["usd"], "collateral_tokens": col["amount"],
         "supplies": {r["sym"]: {"amount": r["amount"], "usd": r["usd"], "apy": r["apy"]} for r in sup if (r["usd"] or 0) >= 1}}
    if debts:
        v["debts"] = debts
        v["debt_usd"] = round(debt_usd, 2)
        # each row's APY is what the page shows for that token, incentives already taken off
        v["borrow_apy"] = round(sum(d["usd"] * d["apy"] for d in debts.values()) / debt_usd, 4)
        v["borrow_apy_before_incentives"] = after(bsec, "APY")
        v["borrow_power_used"] = after(bsec, "Borrow power used")
    note = "Supply %s %.2f%% (row APY = Aave incentive/bonus). Borrow rows: %s. Read by the cloud job in watch-only mode." % (
        col["sym"], col["apy"], "; ".join("%s $%.0f at %.2f%%" % (s, d["usd"], d["apy"]) for s, d in debts.items()) or "none")
    return v, note


def read_morpho(ctx, jobs, stamp):
    """Morpho's own pages, no login: the portfolio page of the wallet (every borrow position: rate, health, utilization,
    interest accrued) and each market's page (rate now, 6h / 24h / 7d averages, and the reward paid to borrowers)."""
    out = {}
    mj = [j for j in jobs if j.get("protocol") == "Morpho"]
    if not mj:
        return out
    page = ctx.new_page()
    try:
        page.goto("https://app.morpho.org/portfolio/" + WALLET, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector("text=Borrow positions", timeout=45000)
        page.wait_for_timeout(9000)
        cells = page.eval_on_selector_all("a[href]", "els => els.map(e => [e.getAttribute('href'), (e.innerText||'').replace(/\\s+/g,' ').trim()])")
    except Exception as e:  # noqa: BLE001
        print("[pages] Morpho portfolio FAILED:", str(e)[:120])
        page.close()
        return out
    page.close()
    rows = {}
    for href, txt in cells:
        if href and re.search(r"/0x[0-9a-fA-F]{64}/", href) and txt:
            rows.setdefault(href, []).append(txt)
    for href, c in rows.items():
        m = re.match(r"/([a-z0-9\-]+)/[a-z]+/(0x[0-9a-fA-F]{64})/([a-z0-9]+)-(.+)$", href)
        if not m or len(c) < 5:
            continue
        net, mid, loan, col = m.group(1), m.group(2), m.group(3), m.group(4)
        j = next((x for x in mj if str(x.get("chain", "")).lower().split()[0] == net.split("-")[0] and str(x.get("collateral", "")).lower() == col
                  and loan in [str(d).lower() for d in (x.get("debts") or [])]), None)
        if not j:
            continue
        usd = [num(t.split("$")[-1]) for t in c if "$" in t]
        pct = [num(t.rstrip("%")) for t in c if t.endswith("%")]
        hf = next((num(t) for t in c if re.fullmatch(r"\d+\.\d+", t)), None)
        if len(usd) < 2 or not pct:
            continue
        v = {"borrow_apy": pct[0], "health": hf, "utilization": pct[1] if len(pct) > 1 else None, "debt_usd": usd[0], "collateral_usd": usd[1],
             "net_value_usd": round(usd[1] - usd[0], 2), "accrued_interest_usd": usd[2] if len(usd) > 2 else None, "market_id": mid}
        note = "Morpho portfolio page: rate %.2f%%" % pct[0]
        mp = ctx.new_page()
        try:        # the market's page: what that rate is made of
            mp.goto("https://app.morpho.org" + href, wait_until="domcontentloaded", timeout=60000)
            mp.wait_for_selector("text=Instantaneous Rate", timeout=45000)
            mp.wait_for_timeout(5000)
            t = re.sub(r"\n+", " | ", mp.inner_text("body"))

            def g(rx):
                x = re.search(rx, t)
                return float(x.group(1)) if x else None
            v["borrow_apy"] = g(r"Borrow Rate \(6h\) \| ([\d.]+) \| %") or v["borrow_apy"]
            v["native_rate"] = g(r"Native Rate \| ([\d.]+)%")
            rw = re.search(r"Native Rate \| [\d.]+% \| ([A-Za-z0-9.]+) \| -([\d.]+)%", t)
            if rw:
                v["reward_token"], v["reward_apr"] = rw.group(1), float(rw.group(2))
            v["instant_rate"], v["avg_24h"], v["avg_7d"] = g(r"Instant \| ([\d.]+)%"), g(r"24h average \| ([\d.]+)%"), g(r"7D average \| ([\d.]+)%")
            note = "Morpho market page: Borrow Rate (6h) %.2f%%%s; instant %s%%, 24h average %s%%, 7D average %s%% (market rates before any reward)." % (
                v["borrow_apy"], (" = market rate %s%% less %.2f%% %s reward" % (v.get("native_rate"), v["reward_apr"], v["reward_token"])) if rw else "",
                v["instant_rate"], v["avg_24h"], v["avg_7d"])
        except Exception as e:  # noqa: BLE001
            note += " (market page not read: %s)" % str(e)[:60]
        mp.close()
        out[j["key"]] = {"key": j["key"], "label": "Morpho %s %s" % (j.get("chain"), j.get("collateral")), "url": "https://app.morpho.org" + href,
                         "ts": stamp(), "source": "cloud browser (watch-only)", "values": v, "note": note}
        print("[pages] %s: rate %.2f%% (market %s%%, reward %s%%, instant %s%%, 24h %s%%, 7d %s%%), health %s" % (
            j["key"], v["borrow_apy"], v.get("native_rate"), v.get("reward_apr"), v.get("instant_rate"), v.get("avg_24h"), v.get("avg_7d"), hf))
    return out


# token: (page, pattern of the yearly rate, pattern of the NAV or None). Text is the page's visible text joined with " | ".
ISSUERS = {
    "PRIME": ("https://www.hastra.io/prime", r"Current APY \| ([\d.]+)%", None),
    "ONyc": ("https://app.onre.finance/earn", r"APY \| ([\d.]+)% \| AUM", r"Price NAV \| \$([\d.]+)"),
    "mF-ONE": ("https://midas.app/mF-ONE", r"APY[^%]{0,60}?([\d.]+)%", r"Price \|? ?\$([\d.]+)"),
    "mGLOBAL": ("https://midas.app/mGLOBAL", r"APY[^%]{0,60}?([\d.]+)%", r"Price \|? ?\$([\d.]+)"),
    # D2's vault on Base (HYPE++ Base): lifetime APR. Its value only moves when a trading period ends, so its page is the only live source.
    "D2.finance": ("https://d2.finance/strategies", r"\| Base \| FLAGSHIP \| USDC \|[^%]*% \| ([\d.]+)%", None),
}


def read_issuers(ctx, jobs, old, stamp):
    """The issuer's own page for tokens we hold: its live rate. Read at most once an hour."""
    held, out = {str(j.get(k)) for j in jobs for k in ("collateral", "protocol")}, {}
    for sym, (url, rx, nx) in ISSUERS.items():
        key = "yield:" + sym
        if sym not in held:
            continue
        try:
            if (datetime.now(timezone.utc) - datetime.fromisoformat(old[key]["ts"].replace("Z", "+00:00"))).total_seconds() < 3000:
                continue
        except Exception:  # noqa: BLE001
            pass
        page = ctx.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(8000)
            t = re.sub(r"\s*\n+\s*", " | ", page.inner_text("body"))
            m = re.search(rx, t)
            if m and 0 < float(m.group(1)) < 40:
                v = {"apy": float(m.group(1))}
                n = re.search(nx, t) if nx else None
                if n:
                    v["nav"] = float(n.group(1))
                out[key] = {"key": key, "label": sym, "url": url, "ts": stamp(), "source": "cloud browser", "values": v, "note": t[max(0, m.start() - 60):m.end() + 60]}
                print("[pages] %s: %.2f%% %s" % (key, v["apy"], v.get("nav", "")))
            else:
                print("[pages] %s: no rate found on the page" % key)
        except Exception as e:  # noqa: BLE001
            print("[pages] %s FAILED: %s" % (key, str(e)[:100]))
        page.close()
    return out


def main():
    try:
        jobs = json.load(open(ROOT / "grokbot_jobs.json")).get("positions", [])
    except Exception as e:  # noqa: BLE001
        print("[pages] no grokbot_jobs.json:", e)
        return 0
    todo = [j for j in jobs if j.get("key", "").startswith("pos:aavev3-") and "marketName=" in (j.get("url") or "")]
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[pages] playwright not installed - skipping page readings", file=sys.stderr)
        return 0
    try:
        old = {r["key"]: r for r in json.load(open(OUT)).get("readings", [])}
    except Exception:  # noqa: BLE001
        old = {}
    live = {j["key"] for j in jobs}
    old = {k: r for k, r in old.items() if k in live or k.startswith("yield:")}       # drop readings of positions that no longer exist
    done = 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context(user_agent=UA, viewport={"width": 1500, "height": 1400})
        ctx.add_init_script("try{localStorage.setItem('readOnlyModeAddress','%s');"
                            "localStorage.setItem('walletProvider','read_only_mode');}catch(e){}" % WALLET)
        for j in todo:
            page, v, note = ctx.new_page(), None, ""
            for attempt in (1, 2):
                try:
                    page.goto(j["url"], wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_selector("text=Your Supplies", timeout=45000)
                    page.wait_for_timeout(8000)       # balances and incentive rates load after the frame
                    v, note = parse_aave(page.inner_text("body"), j.get("collateral"))
                except Exception as e:  # noqa: BLE001
                    v, note = None, str(e)[:120]
                if v:
                    break
            page.close()
            if not v:
                print("[pages] FAILED %s: %s" % (j["key"], note))
                continue
            old[j["key"]] = {"key": j["key"], "label": "%s %s %s" % (j.get("protocol"), j.get("chain"), j.get("collateral")),
                             "url": j["url"], "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "source": "cloud browser (watch-only)", "values": v, "note": note}
            done += 1
            print("[pages] %s: net $%.0f, health %s, bonus %.2f%%, borrow %s%% (%d debt rows)" % (
                j["key"], v["net_value_usd"], v["health"], v["supply_apy"], v.get("borrow_apy", "-"), len(v.get("debts", {}))))
        try:
            mo = read_morpho(ctx, jobs, lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            old.update(mo)
            done += len(mo)
        except Exception as e:  # noqa: BLE001
            print("[pages] Morpho FAILED:", str(e)[:150])
        try:
            old.update(read_issuers(ctx, jobs, old, lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
        except Exception as e:  # noqa: BLE001
            print("[pages] issuers FAILED:", str(e)[:150])
        browser.close()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"readings": list(old.values())}, indent=1))
    print("[pages] read %d pages (Aave V3: %d wanted, Morpho: %d wanted)" % (done, len(todo), len([j for j in jobs if j.get("protocol") == "Morpho"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
