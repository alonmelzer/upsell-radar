"""
Upsell Radar - a monthly upsell engine for Customer Success.

    python upsell_radar.py --data sample_data --month 2026-09 --demo          # offline, no accounts needed
    python upsell_radar.py --data <folder> --month 2026-09 --dry-run          # real HubSpot read, nothing written
    python upsell_radar.py --data <folder> --month 2026-09                    # live: create deals, send emails
    python upsell_radar.py --reset-state                                      # clear the local record

What one run does:
  1. Load + validate the CSVs (rows after the run month are ignored, bad rows skipped and logged).
  2. Skip accounts at risk of leaving (low renewal odds, or usage falling 3 months in a row).
     Check every other account against six offer rules (numbers + what customers said in meetings).
  3. Tag each opportunity mid-term or at-renewal, score it, keep the top 5 new ones per CSM.
  4. Skip any account+offer that already has a deal (CRM + local record). The rest wait in a queue.
  5. Create the deals in HubSpot (batch), then email each CSM their new ones with a link to each deal.
  6. Print a summary: created, queued, skipped (with reasons), bad rows, emails sent.

--demo swaps HubSpot and Gmail for local stand-ins: deals go to state/demo_crm.json and emails
are written to runs/emails/ as HTML. Run it twice and the second run creates nothing.
"""
import argparse
import calendar
import csv
import json
import os
import re
import smtplib
import ssl
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime
from email.message import EmailMessage
from html import escape

# ---------------------------------------------------------------- settings
HERE = os.path.dirname(os.path.abspath(__file__))
HUBSPOT = "https://api.hubapi.com"
CAP_PER_CSM = 5                       # new opportunities per CSM per month
MIDTERM_WEIGHT, AT_RENEWAL_WEIGHT = 1.0, 0.5
MAX_HOLD_MONTHS = 3                   # still not picked in its 3rd month in a row -> dropped
AT_RISK_ODDS = 30                     # renewal odds (%) at or below this -> at risk, no upsell
FALLING_MONTHS = 3                    # usage down this many months in a row -> at risk, no upsell
STATE_DIR = os.path.join(HERE, "state")
STATE_FILE = os.path.join(STATE_DIR, "created.json")   # account|offer -> deal id
QUEUE_FILE = os.path.join(STATE_DIR, "queue.json")     # held and dropped opportunities
DEMO_CRM = os.path.join(STATE_DIR, "demo_crm.json")    # --demo stand-in for HubSpot
RUNS_DIR = os.path.join(HERE, "runs")

# The six offers (illustrative names), and the fixed yearly value of the add-ons.
USAGE, AUTOMATION, PORTAL, WORKSPACE, REGION, AI = (
    "Usage tier upgrade", "Product E", "Product D",
    "Product A", "Product B", "Product C")
FIXED_VALUE = {AUTOMATION: 12000, PORTAL: 7500, REGION: 16000, AI: 8500}
PRICE_PER_EXTRA_EVENT = 0.10          # usage tier: value of each event over the contract

def cfg(name, default=""):
    return os.environ.get(name, default).strip()

# ---------------------------------------------------------------- small helpers
def num(x):
    """'12.5' -> 12.5, '' -> None, 'abc' -> raises ValueError."""
    x = (x or "").strip()
    return None if x == "" else float(x)

def month_add(ym, k):
    """'2026-11', -2 -> '2026-09'."""
    y, m = map(int, ym.split("-"))
    t = y * 12 + (m - 1) + k
    return f"{t // 12}-{t % 12 + 1:02d}"

def last_n_months(ym, n):
    return [month_add(ym, -i) for i in range(n - 1, -1, -1)]   # oldest first

def end_of_month(ym):
    y, m = map(int, ym.split("-"))
    return date(y, m, calendar.monthrange(y, m)[1])

def add_months(d, k):
    t = d.year * 12 + d.month - 1 + k
    y, m = t // 12, t % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))

def avg(values, min_count):
    v = [x for x in values if x is not None]
    return sum(v) / len(v) if len(v) >= min_count else None

def money(v):
    return f"${v:,.0f}"

def short(text, n=200):
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 3] + "..."

def plural(n, one, many):
    return one if n == 1 else many

ID_RE = re.compile(r"^AC-\d{4}$")
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")

# ---------------------------------------------------------------- 1. load + validate
MONTHLY_FILES = {
    # file: (required numeric columns, optional numeric columns)
    "usage_monthly": (["usage_events"], ["intl_share", "avg_resolution_days"]),
    "billing_monthly": (["plan_mrr", "total_mrr"], ["usage_mrr"]),
    "product_monthly": ([], ["automation_live", "portal_live"]),
}

def read_csv(folder, name):
    path = os.path.join(folder, name + ".csv")
    if not os.path.exists(path):
        sys.exit(f"ERROR: {path} not found")
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))

def load_data(folder, run_month, log):
    """Returns accounts, monthly indexes and notes. Every skipped row goes to log['bad_rows']."""
    bad = log["bad_rows"]

    accounts = {}
    for i, r in enumerate(read_csv(folder, "accounts"), start=2):
        aid = r["account_id"].strip()
        if not ID_RE.match(aid):
            bad.append(("accounts", i, f"bad account_id '{aid}'")); continue
        if aid in accounts:
            bad.append(("accounts", i, f"duplicate account {aid}")); continue
        try:
            allowance = num(r["contract_usage_per_year"])
            region_live = num(r["multi_region_live"]) or 0
            odds = num(r.get("renewal_odds"))
        except ValueError as e:
            bad.append(("accounts", i, f"{aid}: non-numeric value ({e})")); continue
        renewal = None
        if r["renewal_date"].strip():
            try:
                renewal = datetime.strptime(r["renewal_date"].strip(), "%Y-%m-%d").date()
            except ValueError:
                bad.append(("accounts", i, f"{aid}: bad renewal_date '{r['renewal_date']}' -> treated as blank"))
        accounts[aid] = {
            "account_id": aid,
            "csm": r["csm_code"].strip() or "UNASSIGNED",
            "renewal": renewal,
            "rolling": r["renewal_date_rolling"].strip() == "1",
            "allowance": allowance,
            "region_live": region_live == 1,
            "renewal_odds": odds,
        }

    monthly = {}
    for name, (required, optional) in MONTHLY_FILES.items():
        idx = defaultdict(dict)          # idx[account][month] = {column: value}
        for i, r in enumerate(read_csv(folder, name), start=2):
            aid, m = r["account_id"].strip(), r["month"].strip()
            if not ID_RE.match(aid) or not MONTH_RE.match(m):
                bad.append((name, i, f"bad account_id/month '{aid}' '{m}'")); continue
            if m > run_month:
                continue                  # future data: ignored on purpose, not an error
            if aid not in accounts:
                bad.append((name, i, f"{aid} not in accounts.csv")); continue
            if m in idx[aid]:
                bad.append((name, i, f"duplicate row {aid} {m}")); continue
            try:
                row = {c: num(r.get(c)) for c in required + optional}
            except ValueError as e:
                bad.append((name, i, f"{aid} {m}: non-numeric value ({e})")); continue
            missing = [c for c in required if row[c] is None]
            if missing:
                bad.append((name, i, f"{aid} {m}: blank {', '.join(missing)}")); continue
            idx[aid][m] = row
        monthly[name] = idx

    notes = defaultdict(list)            # notes[account] = [(date, text), ...] oldest first
    for i, r in enumerate(read_csv(folder, "meeting_notes"), start=2):
        aid, d, text = r["account_id"].strip(), r["meeting_date"].strip(), r["note"].strip()
        if aid not in accounts:
            bad.append(("meeting_notes", i, f"unknown account '{aid}'")); continue
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
            bad.append(("meeting_notes", i, f"{aid}: bad meeting_date '{d}'")); continue
        if d[:7] > run_month:
            continue
        if not text:
            bad.append(("meeting_notes", i, f"{aid}: empty note")); continue
        notes[aid].append((d, text))
    for aid in notes:
        notes[aid].sort()

    return accounts, monthly, notes

# ---------------------------------------------------------------- 2a. needs from meeting notes
# Each offer has POSITIVE patterns (the customer raises the need) and a TOPIC pattern.
# A later sentence that hits the topic AND a negative phrase closes the need again.
NEED_PATTERNS = {
    AUTOMATION: [r"\bautomat(e|ing)\b", r"\bby hand\b", r"run as a workflow"],
    PORTAL: [r"where[- ]is[- ]my[- ]order", r"order status", r"self[- ]serve"],
    WORKSPACE: [r"\b(acquired|bought|merged with)\b.{0,30}\b(brand|company|business)",
                r"separate workspace", r"new business unit"],
    REGION: [r"\b(warehouse|office) in\b", r"\b(launching|expanding|opening) (in|to)\b",
             r"local (currency|pricing)", r"\b(eu|uk) pricing\b", r"support (it|the launch)"],
    AI: [r"\bai\b", r"artificial intelligence"],
}
TOPIC = {
    AUTOMATION: r"automat|by hand|workflow",
    PORTAL: r"portal|order status|self[- ]serve",
    WORKSPACE: r"workspace|brand|business unit",
    REGION: r"international|expan|region|local (currency|pricing)",
    AI: r"\bai\b",
}
NEGATIVE = re.compile(
    r"not interested|no need|don'?t need|no longer|decided against|declined|won'?t|"
    r"not (a priority|now|this year|for now)|on hold|postpon|dropped|cancel|paused|"
    r"already (have|has|use|built|signed|bought)|in[- ]house|went with|another vendor|shelved", re.I)
POSITIVE_RE = {o: [re.compile(p, re.I) for p in ps] for o, ps in NEED_PATTERNS.items()}
TOPIC_RE = {o: re.compile(p, re.I) for o, p in TOPIC.items()}

def sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.;!?])\s+", text) if s.strip()]

def need_from_notes(account_notes, offer):
    """Walk the notes oldest -> newest. Returns (open?, evidence). The latest word wins."""
    is_open, evidence = False, None
    for d, text in account_notes:
        sents = sentences(text)
        for i, s in enumerate(sents):
            if TOPIC_RE[offer].search(s) and NEGATIVE.search(s):
                is_open, evidence = False, None            # customer closed it
            elif any(p.search(s) for p in POSITIVE_RE[offer]):
                quote = s
                if s.endswith(";") and i + 1 < len(sents):  # keep the second half of "...; they asked..."
                    quote = f"{s} {sents[i + 1]}"
                is_open, evidence = True, f'{d} meeting: "{short(quote, 240)}"'
    return is_open, evidence

# ---------------------------------------------------------------- 2b. the six offer rules
def latest(idx, aid, field, run_month):
    """Most recent value of a field up to the run month."""
    for m in sorted(idx.get(aid, {}), reverse=True):
        if m <= run_month and idx[aid][m].get(field) is not None:
            return idx[aid][m][field], m
    return None, None

def series(idx, aid, months, field):
    return [idx.get(aid, {}).get(m, {}).get(field) for m in months]

def check_offers(a, monthly, notes, M, log):
    """Returns a list of (offer, yearly value, evidence) for one account."""
    aid = a["account_id"]
    usage, billing, product = monthly["usage_monthly"], monthly["billing_monthly"], monthly["product_monthly"]
    acc_notes = notes.get(aid, [])
    found = []
    plan_mrr, _ = latest(billing, aid, "plan_mrr", M)

    # --- Usage tier upgrade (numbers only): growing fast, over the contract, price not changed yet
    last12 = last_n_months(M, 12)
    last3, last6 = last12[-3:], last12[-6:]
    yago3 = [month_add(m, -12) for m in last3]
    u12, uy = series(usage, aid, last12, "usage_events"), series(usage, aid, yago3, "usage_events")
    p6 = series(billing, aid, last6, "plan_mrr")
    if a["allowance"] and None not in u12 and None not in uy and None not in p6:
        s3, sy, t12 = sum(u12[-3:]), sum(uy), sum(u12)
        if sy > 0 and s3 >= 1.2 * sy and max(p6) - min(p6) < 0.01 and t12 > a["allowance"]:
            raw, cap = PRICE_PER_EXTRA_EVENT * (t12 - a["allowance"]), 12 * p6[-1]
            value = min(raw, cap)
            how = (f"Value capped at 12 x plan fee (uncapped would be {money(raw)})." if raw > cap
                   else f"Value = {t12 - a['allowance']:,.0f} events over the contract x ${PRICE_PER_EXTRA_EVENT:.2f}.")
            found.append((USAGE, value,
                f"Usage {last3[0]}..{last3[-1]}: {s3:,.0f} vs {sy:,.0f} a year earlier (+{s3 / sy - 1:.0%}); "
                f"last 12 months {t12:,.0f} vs contract {a['allowance']:,.0f}; plan fee flat at "
                f"{money(p6[-1])}/mo for 6 months. {how}"))

    # --- Product E: not live + need in notes
    live, _ = latest(product, aid, "automation_live", M)
    need, ev = need_from_notes(acc_notes, AUTOMATION)
    if need:
        if live == 1:
            log["blocked"].append((aid, AUTOMATION, "need in notes but already live"))
        else:
            found.append((AUTOMATION, FIXED_VALUE[AUTOMATION], f"{AUTOMATION} not live. {ev}"))

    # --- Product D: not live + (need in notes OR support is slow)
    live, _ = latest(product, aid, "portal_live", M)
    need, ev = need_from_notes(acc_notes, PORTAL)
    days = avg(series(usage, aid, last3, "avg_resolution_days"), min_count=2)
    slow = days is not None and days >= 3
    if need or slow:
        if live == 1:
            log["blocked"].append((aid, PORTAL, "need shown but already live"))
        else:
            parts = [f"Tickets took {days:.1f} days on average over {last3[0]}..{last3[-1]} (>= 3)."] if slow else []
            parts += [ev] if need else []
            found.append((PORTAL, FIXED_VALUE[PORTAL], f"{PORTAL} not live. " + " ".join(parts)))

    # --- Product A: notes only, valued off the current plan
    need, ev = need_from_notes(acc_notes, WORKSPACE)
    if need:
        if plan_mrr is None:
            log["blocked"].append((aid, WORKSPACE, "need in notes but no bill to value it"))
        else:
            found.append((WORKSPACE, 0.5 * 12 * plan_mrr,
                          f"{ev} Valued at half the current plan fee ({money(plan_mrr)}/mo)."))

    # --- Product B: not live + (need in notes OR international share rising)
    need, ev = need_from_notes(acc_notes, REGION)
    prev3 = last_n_months(month_add(M, -3), 3)
    now = avg(series(usage, aid, last3, "intl_share"), min_count=2)
    before = avg(series(usage, aid, prev3, "intl_share"), min_count=2)
    rising = now is not None and before is not None and now >= 0.04 and now >= 1.3 * before
    if need or rising:
        if a["region_live"]:
            log["blocked"].append((aid, REGION, "need shown but already live"))
        else:
            parts = [f"International usage {now:.1%} over {last3[0]}..{last3[-1]} vs {before:.1%} before."] if rising else []
            parts += [ev] if need else []
            found.append((REGION, FIXED_VALUE[REGION], f"{REGION} not live. " + " ".join(parts)))

    # --- Product C: notes only
    need, ev = need_from_notes(acc_notes, AI)
    if need:
        found.append((AI, FIXED_VALUE[AI], f"{ev}"))

    return found

# ---------------------------------------------------------------- 2c. at risk? (checked before any offer)
def at_risk(a, monthly, M):
    """An account likely to leave gets no upsell. Returns the reason, or None if it looks healthy."""
    if a["renewal_odds"] is not None and a["renewal_odds"] <= AT_RISK_ODDS:
        return f"renewal odds {a['renewal_odds']:.0f}%"
    months = last_n_months(M, FALLING_MONTHS + 1)
    u = series(monthly["usage_monthly"], a["account_id"], months, "usage_events")
    if None not in u and all(u[i + 1] < u[i] for i in range(FALLING_MONTHS)):
        return f"usage down {FALLING_MONTHS} months in a row ({u[0]:,.0f} to {u[-1]:,.0f})"
    return None

# ---------------------------------------------------------------- 3. timing
def timing(a, M):
    """mid-term = closable more than 3 months before renewal, counted from the end of the run month."""
    if a["rolling"] or a["renewal"] is None:
        return "mid-term", ""
    eom = end_of_month(M)
    if a["renewal"] > add_months(eom, 3):
        return "mid-term", ""
    if a["renewal"] <= eom:
        return "at-renewal", "[RENEWAL DATE PASSED]"
    return "at-renewal", "[AT RENEWAL]"

# ---------------------------------------------------------------- 4. CRM: HubSpot, or a local file in --demo
class HubSpot:
    def __init__(self):
        import requests                                  # only needed for live runs
        self.requests = requests
        self.prefix = cfg("DEAL_PREFIX", "RADAR")

    def call(self, method, path, **kw):
        headers = {"Authorization": f"Bearer {os.environ['HUBSPOT_TOKEN']}", "Content-Type": "application/json"}
        for attempt in range(4):                         # retry rate limits and server errors
            r = self.requests.request(method, HUBSPOT + path, headers=headers, timeout=30, **kw)
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 * (attempt + 1)); continue
            return r
        return r

    def existing_keys(self):
        """{account|offer: data month} for every Upsell Radar deal. Uses List, not Search (Search lags)."""
        keys, after = {}, None
        while True:
            path = "/crm/v3/objects/deals?limit=100&properties=dealname" + (f"&after={after}" if after else "")
            r = self.call("GET", path)
            if r.status_code != 200:
                raise RuntimeError(f"HubSpot list failed {r.status_code}: {r.text[:200]}")
            body = r.json()
            for d in body.get("results", []):
                parts = (d["properties"].get("dealname") or "").split(" | ")
                if len(parts) == 4 and parts[0] == self.prefix:
                    keys[f"{parts[1]}|{parts[2]}"] = parts[3]
            after = body.get("paging", {}).get("next", {}).get("after")
            if not after:
                return keys

    def deal_url_base(self):
        try:
            r = self.call("GET", "/account-info/v3/details")
            if r.ok:
                j = r.json()
                return f"https://{j.get('uiDomain', 'app.hubspot.com')}/contacts/{j['portalId']}/record/0-3/"
        except Exception:
            pass
        return ""

    def batch_create(self, opps):
        """Creates deals 100 at a time. Returns {dealname: deal_id} and a list of errors."""
        created, errors = {}, []
        for i in range(0, len(opps), 100):
            chunk = opps[i:i + 100]
            r = self.call("POST", "/crm/v3/objects/deals/batch/create",
                          json={"inputs": [{"properties": o["properties"]} for o in chunk]})
            if r.status_code in (200, 201, 207):
                body = r.json()
                for d in body.get("results", []):
                    created[d["properties"]["dealname"]] = d["id"]
                errors += [e.get("message", str(e))[:200] for e in body.get("errors", [])]
            else:
                errors.append(f"batch {i // 100 + 1}: HTTP {r.status_code} {r.text[:200]}")
        return created, errors

class DemoCRM(HubSpot):
    """Same interface, backed by state/demo_crm.json. No network, no credentials."""
    def __init__(self):
        self.prefix = "RADAR"
        self.deals = json.load(open(DEMO_CRM, encoding="utf-8")) if os.path.exists(DEMO_CRM) else {}

    def existing_keys(self):
        return {f"{p[1]}|{p[2]}": p[3] for p in (n.split(" | ") for n in self.deals)}

    def deal_url_base(self):
        return "https://app.hubspot.com/contacts/DEMO/record/0-3/"

    def batch_create(self, opps):
        created = {}
        for o in opps:
            name = o["properties"]["dealname"]
            self.deals[name] = created[name] = str(90000 + len(self.deals))
        save_json(self.deals, DEMO_CRM)
        return created, []

# ---------------------------------------------------------------- local record
def load_json(path, empty):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return empty

def save_json(obj, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1)

def months_waited(entry, M):
    """How many earlier months in a row this opportunity was already held."""
    if not entry:
        return 0
    if entry["last"] == M:                 # same month run again: don't count it twice
        return entry["streak"] - 1
    if entry["last"] == month_add(M, -1):  # held last month: the streak continues
        return entry["streak"]
    return 0                               # a gap: start over

# ---------------------------------------------------------------- 5. email
def safe_recipient(addr, demo=False):
    """Every email goes to one inbox you control. Anything else stops the run."""
    allowed = {cfg("TEST_INBOX").lower(), cfg("GMAIL_ADDRESS").lower()} - {""}
    if demo:
        allowed.add("csm-inbox@example.com")
    if addr.lower() not in allowed:
        sys.exit(f"REFUSED: {addr} is not the test inbox or your own address")
    return addr

def build_email(csm, M, opps, recipient, n_held=0, url_base="", n_dropped=0, demo=False, risky=()):
    n, total = len(opps), sum(o["value"] for o in opps)
    for o in opps:
        o["url"] = url_base + o["deal_id"] if url_base and o.get("deal_id") else ""
    footer = []
    if n_held:
        footer.append(f"You have {n_held} more {plural(n_held, 'opportunity', 'opportunities')} in the queue. "
                      f"To keep your month focused you get {CAP_PER_CSM} at a time; I'll flag "
                      f"{plural(n_held, 'it', 'them')} for you next time, by priority.")
    if n_dropped:
        footer.append(f"{n_dropped} {plural(n_dropped, 'opportunity', 'opportunities')} waited {MAX_HOLD_MONTHS} "
                      f"months in a row without making your top {CAP_PER_CSM}, so I dropped "
                      f"{plural(n_dropped, 'it', 'them')}: the momentum is gone.")
    if risky:
        footer.append(f"No upsell for {len(risky)} at-risk {plural(len(risky), 'account', 'accounts')}, "
                      f"save {plural(len(risky), 'it', 'them')} first: "
                      + "; ".join(f"{aid}, {why}" for aid, why in risky) + ".")
    cur = lambda o: money(o["current_arr"]) if o.get("current_arr") else "n/a"
    up = lambda o: f"+{o['value'] / o['current_arr']:.0%}" if o.get("current_arr") else "n/a"
    word = plural(n, "opportunity", "opportunities")
    intro = (f"Upsell Radar found {n} new upsell {word} for you from {M} data "
             f"(up to {money(total)} a year in new revenue). Each one is an open deal in HubSpot.")

    lines = [f"Hi {csm},", "", intro, ""]
    for k, o in enumerate(opps, 1):
        lines += [f"{k}. {o['account_id']} - {o['offer']} - current ARR {cur(o)}, upsell potential "
                  f"{money(o['value'])}/yr ({up(o)}) - {o['timing']} {o['tag']}".rstrip(),
                  f"   Why: {o['evidence']}", f"   Deal: {o['url'] or o.get('deal_id', '(dry run)')}", ""]
    lines += footer + ["", "Mid-term = can close more than 3 months before renewal (valued most).", "", "- Upsell Radar"]

    rows = "".join(
        f"<tr><td>{escape(o['account_id'])}</td><td><b>{escape(o['offer'])}</b></td>"
        f"<td align='right'>{cur(o)}</td><td align='right'><b>{money(o['value'])}</b></td>"
        f"<td align='right'>{up(o)}</td><td>{escape(o['timing'])} {escape(o['tag'])}</td>"
        f"<td>{escape(o['evidence'])}</td>"
        + (f"<td><a href='{escape(o['url'])}'>Open deal</a></td></tr>" if o["url"]
           else f"<td>{escape(str(o.get('deal_id', '-')))}</td></tr>") for o in opps)
    html = (f"<p>Hi {escape(csm)},</p><p>{escape(intro)}</p>"
            "<table border='1' cellpadding='6' style='border-collapse:collapse;font-family:Arial;font-size:13px'>"
            "<tr style='background:#eee'><th>Account</th><th>Offer</th><th>Current ARR</th>"
            "<th>Upsell potential (yearly)</th><th>Uplift %</th><th>Timing</th><th>Evidence</th>"
            f"<th>HubSpot deal</th></tr>{rows}</table>"
            + "".join(f"<p><b>{escape(f)}</b></p>" for f in footer)
            + "<p style='color:#666'>Mid-term = can close more than 3 months before renewal (valued most).</p>")

    msg = EmailMessage()
    msg["From"] = cfg("GMAIL_ADDRESS") or "upsell-radar@example.com"
    msg["To"] = safe_recipient(recipient, demo)
    msg["Subject"] = f"{csm} | Upsell Radar {M}: {n} new upsell {word}"
    msg.set_content("\n".join(lines))
    msg.add_alternative(html, subtype="html")
    return msg

def send_emails(messages):
    sent, errors = [], []
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=30) as s:
        s.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
        for csm, msg in messages:
            try:
                safe_recipient(msg["To"])          # check again right before sending
                s.send_message(msg)
                sent.append(csm)
            except Exception as e:
                errors.append(f"{csm}: {type(e).__name__} {e}")
    return sent, errors

def save_copy(M, csm, msg):
    """A local HTML copy of each email (in --demo this IS the delivery)."""
    folder = os.path.join(RUNS_DIR, "emails")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{M}_{csm}.html")
    if os.path.exists(path):
        path = os.path.join(folder, f"{M}_{csm}_{datetime.now():%H%M%S}.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"<!doctype html><meta charset='utf-8'><title>{escape(msg['Subject'])}</title>"
                 f"<p style='font-family:Arial;font-size:13px;background:#f3f3f3;padding:8px'>"
                 f"<b>To:</b> {escape(msg['To'])}<br><b>Subject:</b> {escape(msg['Subject'])}</p>"
                 f"{msg.get_body(('html',)).get_content()}")
    return path

# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Upsell Radar monthly run")
    ap.add_argument("--data", default="sample_data", help="folder with the CSVs")
    ap.add_argument("--month", help="run month, YYYY-MM")
    ap.add_argument("--dry-run", action="store_true", help="show what would happen; create and send nothing")
    ap.add_argument("--demo", action="store_true", help="offline: local stand-ins for HubSpot and Gmail")
    ap.add_argument("--reset-state", action="store_true", help="delete the local record and exit")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(HERE, ".env"))
    except ImportError:
        pass

    if args.reset_state:
        for f in (STATE_FILE, QUEUE_FILE, DEMO_CRM):
            if os.path.exists(f):
                os.remove(f)
        print("Local record cleared (created deals, queue, demo CRM). Run logs in runs/ are kept.")
        return
    if not args.month or not MONTH_RE.match(args.month):
        sys.exit("ERROR: --month YYYY-MM is required")
    if not args.demo:
        need = ["HUBSPOT_TOKEN", "HUBSPOT_PIPELINE_ID", "HUBSPOT_STAGE_ID", "TEST_INBOX"]
        need += [] if args.dry_run else ["GMAIL_ADDRESS", "GMAIL_APP_PASSWORD"]
        missing = [k for k in need if not cfg(k)]
        if missing:
            sys.exit(f"ERROR: missing from .env: {', '.join(missing)} (or use --demo)")

    t0, M = time.time(), args.month
    mode = ("DEMO (local CRM file, emails saved as HTML)" if args.demo
            else "DRY RUN (nothing created, nothing sent)" if args.dry_run else "LIVE")
    print(f"Upsell Radar | run month {M} | data {os.path.abspath(args.data)} | {mode}\n")
    log = {"bad_rows": [], "blocked": [], "at_risk": []}
    crm = DemoCRM() if args.demo else HubSpot()

    # 1. load
    accounts, monthly, notes = load_data(args.data, M, log)
    data_end = max((m for idx in monthly["usage_monthly"].values() for m in idx), default=None)
    if data_end != M:
        print(f"WARNING: latest usage data is {data_end}, not {M}.\n")
        if not args.dry_run:
            sys.exit("STOP: the folder has no data for the run month. Nothing was created or sent.")

    # 2+3. find, time and score every opportunity
    candidates = []
    for aid, a in sorted(accounts.items()):
        risk = at_risk(a, monthly, M)
        if risk:
            log["at_risk"].append((aid, a["csm"], risk))      # save first, don't sell more
            continue
        found = check_offers(a, monthly, notes, M, log)
        if not found:
            continue
        mrr, _ = latest(monthly["billing_monthly"], aid, "total_mrr", M)
        current_arr = 12 * (mrr or 0)
        t, tag = timing(a, M)
        for offer, value, evidence in found:
            candidates.append({
                "account_id": aid, "csm": a["csm"], "offer": offer, "value": round(value),
                "evidence": evidence, "timing": t, "tag": tag,
                "score": value * (MIDTERM_WEIGHT if t == "mid-term" else AT_RENEWAL_WEIGHT),
                "current_arr": round(current_arr), "key": f"{aid}|{offer}",
            })

    # 4. dedup against the CRM + local record + this run
    state = load_json(STATE_FILE, {}) if not args.demo else {}
    try:
        existing = crm.existing_keys()
        existing.update({k: v["month"] for k, v in state.items()})
    except Exception as e:
        sys.exit(f"ERROR: cannot read HubSpot to check for duplicates, stopping. {e}")
    queue = load_json(QUEUE_FILE, {"held": {}, "dropped": {}})
    skipped, fresh, seen = [], [], set()
    for c in candidates:
        if c["key"] in existing:
            skipped.append((c, "already has a deal (earlier run)"))
        elif c["key"] in seen:
            skipped.append((c, "duplicate in this run"))
        elif c["key"] in queue["dropped"]:
            skipped.append((c, f"dropped earlier: waited {MAX_HOLD_MONTHS} months, momentum gone"))
        else:
            seen.add(c["key"]); fresh.append(c)
            entry = queue["held"].get(c["key"])
            c["waited"] = months_waited(entry, M)          # tracked, but never adds to the score
            c["first_held"] = entry["first"] if entry and c["waited"] else None

    # cap: top 5 per CSM by score; deals already created for this same month use up slots
    used = Counter(accounts[k.split("|")[0]]["csm"] for k, m in existing.items()
                   if m == M and k.split("|")[0] in accounts)
    by_csm = defaultdict(list)
    for c in fresh:
        by_csm[c["csm"]].append(c)
    chosen, held = [], []
    for csm, items in sorted(by_csm.items()):
        items.sort(key=lambda c: (-c["score"], c["account_id"], c["offer"]))
        slots = max(0, CAP_PER_CSM - used[csm])
        chosen += items[:slots]
        held += items[slots:]

    # queue: held for a 3rd month in a row -> dropped; otherwise kept with its streak
    dropped = [c for c in held if c["waited"] + 1 >= MAX_HOLD_MONTHS]
    held = [c for c in held if c["waited"] + 1 < MAX_HOLD_MONTHS]
    new_queue = {"held": {c["key"]: {"first": c["first_held"] or M, "last": M, "streak": c["waited"] + 1}
                          for c in held},
                 "dropped": {**queue["dropped"], **{c["key"]: M for c in dropped}}}

    for c in chosen:
        reason = (f"{c['timing'].capitalize()} upsell{(' ' + c['tag']) if c['tag'] else ''}, "
                  f"est. {money(c['value'])}/yr. {c['evidence']}")
        c["properties"] = {
            "dealname": f"{crm.prefix} | {c['account_id']} | {c['offer']} | {M}",
            "amount": str(c["value"]),
            "description": reason[:1000],
            "pipeline": cfg("HUBSPOT_PIPELINE_ID", "demo-pipeline"),
            "dealstage": cfg("HUBSPOT_STAGE_ID", "demo-stage"),
        }

    # 5. create deals, then email only what was really created
    create_errors, created = [], []
    if args.dry_run:
        created = chosen
    elif chosen:
        ids, create_errors = crm.batch_create(chosen)
        for c in chosen:
            did = ids.get(c["properties"]["dealname"])
            if did:
                c["deal_id"] = did
                created.append(c)
                state[c["key"]] = {"deal_id": did, "month": M}
        if not args.demo:
            save_json(state, STATE_FILE)
    if not args.dry_run:
        save_json(new_queue, QUEUE_FILE)

    recipient = "csm-inbox@example.com" if args.demo else cfg("TEST_INBOX")
    per_csm = defaultdict(list)
    for c in created:
        per_csm[c["csm"]].append(c)
    held_n, dropped_n = Counter(c["csm"] for c in held), Counter(c["csm"] for c in dropped)
    url_base = "" if args.dry_run or not created else crm.deal_url_base()
    risky_by = defaultdict(list)
    for aid, csm, why in log["at_risk"]:
        risky_by[csm].append((aid, why))
    messages = [(csm, build_email(csm, M, items, recipient, held_n[csm], url_base, dropped_n[csm], args.demo,
                                  risky_by[csm])) for csm, items in sorted(per_csm.items())]
    sent, mail_errors = [], []
    if args.dry_run:
        for csm, msg in messages:
            print(f"--- email that WOULD go to {msg['To']}\nSubject: {msg['Subject']}\n"
                  f"{msg.get_body(('plain',)).get_content()}")
    elif args.demo:
        sent = [csm for csm, _ in messages]
    elif messages:
        sent, mail_errors = send_emails(messages)
    copies = [save_copy(M, csm, msg) for csm, msg in messages if csm in sent]

    # 6. summary
    verb = "WOULD CREATE" if args.dry_run else "CREATED"
    print("=" * 78)
    print(f"SUMMARY  {M}  ({time.time() - t0:.1f}s)  {mode}")
    print("=" * 78)
    print(f"Accounts checked: {len(accounts)} | opportunities found: {len(candidates)} | "
          f"new: {len(fresh)} | chosen (max {CAP_PER_CSM}/CSM): {len(chosen)}")
    print(f"\n{verb}: {len(created)} deals, up to {money(sum(c['value'] for c in created))}/yr")
    for c in created:
        print(f"  {c['csm']:11} {c['account_id']}  {c['offer']:21} {money(c['value']):>9}  "
              f"{c['timing']:10} {c['tag']:22} {c.get('deal_id', '')}")
    if held:
        print(f"\nQUEUED over the {CAP_PER_CSM}/CSM cap (re-ranked next month, dropped if still "
              f"not picked in month {MAX_HOLD_MONTHS}): {len(held)}")
        for c in held:
            print(f"  {c['csm']:11} {c['account_id']}  {c['offer']:21} {money(c['value']):>9}  "
                  f"{c['timing']:10} month {c['waited'] + 1} of {MAX_HOLD_MONTHS}")
    if dropped:
        print(f"\nDROPPED this run (waited {MAX_HOLD_MONTHS} months, momentum gone): {len(dropped)}")
        for c in dropped:
            print(f"  {c['csm']:11} {c['account_id']}  {c['offer']:21} queued since {c['first_held']}")
    print(f"\nAT RISK, NO UPSELL (save first): {len(log['at_risk'])}")
    for aid, csm, why in log["at_risk"]:
        print(f"  {csm:11} {aid}  {why}")
    print(f"\nSKIPPED: {len(skipped)}")
    for reason, n in Counter(r for _, r in skipped).items():
        print(f"  {n:4} x {reason}")
    if log["blocked"]:
        print(f"\nNEED SEEN BUT ALREADY LIVE (no deal raised): {len(log['blocked'])}")
        for aid, offer, why in log["blocked"]:
            print(f"  {aid} {offer}: {why}")
    print(f"\nBAD INPUT ROWS SKIPPED: {len(log['bad_rows'])}")
    for f, line, why in log["bad_rows"][:15]:
        print(f"  {f} line {line}: {why}")
    for e in create_errors:
        print("  HUBSPOT ERROR", e)
    if args.dry_run:
        print(f"\nEMAILS: {len(messages)} would be sent to {recipient}")
    else:
        print(f"\nEMAILS {'SAVED' if args.demo else 'SENT'}: {len(sent)} to {recipient}")
        if copies:
            print(f"  Copies in {os.path.dirname(copies[0])}")
        for e in mail_errors:
            print("  EMAIL ERROR", e)

    # run log: one JSON file per run, kept even after --reset-state (audit trail)
    pick = lambda c: {k: c.get(k) for k in ("csm", "account_id", "offer", "value", "timing", "tag", "evidence", "deal_id")}
    tag = "_demo" if args.demo else "_dry" if args.dry_run else ""
    log_path = os.path.join(RUNS_DIR, f"{M}_{datetime.now():%Y%m%d-%H%M%S}{tag}.json")
    save_json({"month": M, "mode": mode, "seconds": round(time.time() - t0, 1),
               "created": [pick(c) for c in created],
               "held": [{**pick(c), "queue_month": c["waited"] + 1} for c in held],
               "dropped": [{**pick(c), "queued_since": c["first_held"]} for c in dropped],
               "skipped": [{**pick(c), "reason": r} for c, r in skipped],
               "at_risk_no_upsell": log["at_risk"], "need_but_already_live": log["blocked"], "bad_rows": log["bad_rows"],
               "create_errors": create_errors, "emails_to": recipient,
               "emails_sent": sent if not args.dry_run else [], "email_errors": mail_errors}, log_path)
    print(f"\nRun log: {log_path}")

if __name__ == "__main__":
    main()
