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
    m = re.fullmatch(r"(-?[\d,]*\.?\d+)([KMB]?)", str(t).strip().replace("$", ""))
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
    v = {"net_apy": after(tok, "Net APY"), "health": hf, "net_value_usd": net,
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


def main():
    try:
        jobs = json.load(open(ROOT / "grokbot_jobs.json")).get("positions", [])
    except Exception as e:  # noqa: BLE001
        print("[pages] no grokbot_jobs.json:", e)
        return 0
    todo = [j for j in jobs if j.get("key", "").startswith("pos:aavev3-") and "marketName=" in (j.get("url") or "")]
    if not todo:
        print("[pages] no Aave V3 pages to read")
        return 0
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
    old = {k: r for k, r in old.items() if k in live}       # drop readings of positions that no longer exist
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
        browser.close()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"readings": list(old.values())}, indent=1))
    print("[pages] read %d of %d Aave pages" % (done, len(todo)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
